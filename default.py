"""MattFlix Cameras: pops a Home Assistant camera up in a corner of the screen.

Run by Home Assistant through JSON-RPC, e.g.
    Addons.ExecuteAddon {"addonid": "script.mattflix.cameras",
                         "params": {"camera": "camera.front_door", "duration": "20"}}
or opened from Program add-ons with no arguments, which lists Home Assistant's cameras (plus
a test card) to pick one from.

Arguments:
    camera      required: a camera entity, or "test" for the bundled test card (no HA needed)
    duration, refresh, corner (top_left|top_right|bottom_left|bottom_right), width (% of
    screen), show_label (true|false), time_format (kodi|12h|24h) -- optional, each falls
    back to the addon setting
    title       optional text before the time in the label; default is the camera's HA name
    reason      optional, why it popped up (e.g. Person, Car), shown after the name. A second
                trigger while the popup is up replaces it, so the label shows the latest reason.

Only one popup shows at a time. Kodi runs each trigger in its own interpreter, so a second
trigger while one is up just pushes its deadline out through a Home window property and
exits. If that trigger names a different camera, the open popup switches to it (its size and
corner stay as they were). All Kodi glue is here; the logic it uses lives in resources/lib/ and tests without Kodi.
"""
import dataclasses
import os
import sys
import time
import uuid

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo("path"))
sys.path.insert(0, os.path.join(ADDON_PATH, "resources", "lib"))

import requests  # noqa: E402  (script.module.requests)

from cameras import (  # noqa: E402
    TEST_CAMERA,
    camera_choices,
    clean_camera_name,
    extended_deadline,
    label_heading,
    format_clock,
    label_time_format,
    is_running,
    parse_args,
    popup_geometry,
    resolve_options,
    snapshot_url,
    state_url,
    states_url,
)
from ha_client import SnapshotError, fetch_friendly_name, fetch_snapshot, fetch_states  # noqa: E402

HOME = xbmcgui.Window(10000)
PROP_UNTIL = f"{ADDON_ID}.until"
PROP_HEARTBEAT = f"{ADDON_ID}.heartbeat"
PROP_REASON = f"{ADDON_ID}.reason"  # latest trigger's reason, read by the running popup
PROP_CAMERA = f"{ADDON_ID}.camera"  # latest trigger's camera; the running popup switches to it
PROP_RUN = f"{ADDON_ID}.run"  # id of the run whose popup these properties describe
PROP_TITLE = f"{ADDON_ID}.title"  # latest trigger's title argument, "" = use the camera's HA name

SETTING_IDS = ("ha_url", "ha_token", "duration", "refresh", "corner", "width", "show_label", "time_format")
MAX_FAILURES = 3  # snapshots in a row that may fail before the popup gives up and closes

WHITE = os.path.join(ADDON_PATH, "resources", "media", "white.png")
TEST_IMAGE = os.path.join(ADDON_PATH, "resources", "media", "test.png")  # colour bars, not a feed
FRAME_DIR = xbmcvfs.translatePath(f"special://temp/{ADDON_ID}/")
BORDER = 3
LABEL_H = 28

# Actions that shouldn't count as "a button was pressed": no-ops, mouse movement, and taking
# a screenshot (Kodi delivers that to the top window too, and it would close the popup).
ACTION_NONE, ACTION_TAKE_SCREENSHOT, ACTION_MOUSE_MOVE, ACTION_NOOP = 0, 85, 107, 999
IGNORED_ACTIONS = {ACTION_NONE, ACTION_TAKE_SCREENSHOT, ACTION_MOUSE_MOVE, ACTION_NOOP}


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[{ADDON_ID}] {msg}", level)


def notify(string_id, *args):
    """Toast on screen. Only used when someone opened the addon by hand -- a popup triggered
    by HA in the middle of a film fails silently to the log instead."""
    message = ADDON.getLocalizedString(string_id).format(*args)
    xbmcgui.Dialog().notification(ADDON.getAddonInfo("name"), message, xbmcgui.NOTIFICATION_WARNING, 5000)


