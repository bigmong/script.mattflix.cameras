"""Fetches camera snapshots from Home Assistant. No xbmc imports, and no requests import
either: the caller passes in a requests.Session (or anything with the same .get), which keeps
this testable with a fake session.
"""
from __future__ import annotations

FETCH_TIMEOUT_S = 3.0


class SnapshotError(Exception):
    """A snapshot couldn't be fetched. The message is safe to log: it never has the token."""


def fetch_states(session, url: str, token: str, timeout: float = FETCH_TIMEOUT_S) -> list:
    """Every entity's state from HA's /api/states, or raises SnapshotError."""
    try:
        resp = session.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    except Exception as e:
        raise SnapshotError(f"request failed: {type(e).__name__}") from e
    if resp.status_code == 401:
        raise SnapshotError("HTTP 401: Home Assistant rejected the access token")
    if resp.status_code != 200:
        raise SnapshotError(f"HTTP {resp.status_code}")
    try:
        states = resp.json()
    except Exception as e:
        raise SnapshotError("reply wasn't JSON") from e
    if not isinstance(states, list):
        raise SnapshotError("reply wasn't a list of states")
    return states


def fetch_friendly_name(session, url: str, token: str, timeout: float = FETCH_TIMEOUT_S) -> str:
    """The entity's friendly_name from HA's /api/states/<entity>, or "" if anything goes
    wrong -- a missing name only costs the label, so it never raises."""
    try:
        resp = session.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
        if resp.status_code != 200:
            return ""
        name = (resp.json().get("attributes") or {}).get("friendly_name") or ""
        return str(name)
    except Exception:
        return ""


def fetch_snapshot(session, url: str, token: str, timeout: float = FETCH_TIMEOUT_S) -> bytes:
    """Returns the JPEG bytes from HA's /api/camera_proxy/<entity>, or raises SnapshotError."""
    try:
        resp = session.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    except Exception as e:  # connection refused, DNS, timeout, TLS -- all the same to us
        raise SnapshotError(f"request failed: {type(e).__name__}") from e

    status = resp.status_code
    if status == 401:
        raise SnapshotError("HTTP 401: Home Assistant rejected the access token")
    if status == 404:
        raise SnapshotError("HTTP 404: no such camera in Home Assistant")
    if status != 200:
        raise SnapshotError(f"HTTP {status}")

    content_type = resp.headers.get("Content-Type", "")
    if not content_type.startswith("image/"):
        raise SnapshotError(f"not an image (Content-Type: {content_type or 'none'})")
    if not resp.content:
        raise SnapshotError("empty image")
    return resp.content
