"""Kodi service: read configured sources, receive notifications, reconnect."""
import json
import os
import re
import socket
import uuid
import xml.etree.ElementTree as ET

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from connector import Client, LIBRARIES, endpoint, native_paths
from library_query import find
from scan_tracker import ScanTracker

ADDON_ID = "service.mediabuddy"


def log(message, level=xbmc.LOGINFO):
    xbmc.log("[Media-Buddy Connector] " + message, level)


def profile_client_id(addon):
    """Persist a per-profile ID on all Kodi platforms."""
    folder = xbmcvfs.translatePath(addon.getAddonInfo("profile"))
    os.makedirs(folder, exist_ok=True)
    file = os.path.join(folder, "client-id.txt")
    try:
        with open(file, encoding="utf-8") as handle:
            value = handle.read().strip()
        if re.fullmatch(r"kodi-[0-9a-f]{32}", value):
            return value
    except FileNotFoundError:
        pass
    value = "kodi-" + uuid.uuid4().hex
    with open(file + ".tmp", "w", encoding="utf-8") as handle:
        handle.write(value)
    os.replace(file + ".tmp", file)
    return value


def rpc_sources(media):
    reply = json.loads(xbmc.executeJSONRPC(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "Files.GetSources",
        "params": {"media": media}
    })))
    if "error" in reply or not isinstance(reply.get("result"), dict):
        raise ValueError("Kodi source query failed")
    result = reply["result"]
    sources = result.get("sources", [])
    if not isinstance(sources, list):
        raise ValueError("Invalid Kodi source query")
    return [(s.get("label", ""), [s["file"]]) for s in sources]


def read_sources():
    """Only read Kodi configuration, never access a source path itself."""
    file = "special://profile/sources.xml"
    if not xbmcvfs.exists(file):
        return {media: rpc_sources(media) for _, _, media in LIBRARIES}
    handle = xbmcvfs.File(file)
    try:
        xml = handle.read()
    finally:
        handle.close()
    root = ET.fromstring(xml)
    if root.tag != "sources":
        raise ValueError("Invalid sources.xml")
    return {media: [(source.findtext("name", ""), [p.text or "" for p in source.findall("path")])
                    for source in root.findall(media + "/source")]
            for _, _, media in LIBRARIES}


def notify(title, message, duration):
    xbmcgui.Dialog().notification(title, message, xbmcgui.NOTIFICATION_INFO, duration, False)


class ScanMonitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.tracker = None

    def onScanStarted(self, library):
        if self.tracker is not None:
            self.tracker.on_started(library.lower())

    def onScanFinished(self, library):
        if self.tracker is not None:
            self.tracker.on_finished(library.lower())


def scanning():
    return (xbmc.getCondVisibility("Library.IsScanningVideo") or
            xbmc.getCondVisibility("Library.IsScanningMusic"))


def media_scanning(media):
    return bool(xbmc.getCondVisibility({"video":"Library.IsScanningVideo",
                                        "music":"Library.IsScanningMusic"}[media]))


def run_scan(media, path):
    method = {"video": "VideoLibrary.Scan", "music": "AudioLibrary.Scan"}[media]
    # Log the exact spelling passed to Kodi, with any local credentials removed.
    log("Requesting " + method + " for " + repr(native_paths(path)))
    response = json.loads(xbmc.executeJSONRPC(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": method,
        "params": {"directory": path, "showdialogs": False},
    })))
    if "error" in response or response.get("result") != "OK":
        raise RuntimeError("Kodi rejected the scan")


def query_library(args):
    def rpc(method, params):
        response = json.loads(xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        })))
        if "error" in response or not isinstance(response.get("result"),dict):
            raise ValueError("Kodi library query failed")
        return response["result"]
    return find(rpc, args, native_paths)


def main():
    monitor = ScanMonitor()
    addon = xbmcaddon.Addon(ADDON_ID)
    client_id = profile_client_id(addon)
    journal = os.path.join(xbmcvfs.translatePath(addon.getAddonInfo("profile")), "scan-journal.json")
    try:
        tracker = ScanTracker(journal, run_scan, scanning, media_scanning)
    except Exception:
        tracker = None
        log("Scan journal unavailable; library imports disabled", xbmc.LOGWARNING)
    monitor.tracker = tracker
    client = None
    configured = None
    state = None
    log("Service started")
    while not monitor.abortRequested():
        delay = 5
        try:
            # Re-read settings, including while disconnected.
            addon = xbmcaddon.Addon(ADDON_ID)
            host = addon.getSetting("host").strip()
            port = addon.getSetting("port") or "8765"
            name = addon.getSetting("client_name").strip() or ("Kodi " + socket.gethostname())
            current = (host, port, name)
            if current != configured:
                configured = current
                client = None
                state = None
            if not host:
                if state != "unconfigured":
                    log("Set the Media-Buddy IPv4 address in add-on settings")
                    state = "unconfigured"
            else:
                if client is None:
                    client = Client(endpoint(host, port), client_id, name, read_sources, notify, tracker, query_library)
                client.poll()
                if client.connected:
                    if state != "connected":
                        log("Connected to Media-Buddy; source counts: " +
                            ", ".join("{}={}".format(k, len(v)) for k, v in client.snapshots.items()))
                        state = "connected"
                    delay = client.interval
                else:
                    state = "disconnected"
        except Exception as exc:
            if client is not None:
                client.connected = False
            if state != "disconnected":
                log("Connection or source query failed ({}); retrying".format(type(exc).__name__),
                    xbmc.LOGWARNING)
                state = "disconnected"
        if monitor.waitForAbort(delay):
            break
    log("Service stopped")


if __name__ == "__main__":
    main()