class PopupWindow(xbmcgui.WindowDialog):
    """A non-modal overlay: a dark frame, the camera image and an optional label. Any remote
    button closes it (that press doesn't reach the player)."""

    def build(self, x, y, w, h, show_label):
        self.dismissed = False
        self.on_dismiss = None  # optional callback, run the moment a button closes it
        self.dismissed_by = None  # action id of the button that closed it, for the log
        frame_h = h + (LABEL_H if show_label else 0)
        self.frame = xbmcgui.ControlImage(
            x - BORDER, y - BORDER, w + 2 * BORDER, frame_h + 2 * BORDER, WHITE, colorDiffuse="E0000000"
        )
        self.image = xbmcgui.ControlImage(x, y, w, h, "", aspectRatio=2)  # 2 = keep aspect, fit inside
        controls = [self.frame, self.image]
        self.label = None
        if show_label:
            self.label = xbmcgui.ControlLabel(
                x + 6, y + h + 2, w - 12, LABEL_H - 4, "", font="font12", textColor="FFFFFFFF"
            )
            controls.append(self.label)
        self.addControls(controls)

    def set_frame(self, path, label_text):
        self.image.setImage(path, False)  # useCache=False, or Kodi keeps showing the first frame
        if self.label is not None:
            self.label.setLabel(label_text)

    def onAction(self, action):
        if action.getId() in IGNORED_ACTIONS:
            return
        self.dismissed = True
        self.dismissed_by = action.getId()
        if self.on_dismiss:
            self.on_dismiss()
        self.close()


class FrameWriter:
    """Writes each snapshot to its own temp file for the image control.

    Every frame gets a new name. Kodi keeps a loaded picture in memory per file name, even
    with useCache=False, so reusing names (v0.1.0 alternated frame_0/frame_1) made the popup
    flick between the first two pictures it ever loaded. Each file is swapped into place
    whole, so the control never reads a half-written one, and files more than one frame old
    are deleted as it goes. The run's id is part of the name because a new popup can open
    while a dismissed one is still winding down."""

    KEEP = 2  # the frame on screen and the one before it

    def __init__(self, run):
        os.makedirs(FRAME_DIR, exist_ok=True)
        self.run = run
        self.count = 0
        self.paths = []  # written and not yet deleted, oldest first
        self._delete_leftovers()

    def write(self, data, ext):
        path = os.path.join(FRAME_DIR, f"frame_{self.run}_{self.count}{ext}")
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        self.count += 1
        self.paths.append(path)
        if len(self.paths) > self.KEEP:
            try:
                os.remove(self.paths.pop(0))
            except OSError:
                pass
        return path

    def cleanup(self):
        """Deletes this run's own pictures only."""
        for path in self.paths:
            try:
                os.remove(path)
            except OSError:
                pass
        self.paths = []

    @staticmethod
    def _delete_leftovers():
        """Anything left behind by a run that crashed. A run only starts once no other popup is
        showing, so nothing on screen is using these."""
        try:
            names = os.listdir(FRAME_DIR)
        except OSError:
            return
        for name in names:
            if name.startswith("frame_"):
                try:
                    os.remove(os.path.join(FRAME_DIR, name))
                except OSError:
                    pass


def label_text(opts, clock_fmt):
    stamp = format_clock(clock_fmt, time.localtime(time.time()))
    heading = label_heading(opts.title, HOME.getProperty(PROP_REASON))
    return f"{heading}   {stamp}" if heading else stamp


def frame_source(opts, session):
    """A function returning the next picture's bytes (or raising SnapshotError). The test
    card is re-read each time on purpose, so it goes through the same refresh path as a feed."""
    if opts.is_test:
        def read_test_card():
            try:
                with open(TEST_IMAGE, "rb") as f:
                    return f.read()
            except OSError as e:
                raise SnapshotError(f"test card unreadable: {e}") from e
        return read_test_card
    url = snapshot_url(opts.ha_url, opts.camera)
    return lambda: fetch_snapshot(session, url, opts.token)


def frame_ext(opts):
    return ".png" if opts.is_test else ".jpg"


