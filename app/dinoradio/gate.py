"""Listening keys: the way in to the stream from outside the house.

Icecast itself has no way to tell listeners apart - anyone with the stream's address can listen - and
Alexa can't send a username or password with a stream, so the check has to be in the link itself.
The gate listens on its own port (8092) and only plays the stream to links with a key that's switched on:

    https://radio.your-domain/listen/<key>

Point the NAS's reverse proxy at this port instead of Icecast's, and the stream can only be reached
from outside with a key. Each device or person gets their own key, which can be switched off at any time
(that also cuts off anyone listening with it, straight away). On the home network the stream itself
still works as before.

The keys are kept in DATA_DIR/listen-keys.json (readable only by the radio).
"""
import datetime
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from . import config

log = logging.getLogger("gate")
KEYS_FILE = os.path.join(config.DATA_DIR, "listen-keys.json")
NAME_OK = re.compile(r"^[\w .'&()-]{1,40}$")
KEY_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"          # no 0/o, 1/l/i - easy to read out or type


def _new_key(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:16] or "key"
    return f"{slug}-" + "".join(secrets.choice(KEY_CHARS) for _ in range(14))      # ~70 bits


class Keys:
    """The list of keys, saved to a file each time it changes."""

    def __init__(self, path=KEYS_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.keys = []          # [{"name", "key", "on", "created", "last_used", "last_from"}]
        self.address = ""       # e.g. https://radio.your-domain - only for showing whole links
        self.load()

    def load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.keys, self.address = d.get("keys", []), d.get("address", "")
        except (OSError, ValueError):
            self.keys = []

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"address": self.address, "keys": self.keys}, f, indent=1)
            os.replace(tmp, self.path)

    def find(self, name_or_key):
        t = (name_or_key or "").strip().lower()
        with self.lock:
            for k in self.keys:
                if k["key"] == t or k["name"].lower() == t:
                    return k
        return None

    def check(self, key):
        """The key's entry if it exists and is switched on."""
        with self.lock:
            for k in self.keys:
                if secrets.compare_digest(k["key"], key):
                    return k if k["on"] else None
        return None

    def add(self, name):
        name = (name or "").strip()
        if not NAME_OK.match(name):
            raise ValueError("Give it a short name (letters, numbers and spaces), e.g. \"Kitchen Echo\"")
        with self.lock:
            if self.find(name):
                raise ValueError(f"There's already a key called {name}")
            k = {"name": name, "key": _new_key(name), "on": True,
                 "created": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), "last_used": None, "last_from": None}
            self.keys.append(k)
            self.save()
        log.info("listening key added: %s", name)
        return k

    def set_on(self, name, on):
        with self.lock:
            k = self.find(name)
            if not k:
                raise ValueError(f"No key called {name}")
            k["on"] = bool(on)
            self.save()
        log.info("listening key %s: %s", "switched on" if on else "switched off", k["name"])
        return k

    def remove(self, name):
        with self.lock:
            k = self.find(name)
            if not k:
                raise ValueError(f"No key called {name}")
            self.keys.remove(k)
            self.save()
        log.info("listening key removed: %s", k["name"])
        return k

    def used(self, k, where):
        with self.lock:
            k["last_used"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            k["last_from"] = where
            try:
                self.save()
            except OSError:
                pass


class Gate:
    def __init__(self, settings):
        self.s = settings
        self.keys = Keys()
        self.lock = threading.Lock()
        self.sessions = {}          # id -> {"key": key, "socket": client socket, "since": time}
        self.refused = 0

    # -- what the status page and the 'dinoradio keys' command see
    def status(self):
        with self.lock:
            live = {}
            for sess in self.sessions.values():
                live[sess["key"]] = live.get(sess["key"], 0) + 1
        with self.keys.lock:
            return {"port": self.s.gate_port, "refused": self.refused, "address": self.keys.address,
                    "keys": [dict(k, listening=live.get(k["key"], 0)) for k in self.keys.keys]}

    def command(self, arg):
        """'keys' commands from the CLI and the status page: list | add NAME | on NAME | off NAME | remove NAME"""
        verb, _, name = (arg or "").strip().partition(" ")
        verb = verb.lower() or "list"
        if verb == "list":
            return self.status()
        if verb == "address":
            a = name.strip().rstrip("/")
            if a and not re.match(r"^https?://[\w.-]+(:\d+)?$", a):
                raise ValueError("That should look like https://radio.your-domain")
            with self.keys.lock:
                self.keys.address = a
                self.keys.save()
            return {"ok": True, "address": a}
        if verb == "add":
            k = self.keys.add(name)
        elif verb in ("on", "off"):
            k = self.keys.set_on(name, verb == "on")
            if verb == "off":
                self.cut_off(k["key"])
        elif verb in ("remove", "delete"):
            k = self.keys.remove(name)
            self.cut_off(k["key"])
        else:
            raise ValueError("Use: list | add NAME | on NAME | off NAME | remove NAME")
        return {"ok": True, "key": k, "path": f"/listen/{k['key']}"}

    def cut_off(self, key):
        """Disconnect anyone listening with this key, now."""
        with self.lock:
            socks = [s["socket"] for s in self.sessions.values() if s["key"] == key]
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if socks:
            log.info("cut off %d listener(s)", len(socks))

    # -- the web side
    def serve(self):
        gate = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "DinoRadio"
            sys_version = ""
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _refuse(self, code=404):
                gate.refused += 1
                time.sleep(0.5)                     # slows down anyone guessing keys
                body = b"Not found"
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _client_ip(self):
                # behind the NAS's reverse proxy, the listener's own address is in X-Forwarded-For
                fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                return fwd or (self.headers.get("X-Real-IP") or "").strip() or self.client_address[0]

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                parts = [unquote(p) for p in urlparse(self.path).path.split("/") if p]
                if len(parts) != 2 or parts[0] != "listen":
                    return self._refuse()
                k = gate.keys.check(parts[1].strip().lower())
                if k is None:
                    log.info("refused a listener with an unknown or switched-off key, from %s", self._client_ip())
                    return self._refuse(403 if gate.keys.find(parts[1]) else 404)
                gate.play(self, k)

        try:
            server = ThreadingHTTPServer(("0.0.0.0", self.s.gate_port), Handler)
            server.daemon_threads = True
            log.info("listening keys: the stream is at /listen/<key> on port %d", self.s.gate_port)
            server.serve_forever()
        except OSError as e:
            log.warning("listening keys not started on port %d: %s", self.s.gate_port, e)

    def play(self, req, k):
        """Pass the stream from Icecast (on the Pi) through to the listener, until either side stops."""
        ip = req._client_ip()
        agent = req.headers.get("User-Agent") or "unknown player"
        headers = {"User-Agent": f"{agent} [key:{k['name']}|ip:{ip}]"}
        if req.headers.get("Icy-MetaData"):
            headers["Icy-MetaData"] = req.headers["Icy-MetaData"]       # song titles in the stream
        conn = http.client.HTTPConnection(self.s.icecast_host, self.s.icecast_port, timeout=20)
        try:
            conn.request(req.command, "/" + self.s.stream_mount, headers=headers)
            up = conn.getresponse()
        except OSError as e:
            log.warning("couldn't reach Icecast for a listener: %s", e)
            conn.close()
            req.send_error(503, "The stream isn't running")
            return
        if up.status != 200:
            conn.close()
            req.send_error(up.status if up.status in (404, 503) else 502)
            return
        req.send_response(200)
        for h, v in up.getheaders():
            if h.lower() in ("content-type",) or h.lower().startswith("icy-") or h.lower().startswith("ice-"):
                req.send_header(h, v)
        req.send_header("Cache-Control", "no-cache, no-store")
        req.end_headers()
        if req.command == "HEAD":
            conn.close()
            return
        sid = id(req)
        with self.lock:
            self.sessions[sid] = {"key": k["key"], "socket": req.connection, "since": time.time()}
        try:
            where = "at home" if ipaddress.ip_address(ip).is_private else "away from home"
        except ValueError:
            where = ""
        self.keys.used(k, where)
        try:
            while True:
                chunk = up.read1(16384)
                if not chunk:
                    break
                req.wfile.write(chunk)
        except (OSError, ValueError):
            pass                                   # the listener went away (or was cut off)
        finally:
            with self.lock:
                self.sessions.pop(sid, None)
            conn.close()
