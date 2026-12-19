"""What's on air, for apps: a small read-only web service, separate from the status page.

    GET /nowplaying.json      the song on air (with when it started and how long it plays), the next few
                              with estimated times, and the last few played
    GET /art/<id>/cover       the album cover embedded in a song's file (or cover.jpg / folder.jpg beside it)
    GET /art/<id>/artist      the artist picture embedded in the file (404 if it hasn't one)

Nothing here changes the radio, and pictures are only served for songs it has just played, is playing or
is about to play - so it's safe to put this port on the internet behind a reverse proxy, unlike the
status page. Picture links are relative to this service's own address.
"""
import collections
import hashlib
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    import mutagen
except ImportError:          # pragma: no cover
    mutagen = None

log = logging.getLogger("nowplaying")

COVER_FILES = ("cover.jpg", "folder.jpg", "front.jpg", "cover.png", "folder.png")


def _art_id(path):
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return hashlib.sha1(f"{path}|{size}".encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _mime(data):
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


def pictures(path):
    """{"cover": bytes or None, "artist": bytes or None} from a song's file."""
    out = {"cover": None, "artist": None}
    if mutagen is not None:
        try:
            f = mutagen.File(path)
        except Exception as e:
            log.debug("pictures unreadable %s: %s", path, e)
            f = None
        found = []                                          # (picture type, data)
        if f is not None:
            for p in getattr(f, "pictures", None) or []:    # FLAC, Ogg
                found.append((p.type, p.data))
            tags = getattr(f, "tags", None)
            if tags is not None and hasattr(tags, "getall"):    # MP3 (ID3)
                for p in tags.getall("APIC"):
                    found.append((int(p.type), p.data))
            if tags is not None and not found:
                try:
                    for c in tags.get("covr") or []:            # MP4 / M4A
                        found.append((3, bytes(c)))
                except Exception:
                    pass
        for ptype, data in found:
            if ptype == 3 and not out["cover"]:
                out["cover"] = data
            elif ptype == 8 and not out["artist"]:              # 8 = artist / performer
                out["artist"] = data
        if not out["cover"]:
            others = [d for t, d in found if t not in (8,)]
            out["cover"] = others[0] if others else None
    if not out["cover"]:
        folder = os.path.dirname(path)
        for name in COVER_FILES:
            p = os.path.join(folder, name)
            if os.path.isfile(p):
                try:
                    with open(p, "rb") as fh:
                        out["cover"] = fh.read()
                    break
                except OSError:
                    pass
    return out


class Art:
    """Pictures for the songs around now, kept in memory - and the only ones that can be fetched."""

    def __init__(self, keep=24):
        self.keep = keep
        self.lock = threading.Lock()
        self.paths = collections.OrderedDict()      # id -> path, newest last
        self.cache = collections.OrderedDict()      # id -> pictures

    def register(self, path):
        if not path:
            return None
        aid = _art_id(path)
        with self.lock:
            self.paths[aid] = path
            self.paths.move_to_end(aid)
            while len(self.paths) > self.keep * 2:
                self.paths.popitem(last=False)
        return aid

    def get(self, aid):
        with self.lock:
            if aid in self.cache:
                self.cache.move_to_end(aid)
                return self.cache[aid]
            path = self.paths.get(aid)
        if path is None:
            return None
        pics = pictures(path)
        with self.lock:
            self.cache[aid] = pics
            while len(self.cache) > self.keep:
                self.cache.popitem(last=False)
        return pics

    def links(self, path):
        """The picture links for a song ({"cover": url or None, "artist_image": url or None})."""
        aid = self.register(path)
        pics = self.get(aid) if aid else None
        if not pics:
            return {"cover": None, "artist_image": None}
        return {"cover": f"/art/{aid}/cover" if pics["cover"] else None,
                "artist_image": f"/art/{aid}/artist" if pics["artist"] else None}


def now_playing(brain, art):
    st = brain.status()
    out = {"station": brain.s.name, "server_time": round(time.time(), 1), "state": st.get("state")}
    n = brain.now
    now = None
    if n is not None and n.started:
        nt = brain._now_timing()
        elapsed, length = (nt if nt else (time.time() - n.started, 0))
        row = n.row or {}
        now = {"artist": n.artist, "title": n.title, "album": row.get("album") or "",
               "year": row.get("year") or row.get("tag_year") or None,
               "chart": brain._chart(n.row), "kind": n.kind, "dj": n.script or None, "bpm": brain._bpm(n.row),
               "presenter": st.get("presenter"),
               "started_at": round(time.time() - elapsed, 1), "elapsed": round(elapsed, 1),
               "length": round(length, 1), "id": _art_id(n.path) if n.path else None}
        now.update(art.links(n.path))
    out["now"] = now
    nxt = []
    for c in st.get("upcoming") or []:
        d = {"artist": c.get("artist"), "title": c.get("title"), "album": c.get("album") or "",
             "chart": c.get("chart"), "kind": c.get("kind"), "eta": c.get("eta_ts"), "bpm": c.get("bpm"),
             "presenter": c.get("presenter")}
        d.update(art.links(c.get("path")))
        nxt.append(d)
    out["next"] = nxt
    played = []
    skip = 1 if n is not None else 0
    for h in brain.history[skip:skip + 5]:
        d = {"artist": h[1], "title": h[2], "kind": h[3], "chart": h[4] if len(h) > 4 else None,
             "album": h[6] if len(h) > 6 else "", "started_at": round(h[7]) if len(h) > 7 else None,
             "bpm": h[8] if len(h) > 8 else None}
        d.update(art.links(h[5] if len(h) > 5 else None))
        played.append(d)
    out["played"] = played
    return out


def serve(brain, port: int):
    art = Art()

    class Handler(BaseHTTPRequestHandler):
        server_version = "DinoRadio"
        sys_version = ""

        def log_message(self, *a):
            pass

        def _send(self, body, ctype, code=200, cache="no-store"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", cache)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            try:
                if parts in (["nowplaying.json"], ["nowplaying"]):
                    return self._send(json.dumps(now_playing(brain, art)), "application/json")
                if len(parts) == 3 and parts[0] == "art" and parts[2] in ("cover", "artist"):
                    pics = art.get(parts[1])
                    data = pics and pics[parts[2]]
                    if data:
                        # the id changes if the file does, so the picture can be kept for a day
                        return self._send(data, _mime(data), cache="public, max-age=86400")
                return self._send("Not found", "text/plain", 404)
            except Exception as e:
                log.warning("now playing request failed: %s", e)
                return self._send("Sorry", "text/plain", 500)

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        server.daemon_threads = True
        log.info("now playing (for apps) on port %d", port)
        server.serve_forever()
    except OSError as e:
        log.warning("now playing not started on port %d: %s", port, e)
