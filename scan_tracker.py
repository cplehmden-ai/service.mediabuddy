"""Track one explicitly requested Kodi import. No database or filesystem access
to media; the only mutation is Kodi's own Scan call. Callback threads never do HTTP.
"""
import json
import os
import threading
import time
from urllib.error import HTTPError

START_TIMEOUT = 60
SCAN_TIMEOUT = 4 * 60 * 60
MUSIC_IDLE_GRACE = 15


class ScanError(Exception):
    """Only predefined, non-sensitive diagnostic codes."""


class ScanTracker:
    def __init__(self, journal, run_scan, is_busy, media_busy=None):
        self.journal = journal
        self.run_scan = run_scan
        self.is_busy = is_busy
        self.media_busy = media_busy
        self.idle_since = None
        self.lock = threading.RLock()
        self.seen = []
        self.active = None
        self.events = []
        self.phase = None
        self.deadline = 0
        try:
            with open(journal, encoding="utf-8") as f:
                saved = json.load(f)
            self.seen = saved.get("seen", [])[-256:]
            if saved.get("active"):
                # The previous service stopped before a terminal acknowledgement.
                # Never re-run such a request or assert success after restart.
                self.active = saved["active"]
                self._terminal("unknown", "addon_restarted")
        except FileNotFoundError:
            pass

    def _save(self):
        with open(self.journal + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"seen": self.seen[-256:], "active": self.active}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.journal + ".tmp", self.journal)

    def _event(self, state, detail=None):
        self.events.append({
            "instance_id": self.active["instance_id"],
            "command_id": self.active["command_id"],
            "state": state, "detail": detail,
        })

    def _terminal(self, state, detail=None):
        self.phase = state
        self._event(state, detail)

    def begin(self, instance, command, media, path):
        if media not in ("video", "music") or not isinstance(path, str) or not path.strip():
            raise ScanError("invalid_scan_target")
        with self.lock:
            key = [instance, command]
            if key in self.seen:
                raise ScanError("duplicate_scan_not_restarted")
            if self.active is not None or self.is_busy():
                raise ScanError("kodi_scan_busy")
            self.active = {"instance_id": instance, "command_id": command, "media": media}
            self.phase = "waiting"
            self.idle_since = None
            self.deadline = time.monotonic() + START_TIMEOUT
            self.seen.append(key)
            self.seen = self.seen[-256:]
            try:
                # Record before sending the RPC: restart/retry cannot start it twice.
                self._save()
            except Exception:
                self.active = None
                self.phase = None
                raise ScanError("scan_journal_unavailable")
        try:
            # No lock over RPC; Kodi may call onScanStarted/Finished immediately.
            self.run_scan(media, path)
        except Exception:
            with self.lock:
                self.active = None
                self.events.clear()
                self.phase = None
                self._save()
            raise ScanError("kodi_scan_request_failed")
        return {"accepted": True, "tracked": True}

    def on_started(self, media):
        with self.lock:
            if self.active is None or media != self.active["media"]:
                return
            if self.phase == "waiting":
                self.phase = "started"
                self.idle_since = None
                self.deadline = time.monotonic() + SCAN_TIMEOUT
                self._event("started")
            elif self.phase == "started":
                self._terminal("unknown", "overlapping_scan")

    def on_finished(self, media):
        with self.lock:
            if self.active is None or media != self.active["media"]:
                return
            if self.phase == "started":
                self._terminal("finished")
            elif self.phase == "waiting":
                self._terminal("unknown", "scan_start_not_observed")

    def _clear(self):
        self.active = None
        self.phase = None
        self.idle_since = None
        self.events.clear()
        self._save()

    def flush(self, client):
        """Post ordered events after the acceptance response, retry on network failure."""
        while True:
            with self.lock:
                if self.active is None:
                    return
                if self.active["instance_id"] != client.instance:
                    # No old operation may affect a new Media-Buddy instance.
                    self._clear()
                    return
                if self.phase in ("waiting", "started") and time.monotonic() >= self.deadline:
                    self._terminal("unknown", "scan_callback_timeout")
                # Kodi can terminate a music scan without onScanFinished,
                # e.g. after a scraper error. Do not claim success based
                # only on the GUI condition. Allow the callback a grace
                # period, then report unknown and release the tracker.
                if (self.phase=="started" and self.active["media"]=="music"
                        and self.media_busy is not None):
                    try:busy=self.media_busy("music")
                    except Exception:busy=None
                    if busy is False:
                        if self.idle_since is None:self.idle_since=time.monotonic()
                        elif time.monotonic()-self.idle_since>=MUSIC_IDLE_GRACE:
                            self._terminal("unknown","music_scan_idle_without_finish")
                    else:self.idle_since=None
                if not self.events:
                    return
                event = dict(self.events[0], client_id=client.client_id)
            try:
                client.request("/operations", event)
            except HTTPError as exc:
                if exc.code not in (404, 409):
                    raise
                # Lost/expired operations cannot authorize any subsequent action.
                with self.lock:
                    self._clear()
                return
            with self.lock:
                self.events.pop(0)
                if event["state"] in ("finished", "failed", "unknown"):
                    self._clear()
                    return