def with_title(opts, session):
    """opts with a title filled in, if the label needs one and the trigger didn't give it."""
    if opts.title or not opts.show_label:
        return opts
    if opts.is_test:
        name = ADDON.getLocalizedString(32035)
    else:
        # The camera's own name from HA, minus Protect's stream suffix
        name = clean_camera_name(fetch_friendly_name(session, state_url(opts.ha_url, opts.camera), opts.token))
    return dataclasses.replace(opts, title=name)


def owns(run):
    """True while the shared properties are still this run's, not a newer popup's."""
    return HOME.getProperty(PROP_RUN) == run


def beat(run):
    """Tells other triggers this copy is alive. Called before anything that can take a while."""
    if owns(run):
        HOME.setProperty(PROP_HEARTBEAT, str(time.time()))


def release(run):
    """Clears the shared properties so the next trigger opens a fresh popup. Does nothing if
    they were already released, or a newer popup has taken them over."""
    if owns(run):
        for prop in (PROP_HEARTBEAT, PROP_UNTIL, PROP_REASON, PROP_CAMERA, PROP_TITLE, PROP_RUN):
            HOME.clearProperty(prop)


def first_frame(fetch, opts, monitor, run):
    """Fetch before showing anything, so a broken camera never pops up an empty box."""
    for attempt in range(1, MAX_FAILURES + 1):
        beat(run)
        try:
            return fetch()
        except SnapshotError as e:
            log(f"{opts.camera}: first snapshot failed ({attempt}/{MAX_FAILURES}): {e}", xbmc.LOGWARNING)
            if attempt < MAX_FAILURES and monitor.waitForAbort(0.5):
                return None
    return None


def run_popup(opts, manual, run):
    monitor = xbmc.Monitor()
    session = requests.Session()
    fetch = frame_source(opts, session)

    data = first_frame(fetch, opts, monitor, run)
    if data is None:
        if manual:
            notify(32031, opts.camera)
        return

    beat(run)
    opts = with_title(opts, session)

    clock_fmt = label_time_format(opts.time_format, xbmc.getRegion("time"))
    writer = FrameWriter(run)
    win = PopupWindow()
    try:
        win.build(*popup_geometry(opts.corner, opts.width_pct), opts.show_label)
        # Let go straight away when a button closes it. The loop below can take a few seconds
        # to notice, and a trigger in that gap would extend a popup that's already gone.
        win.on_dismiss = lambda: release(run)
        win.set_frame(writer.write(data, frame_ext(opts)), label_text(opts, clock_fmt))
        win.show()
        # Count from now, not from the trigger, so a slow first picture doesn't use up the
        # popup's time. Never earlier than what another trigger has asked for meanwhile.
        HOME.setProperty(PROP_UNTIL, str(extended_deadline(HOME.getProperty(PROP_UNTIL), time.time(), opts.duration)))
        log(f"showing {opts.camera} ({label_heading(opts.title, opts.reason) or 'no name'}) for {opts.duration}s, {opts.corner.replace('_', ' ')}")
        shown_at = time.time()
        reason = "Kodi is shutting down"

        failures = 0
        while not monitor.abortRequested() and not win.dismissed:
            started = time.time()
            if not owns(run):
                reason = "replaced by a newer popup"
                break
            beat(run)
            try:
                until = float(HOME.getProperty(PROP_UNTIL) or 0)
            except ValueError:
                until = 0
            if started >= until:
                reason = "time up"
                break

            wait = opts.refresh - (time.time() - started)
            if wait > 0 and monitor.waitForAbort(wait):
                break
            if win.dismissed:
                break

            wanted = HOME.getProperty(PROP_CAMERA)
            if wanted and wanted != opts.camera:
                log(f"switching from {opts.camera} to {wanted}")
                opts = with_title(
                    dataclasses.replace(opts, camera=wanted, title=HOME.getProperty(PROP_TITLE)), session
                )
                fetch = frame_source(opts, session)
                failures = 0
                beat(run)

            try:
                data = fetch()
            except SnapshotError as e:
                failures += 1
                log(f"{opts.camera}: snapshot failed ({failures}/{MAX_FAILURES}): {e}", xbmc.LOGWARNING)
                if failures >= MAX_FAILURES:
                    reason = f"giving up after {MAX_FAILURES} failed snapshots in a row"
                    break
                continue  # keep showing the last good frame
            if win.dismissed:
                break  # closed during the fetch; the properties may be another popup's by now
            failures = 0
            text = label_text(opts, clock_fmt)
            # A trigger writes its camera before its reason, so if the camera still matches
            # here the reason just read belongs to this picture. If not, skip this frame: the
            # next turn of the loop fetches the right one.
            if (HOME.getProperty(PROP_CAMERA) or opts.camera) == opts.camera:
                win.set_frame(writer.write(data, frame_ext(opts)), text)
        if win.dismissed:
            reason = f"closed by a button press (action {win.dismissed_by})"
        log(f"{opts.camera}: popup closed after {time.time() - shown_at:.0f}s: {reason}")
    finally:
        release(run)
        win.close()
        del win
        writer.cleanup()
        session.close()


