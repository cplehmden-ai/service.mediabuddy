"""Media-Buddy API v1 client. No dependencies outside Python's standard library."""
import hashlib
import ipaddress
import json
import time
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from urllib.request import build_opener, ProxyHandler, Request, HTTPRedirectHandler
from scan_tracker import ScanError
from library_paths import scan_native, component

LIBRARIES = (
    ("videos", "Video", "video"),
    ("music", "Music", "music"),
    ("pictures", "Pictures", "pictures"),
)
CAPABILITIES = ("sources.read", "notification.show")
NETWORKS = tuple(ipaddress.IPv4Network(n) for n in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def endpoint(host, port):
    ip = ipaddress.IPv4Address(host.strip())
    if str(ip) != "127.0.0.1" and not any(ip in n for n in NETWORKS):
        raise ValueError("Expected private IPv4 address or 127.0.0.1")
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    return "http://{}:{}/api/v1".format(ip, port)


def raw_native_paths(path):
    if not isinstance(path, str) or not path.strip():
        return []
    if path.lower().startswith("multipath://"):
        return [p for part in path[len("multipath://"):].strip("/").split("/")
                if part for p in raw_native_paths(unquote(part))]
    return [path]


def native_paths(path):
    """Preserve native paths. Unpack Kodi multipath and remove URI userinfo."""
    if not isinstance(path, str) or not path.strip():
        return []
    if path.lower().startswith("multipath://"):
        return [p for part in path[len("multipath://"):].strip("/").split("/")
                for p in native_paths(unquote(part)) if part]
    if "://" in path:
        try:
            parts = urlsplit(path)
            if "@" in parts.netloc:
                path = urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[1],
                                   parts.path, parts.query, parts.fragment))
        except ValueError:
            # Do not publish malformed URI strings (potential credentials).
            return []
    return [path]


def make_sources(media, entries):
    result = {}
    for entry in entries:
        label = entry[0]
        paths = list(dict.fromkeys(p for path in entry[1] for p in native_paths(path)))
        if not paths:
            continue
        label = label.strip() if isinstance(label, str) else ""
        label = label or "Unnamed source"
        key = hashlib.sha256(json.dumps([media, label, paths], ensure_ascii=False)
                             .encode("utf-8")).hexdigest()[:32]
        result[key] = {"source_id": key, "name": label[:512],
                       "media_type": media, "paths": paths}
    return list(result.values())


class ProtocolError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The configured private IPv4 endpoint is the only allowed destination.
        return None


