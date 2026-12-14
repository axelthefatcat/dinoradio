"""Who's listening: the listener list from Icecast, checked every 15 seconds.

Icecast keeps it behind its admin password; the installer leaves a copy of that password where the radio
(and only the radio) can read it. Listeners coming through the reverse proxy on the NAS all appear to
come from the NAS, so for those it can't tell home from away - it says "via the NAS".
"""
import base64
import datetime
import ipaddress
import logging
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import config

log = logging.getLogger("listeners")
PASS_FILE = os.path.join(os.path.dirname(config.SETTINGS_FILE), "icecast-admin.pass")


def describe(agent: str) -> str:
    """What someone's listening on, from the player's user-agent."""
    a = (agent or "").lower()
    for words, name in ((("alexa", "echo", "amazon"), "Amazon Echo"), (("sonos",), "Sonos"),
                        (("vlc",), "VLC"), (("iphone",), "iPhone"), (("ipad",), "iPad"),
                        (("applecoremedia", "itunes", "macintosh"), "Mac / Apple app"),
                        (("android",), "Android"), (("edg/",), "Edge"), (("firefox",), "Firefox"),
                        (("chrome",), "Chrome"), (("safari",), "Safari"), (("lavf", "ffmpeg"), "FFmpeg"),
                        (("winamp",), "Winamp"), (("foobar",), "foobar2000"), (("mpv",), "mpv")):
        if any(w in a for w in words):
            return name
    return (agent or "unknown player").split("/")[0][:30]


def nas_address(folder: str):
    """The IP of the NAS the music comes from (also the reverse proxy, usually), from the mount table."""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                src, mnt, kind = line.split()[:3]
                if kind == "cifs" and folder.startswith(mnt.replace("\\040", " ")) and src.startswith("//"):
                    return socket.gethostbyname(src[2:].split("/")[0])
    except (OSError, socket.error, ValueError):
        pass
    return None


class Listeners:
    def __init__(self, settings, stop: threading.Event):
        self.s = settings
        self.stop = stop
        self.now = []                  # [{"id", "who", "where", "since"}]
        self.peak_today = 0
        self.day = datetime.date.today()
        self.message = ""
        self.nas = nas_address(settings.music_folder)

    def _password(self):
        try:
            with open(PASS_FILE) as f:
                return f.read().strip()
        except OSError:
            return None

    def _where(self, ip):
        if ip == self.nas:
            return "via the NAS"                       # radio.your-domain, from home or away
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return ""
        if a.is_loopback:
            return "on the Pi"
        return "at home" if a.is_private else "away from home"

    def poll(self):
        pw = self._password()
        if not pw:
            self.message = "not available (run update-radio)"
            return None
        s = self.s
        url = (f"http://{s.icecast_host}:{s.icecast_port}/admin/listclients?mount=/"
               f"{urllib.parse.quote(s.stream_mount)}")
        auth = base64.b64encode(f"admin:{pw}".encode()).decode()
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
            root = ET.fromstring(urllib.request.urlopen(req, timeout=5).read())
        except Exception as e:
            self.message = f"can't ask Icecast ({e})"
            return None
        out = []
        for el in root.iter():
            if el.tag.lower() != "listener":
                continue
            f = {c.tag.lower(): (c.text or "") for c in el}
            try:
                connected = int(f.get("connected") or 0)
            except ValueError:
                connected = 0
            agent, ip = f.get("useragent") or "", f.get("ip", "")
            key = None
            m = re.search(r" \[key:(.*?)\|ip:(.*?)\]$", agent)
            if m:                                   # came in through the listening-key gate
                key, ip, agent = m.group(1), m.group(2), agent[:m.start()]
            who = describe(agent) + (f" ({key})" if key else "")
            out.append({"id": f.get("id") or el.get("id") or f.get("ip", ""),
                        "who": who, "where": self._where(ip),
                        "since": time.time() - connected})
        self.message = ""
        return out

    def run(self):
        while not self.stop.is_set():
            got = self.poll()
            if got is not None:
                old = {l["id"]: l for l in self.now}
                new = {l["id"]: l for l in got}
                for i in new.keys() - old.keys():
                    l = new[i]
                    log.info("listener tuned in: %s%s (%d listening)", l["who"],
                             f", {l['where']}" if l["where"] else "", len(new))
                for i in old.keys() - new.keys():
                    l = old[i]
                    mins = (time.time() - l["since"]) / 60
                    log.info("listener left: %s, after %s (%d listening)", l["who"],
                             f"{mins:.0f} min" if mins < 120 else f"{mins / 60:.1f} hours", len(new))
                self.now = got
                if datetime.date.today() != self.day:
                    self.day, self.peak_today = datetime.date.today(), 0
                self.peak_today = max(self.peak_today, len(got))
            self.stop.wait(15)

    def status(self):
        return {"count": len(self.now), "peak_today": self.peak_today, "message": self.message,
                "list": [{"who": l["who"], "where": l["where"], "minutes": int((time.time() - l["since"]) / 60)}
                         for l in sorted(self.now, key=lambda l: l["since"])]}