def pick_camera(settings):
    """Opened from the menu: list the test card plus every camera HA has, and return the
    chosen entity ("test" for the card), or None if the list was cancelled. If HA can't be
    asked, the test card is still offered so the popup itself can be checked."""
    choices = [(ADDON.getLocalizedString(32033), TEST_CAMERA)]
    ha_url, token = settings.get("ha_url", "").strip().rstrip("/"), settings.get("ha_token", "").strip()
    if not (ha_url and token):
        notify(32030)
    else:
        session = requests.Session()
        try:
            choices += camera_choices(fetch_states(session, states_url(ha_url), token))
        except SnapshotError as e:
            log(f"couldn't list cameras: {e}", xbmc.LOGWARNING)
            notify(32034)
        finally:
            session.close()
    index = xbmcgui.Dialog().select(ADDON.getLocalizedString(32032), [name for name, _ in choices])
    return choices[index][1] if index >= 0 else None


def main():
    args = parse_args(sys.argv[1:])
    manual = not args  # opened from the menu, not triggered by HA
    settings = {key: ADDON.getSetting(key) for key in SETTING_IDS}
    if manual:
        camera = pick_camera(settings)
        if not camera:
            return
        args = {"camera": camera}
    opts = resolve_options(args, settings)

    problem = opts.problem()
    if problem:
        log(f"not showing a popup: {problem}", xbmc.LOGWARNING)
        if manual:
            notify(32030)
        return

    now = time.time()
    log(f"trigger: heartbeat={HOME.getProperty(PROP_HEARTBEAT)!r} until={HOME.getProperty(PROP_UNTIL)!r}", xbmc.LOGDEBUG)
    if is_running(HOME.getProperty(PROP_HEARTBEAT), now):
        until = extended_deadline(HOME.getProperty(PROP_UNTIL), now, opts.duration)
        HOME.setProperty(PROP_UNTIL, str(until))
        if opts.camera != HOME.getProperty(PROP_CAMERA):
            # Title and reason go with the camera, even when empty: the old ones describe the
            # old camera. Reason last -- see the check before set_frame in run_popup().
            HOME.setProperty(PROP_TITLE, opts.title)
            HOME.setProperty(PROP_CAMERA, opts.camera)
            HOME.setProperty(PROP_REASON, opts.reason)
        elif opts.reason:
            HOME.setProperty(PROP_REASON, opts.reason)
        log(f"popup already showing; kept it up until {time.strftime('%H:%M:%S', time.localtime(until))}"
            + (f" ({opts.reason})" if opts.reason else ""))
        return

    run = uuid.uuid4().hex
    HOME.setProperty(PROP_RUN, run)
    HOME.setProperty(PROP_HEARTBEAT, str(now))
    HOME.setProperty(PROP_UNTIL, str(now + opts.duration))
    HOME.setProperty(PROP_TITLE, opts.title)
    HOME.setProperty(PROP_CAMERA, opts.camera)
    HOME.setProperty(PROP_REASON, opts.reason)
    try:
        run_popup(opts, manual, run)
    finally:
        release(run)


if __name__ == "__main__":
    main()