class Client:
    def __init__(self, base, client_id, name, read_sources, notify, scan_tracker=None, library_query=None):
        self.base = base
        self.client_id = client_id
        self.name = name[:512]
        self.read_sources = read_sources
        self.notify = notify
        self.scan_tracker = scan_tracker
        self.library_query = library_query
        self.series_transfer = False
        self.music_transfer = False
        self.tracked_scan = False
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.instance = None
        self.connected = False
        self.interval = 2
        self.cache = OrderedDict()
        self.snapshots = {}
        self.last_source_check = 0

    def request(self, route, payload=None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(self.base + route, data=data,
                      headers={"Content-Type": "application/json"} if data is not None else {})
        with self.opener.open(req, timeout=4) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ProtocolError("Response too large")
        result = json.loads(raw.decode("utf-8"))
        if not isinstance(result, dict):
            raise ProtocolError("Invalid response")
        return result

    def connect(self):
        info = self.request("/info")
        if info.get("api_version") != 1 or info.get("product") != "Media-Buddy":
            raise ProtocolError("Incompatible Media-Buddy API")
        self.tracked_scan = self.scan_tracker is not None and "tracked_scan_v1" in info.get("features", [])
        self.series_transfer = self.tracked_scan and self.library_query is not None and "series_transfer_v1" in info.get("features", [])
        self.music_transfer = self.series_transfer and "music_transfer_v1" in info.get("features", [])
        caps = list(CAPABILITIES) + (["library.scan"] if self.tracked_scan else [])
        if self.series_transfer:caps.append("library.find")
        registration = self.request("/clients", {
            "client_id": self.client_id, "name": self.name, "system": "kodi",
            "roles": ["library", "notification"], "capabilities": caps,
            "features": ([feature for feature in ("series_transfer_v1", "series_batch_v1", "native_scan_path_v1", "movie_transfer_v1", "musicvideo_transfer_v1", "music_transfer_v1")
                          if feature in info.get("features", [])] if self.series_transfer else []),
            "libraries": [{"library_id": lid, "name": name, "media_type": media}
                          for lid, name, media in LIBRARIES],
        })
        instance = registration.get("instance_id")
        if not instance or instance != info.get("instance_id"):
            raise ProtocolError("Server restarted during registration")
        if instance != self.instance:
            self.cache.clear()
        self.instance = instance
        self.interval = max(1, min(30, int(registration.get("poll_interval_seconds", 2))))
        self.snapshots.clear()
        self.publish_sources(force=True)
        self.connected = True

    def publish_sources(self, library_id=None, force=False):
        selected = [(lid, media) for lid, _, media in LIBRARIES
                    if library_id is None or library_id == lid]
        if not selected:
            raise ProtocolError("Unknown library")
        all_sources = self.read_sources()
        counts = {}
        for lid, media in selected:
            sources = make_sources(media, all_sources[media])
            if force or self.snapshots.get(lid) != sources:
                self.request("/sources", {"client_id": self.client_id,
                             "library_id": lid, "sources": sources})
                self.snapshots[lid] = sources
            counts[lid] = len(sources)
        if library_id is None:
            self.last_source_check = time.monotonic()
        return counts

    def scan_target(self, event):
        # Resolve at execution time from the CURRENT Kodi configuration; never
        # accept arbitrary directory strings from the remote server.
        lid, source_id = event.get("library_id"), event.get("source_id")
        media = {"videos": "video", "music": "music"}.get(lid)
        args = event.get("arguments") or {}
        index = args.get("path_index")
        if not self.tracked_scan or media is None or args.get("tracked") is not True or type(index) is not int:
            raise ScanError("invalid_scan_target")
        entries = self.read_sources()[media]
        for entry in entries:
            sources = make_sources(media, [entry])
            if not sources or sources[0]["source_id"] != source_id:
                continue
            paths = sources[0]["paths"]
            if not 0 <= index < len(paths):
                break
            target = paths[index]
            # Kodi gets its original configured path, including any local
            # credentials. The HTTP server only sees the sanitized version.
            for path in entry[1]:
                for raw in raw_native_paths(path):
                    if native_paths(raw) == [target]:
                        relative = args.get("relative_path")
                        if relative is not None:
                            if not self.series_transfer or not isinstance(relative,list) or not 1<=len(relative)<=32:
                                raise ScanError("invalid_scan_subdirectory")
                            try:
                                raw=scan_native(raw,[component(p) for p in relative],args.get("native_path"))
                            except ValueError as exc:
                                raise ScanError("invalid_scan_subdirectory") from exc
                        elif args.get("native_path") is not None:
                            raise ScanError("invalid_scan_subdirectory")
                        return media, raw
        raise ScanError("source_changed_or_missing")

    def dispatch(self, event):
        command_id = event.get("command_id")
        if not isinstance(command_id, str) or not command_id or event.get("client_id") != self.client_id:
            raise ProtocolError("Invalid command")
        if command_id in self.cache:
            return self.cache[command_id]
        command = event.get("command")
        args = event.get("arguments") or {}
        result, error = None, None
        try:
            expires = datetime.fromisoformat(event["expires_at"])
            if datetime.now(timezone.utc) >= expires:
                raise ValueError("Command expired")
            if command == "sources.read":
                result = {"counts": self.publish_sources(event.get("library_id"), force=True)}
            elif command == "library.find":
                kind=args.get("media_type")
                lid=event.get("library_id")
                music=kind in ("songs","music_settings")
                if not self.series_transfer or (music and not self.music_transfer) or lid!=("music" if music else "videos"):
                    raise ScanError("unsupported_library_lookup")
                result = self.library_query(args)
            elif command == "library.scan":
                media, target = self.scan_target(event)
                result = self.scan_tracker.begin(self.instance, command_id, media, target)
            elif command == "notification.show":
                title = args.get("title", "Media-Buddy")
                message = args.get("message", "")
                duration = args.get("duration_ms", 5000)
                if not isinstance(title, str) or not isinstance(message, str) or not message.strip():
                    raise ValueError("Invalid notification")
                if type(duration) is not int:
                    raise ValueError("Invalid duration")
                self.notify(title[:128], message[:1024], max(1000, min(15000, duration)))
                result = {"displayed": True}
            else:
                raise ValueError("Unsupported command")
        except ScanError as exc:
            error = str(exc)
        except (OSError, HTTPError):
            # Retry a failed transport, not a notification already displayed.
            raise
        except Exception as exc:
            # Never include paths or credentials in the response.
            error = "Command failed: {}".format(type(exc).__name__)
        answer = {"client_id": self.client_id, "command_id": command_id,
                  "ok": error is None, "result": result, "error": error}
        self.cache[command_id] = answer
        while len(self.cache) > 256:
            self.cache.popitem(last=False)
        return answer

    def poll(self):
        if not self.connected:
            self.connect()
        response = self.request("/events?client_id=" + quote(self.client_id, safe=""))
        if response.get("instance_id") != self.instance:
            self.connected = False
            return
        for event in response.get("events", []):
            answer = self.dispatch(event)
            try:
                self.request("/responses", answer)
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                # A command may expire during execution. Reconnect in case
                # the server lost its registration meanwhile.
                self.connected = False
                return
        if self.tracked_scan:
            self.scan_tracker.flush(self)
        if time.monotonic() - self.last_source_check >= 60:
            self.publish_sources()
