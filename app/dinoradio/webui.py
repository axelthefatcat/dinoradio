"""The radio's web page: http://<the Pi>:8080 - live status, a player for the stream, and the log."""
import collections
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("web")


class LogBuffer(logging.Handler):
    """Keeps the most recent log lines for the web page."""

    def __init__(self, size=600):
        super().__init__()
        self.lines = collections.deque(maxlen=size)
        self.seq = 0
        self.buf_lock = threading.Lock()

    def emit(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        with self.buf_lock:
            self.seq += 1
            self.lines.append({"n": self.seq, "t": time.strftime("%H:%M:%S", time.localtime(record.created)),
                               "level": record.levelname, "src": record.name, "msg": msg})

    def since(self, n):
        with self.buf_lock:
            return [l for l in self.lines if l["n"] > n]


LOG = LogBuffer()


def serve(brain, port: int):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ctype, code=200):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/":
                self._send(PAGE, "text/html; charset=utf-8")
            elif url.path == "/api/status":
                st = brain.status()
                st["stream_port"] = brain.s.icecast_port
                st["stream_mount"] = brain.s.stream_mount
                self._send(json.dumps(st), "application/json")
            elif url.path == "/api/bpm-fixes":
                # tempos corrected here, for the Mac's analyse-music to write into the songs' BPM tags
                body = "".join(f"{path}\t{bpm}\n" for path, bpm in brain.bpm_fixes())
                self._send("# path in the music folder<TAB>BPM\n" + body, "text/plain; charset=utf-8")
            elif url.path == "/api/log":
                after = int((parse_qs(url.query).get("after") or ["0"])[0] or 0)
                self._send(json.dumps(LOG.since(after)), "application/json")
            elif url.path == "/api/live":
                q = parse_qs(url.query)
                if "for" in q:       # the styles to list for a selection that isn't applied yet
                    info = brain.live_info(genres=q.get("genre", []), groups=q.get("group", []),
                                           decades=q.get("decade", []))
                else:
                    lv = brain.picker.live
                    info = brain.live_info(genres=lv["genres"], groups=lv["groups"], decades=lv.get("decades") or [])
                self._send(json.dumps(info), "application/json")
            else:
                self._send("Not found", "text/plain", 404)

        def do_POST(self):
            url = urlparse(self.path)
            if url.path == "/api/bpm":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    factor = float(json.loads(self.rfile.read(min(n, 200)) or b"{}").get("factor") or 0)
                    reply, code = brain.fix_bpm(factor), 200
                except ValueError as e:
                    reply, code = {"ok": False, "message": str(e)}, 400
                return self._send(json.dumps(reply), "application/json", code)
            if url.path == "/api/keys":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 2000:
                        raise ValueError("too big")
                    cmd = str(json.loads(self.rfile.read(n) or b"{}").get("cmd") or "")
                    reply = brain.gate.command(cmd)
                    code = 200
                except ValueError as e:
                    reply, code = {"ok": False, "message": str(e)}, 400
                return self._send(json.dumps(reply), "application/json", code)
            if url.path != "/api/live":
                return self._send("Not found", "text/plain", 404)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 100_000:
                    raise ValueError("too big")
                body = json.loads(self.rfile.read(n) or b"{}")
                ok, msg = brain.set_live(body.get("genres") or [], body.get("groups") or [], body.get("styles") or [],
                                         body.get("not_genres") or [], body.get("not_styles") or [],
                                         body.get("decades") or [], body.get("tempos") or [])
            except Exception as e:
                log.warning("mix change from the web page failed: %s", e)
                ok, msg = False, "That didn't work - see the log."
            self._send(json.dumps({"ok": ok, "message": msg}), "application/json", 200 if ok else 400)

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        server.daemon_threads = True
        log.info("web page on port %d", port)
        server.serve_forever()
    except OSError as e:
        log.warning("web page couldn't start on port %d: %s", port, e)


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dino's Radio</title>
<style>
  :root {
    --bg: #0d0f1f; --panel: #161a33; --panel2: #1d2242; --line: #2a3060;
    --text: #eef0ff; --muted: #9aa0c0; --pink: #e84fa6; --blue: #3fa9f5; --violet: #8a5cf6;
    --amber: #f5a524; --green: #3ddc84; --red: #ff5a5f;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text);
    font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  body { display: flex; flex-direction: column; }
  .top { flex: 0 1 auto; overflow-y: auto; padding: 10px 22px 10px; min-height: 0; }
  .bottom { flex: 1 1 0; min-height: 80px;    /* the log takes whatever height is left, however long it gets */ display: flex; flex-direction: column;
    border-top: 1px solid var(--line); background: #080a16; }
  header { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; margin-bottom: 10px; }
  h1 { margin: 0; font-size: 24px; letter-spacing: .02em;
    background: linear-gradient(90deg, var(--blue), var(--violet), var(--pink));
    -webkit-background-clip: text; background-clip: text; color: transparent; }
  .badge { font-weight: 700; font-size: 12px; letter-spacing: .12em; padding: 4px 10px; border-radius: 99px; }
  .onair { background: rgba(61,220,132,.15); color: var(--green); border: 1px solid var(--green); }
  .standby { background: rgba(245,165,36,.15); color: var(--amber); border: 1px solid var(--amber); }
  .off { background: rgba(255,90,95,.15); color: var(--red); border: 1px solid var(--red); }
  .grid { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr); gap: 14px; }
  /* the right-hand box takes its height from the left-hand column (coming up + now + just played) */
  .side { position: relative; min-height: 420px; }
  .card.tabbox { position: absolute; inset: 0; display: flex; flex-direction: column; padding: 0; overflow: hidden; }
  .tabs { display: flex; border-bottom: 1px solid var(--line); flex: 0 0 auto; }
  .tabs button { flex: 1; border-radius: 0; background: transparent; color: var(--muted); padding: 11px 10px;
    font-size: 12px; letter-spacing: .16em; text-transform: uppercase; border-bottom: 2px solid transparent; }
  .tabs button[aria-selected=true] { color: var(--text); border-bottom-color: var(--pink); background: var(--panel2); }
  .tabs button:first-child { border-top-left-radius: 14px; }
  .tabs button:last-child { border-top-right-radius: 14px; }
  .pane { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 12px 16px 14px; }
  .pane .mixtools button { padding: 6px 16px; }
  .pane .mixtools input[type=search] { padding: 5px 10px; }
  .pane[hidden] { display: none; }
  .small { font-size: 12px; }
  .bpm { color: var(--muted); font-weight: 400; font-size: .82em; white-space: nowrap; }
  .bpmfix { margin-top: 6px; font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 6px; }
  .bpmfix[hidden] { display: none; }
  .bpmfix button { padding: 2px 10px; font-size: 13px; }
  .tog .rng { color: var(--muted); font-size: 11px; margin-left: 2px; }
  .keys input[type=text] { background: var(--panel2); border: 1px solid var(--line); color: var(--text);
    border-radius: 8px; padding: 5px 9px; font: inherit; }
  #keyAddr { width: 230px; margin: 4px 4px 6px 0; }
  .keys button.small, .keyrow button { padding: 4px 10px; font-size: 12px; }
  .keyrow { display: grid; grid-template-columns: 1fr auto; gap: 2px 10px; padding: 7px 0; border-bottom: 1px solid var(--line); }
  .keyrow .kn { font-weight: 600; }
  .keyrow .kn .koff { color: var(--red); font-weight: 400; margin-left: 6px; font-size: 12px; }
  .keyrow .kl { grid-column: 1 / -1; font: 12px ui-monospace, Consolas, monospace; color: var(--muted); word-break: break-all; }
  .keyrow .kb { display: flex; gap: 6px; }
  .keyadd { display: flex; gap: 8px; margin-top: 10px; }
  .keyadd button { padding: 6px 16px; }
  .keyadd input { flex: 1; min-width: 0; }
  #paneMix:not([hidden]) { display: flex; flex-direction: column; }
  #paneMix .genres { flex: 1 1 0; min-height: 56px; max-height: none; align-content: flex-start; }
  #paneMix > * { flex-shrink: 0; }
  #paneMix > .genres { flex-shrink: 1; }
  @media (max-width: 820px) {
    .grid { grid-template-columns: 1fr; }
    .side { min-height: 0; }
    .card.tabbox { position: static; height: 80vh; }
  }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 12px 16px; }
  .label { font-size: 11px; letter-spacing: .16em; text-transform: uppercase; color: var(--muted); margin-bottom: 6px; }
  .now-title { font-size: 23px; font-weight: 700; line-height: 1.2; }
  .now-artist { font-size: 17px; color: var(--muted); margin-top: 1px; }
  .chip { display: inline-block; font-size: 12px; font-weight: 700; padding: 2px 8px; border-radius: 6px;
    background: rgba(245,165,36,.16); color: var(--amber); margin-left: 6px; vertical-align: middle; }
  .dj { margin-top: 8px; font-style: italic; color: #cfd3ff; border-left: 3px solid var(--violet); padding-left: 10px; }
  .grid > div > .card + .card { margin-top: 12px; }
  .nowcard { border-color: var(--violet); box-shadow: 0 0 0 1px rgba(138,92,246,.35), 0 8px 30px rgba(138,92,246,.12); }
  .hint { text-transform: none; letter-spacing: normal; font-size: 11px; color: #6b7199; margin-left: 6px; }
  .prog { margin-top: 8px; }
  .prog .bar { height: 5px; }
  .progt { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted);
    font-variant-numeric: tabular-nums; margin-top: 3px; }
  ol.tl li { align-items: baseline; }
  ol.tl li:last-child { border-bottom: 0; }
  ol.tl .when { min-width: 3.2em; }
  ol.tl .what { flex: 1; min-width: 0; }
  ol.tl .a { color: var(--muted); }
  ol.tl .in { color: #6b7199; font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .player { display: flex; align-items: center; gap: 14px; margin-top: 10px; }
  .player button { padding: 7px 18px; }
  button { font: inherit; font-weight: 700; border: 0; border-radius: 99px; padding: 10px 20px; cursor: pointer;
    color: white; background: linear-gradient(90deg, var(--violet), var(--pink)); }
  button:focus-visible { outline: 3px solid var(--blue); outline-offset: 2px; }
  input[type=range] { width: 120px; accent-color: var(--pink); }
  .muted { color: var(--muted); font-size: 13px; }
  .stats { display: grid; grid-template-columns: auto 1fr; gap: 6px 14px; font-size: 14px; }
  .stats div:nth-child(odd) { color: var(--muted); white-space: nowrap; }
  .bar { height: 6px; background: var(--panel2); border-radius: 99px; overflow: hidden; margin-top: 4px; }
  .bar i { display: block; height: 100%; background: linear-gradient(90deg, var(--blue), var(--violet)); width: 0; }
  ol { margin: 0; padding-left: 0; list-style: none; }
  ol li { display: flex; gap: 10px; padding: 3px 0; border-bottom: 1px solid #20254a; font-size: 14px; }
  ol li .when { color: var(--muted); font-variant-numeric: tabular-nums; }
  ol li .sb { color: var(--amber); font-size: 12px; }
  .loghead { display: flex; justify-content: space-between; align-items: center; padding: 6px 14px;
    font-size: 11px; letter-spacing: .16em; text-transform: uppercase; color: var(--muted); border-bottom: 1px solid #1a1e3a; }
  .loghead label { letter-spacing: normal; text-transform: none; font-size: 12px; }
  #log { flex: 1 1 0; min-height: 0; overflow-y: auto; padding: 6px 14px 10px; font: 12.5px/1.5 ui-monospace, "Cascadia Mono", Consolas, monospace; }
  #log .l { white-space: pre-wrap; word-break: break-word; }
  #log .t { color: #6b7199; }
  #log .WARNING { color: var(--amber); } #log .ERROR, #log .CRITICAL { color: var(--red); }
  #log .src { color: var(--blue); }
  .err { color: var(--red); }
  .mixrow { display: flex; flex-wrap: wrap; gap: 8px; margin: 4px 0 12px; }
  .tog { display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 99px; cursor: pointer;
    border: 1px solid var(--line); background: var(--panel2); color: var(--muted); font-size: 14px; user-select: none; }
  .tog input { display: none; }
  .tog.on { border-color: var(--pink); color: var(--text); background: rgba(232,79,166,.16); }
  .tog.no { border-color: var(--red); color: var(--red); background: rgba(255,90,90,.10); text-decoration: line-through; }
  .tog .n { display: inline-block; }        /* keeps the count from being crossed out */
  .tog .n { font-size: 12px; color: var(--muted); }
  .genres { max-height: 190px; overflow-y: auto; display: flex; flex-wrap: wrap; gap: 6px; padding: 2px; }
  .genres .tog { padding: 4px 10px; font-size: 13px; }
  .mixtools { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-top: 12px; }
  .mixtools input[type=search] { flex: 1; min-width: 140px; font: inherit; color: var(--text); background: var(--panel2);
    border: 1px solid var(--line); border-radius: 8px; padding: 7px 10px; }
  button.ghost { background: transparent; border: 1px solid var(--line); color: var(--muted); font-weight: 600; }
  #mixMsg { margin-top: 10px; font-size: 13px; color: var(--muted); }
  #mixMsg.bad { color: var(--amber); }
</style>
</head>
<body>
<div class="top">
  <header>
    <h1 id="station">Dino's Radio</h1>
    <span id="state" class="badge off">CONNECTING</span>
    <span class="muted" id="updated"></span>
  </header>
  <div class="grid">
    <div>
      <div class="card">
        <div class="label">Coming up <span class="hint">times are estimates</span></div>
        <ol class="tl" id="upcoming"><li class="muted">Planning…</li></ol>
      </div>
      <div class="card nowcard">
        <div class="label">Now playing</div>
        <div class="now-title" id="nowTitle">—</div>
        <div class="now-artist" id="nowArtist"></div>
        <div class="bpmfix" id="bpmFix" hidden>Tempo wrong?
          <button type="button" class="ghost" data-f="0.5" title="Halve the tempo">&frac12;</button>
          <button type="button" class="ghost" data-f="2" title="Double the tempo">&times;2</button>
          <span id="bpmMsg"></span></div>
        <div class="prog" id="prog" hidden>
          <div class="bar"><i id="progBar"></i></div>
          <div class="progt"><span id="progEl"></span><span id="progLeft"></span></div>
        </div>
        <div class="dj" id="nowDj" hidden></div>
        <div class="player">
          <button id="play" aria-label="Listen to the stream">▶ Listen</button>
          <label class="muted">Volume <input id="vol" type="range" min="0" max="1" step="0.05" value="0.8"></label>
          <span class="muted" id="pstate"></span>
        </div>
        <audio id="audio" preload="none"></audio>
      </div>
      <div class="card">
        <div class="label">Just played</div>
        <ol class="tl" id="played"><li class="muted">Nothing yet</li></ol>
      </div>
    </div>
    <div class="side">
    <div class="card tabbox">
      <div class="tabs" role="tablist">
        <button type="button" role="tab" id="tabMix" aria-controls="paneMix" aria-selected="true">Mix</button>
        <button type="button" role="tab" id="tabStation" aria-controls="paneStation" aria-selected="false">Station</button>
      </div>
      <div class="pane" id="paneMix" role="tabpanel" aria-labelledby="tabMix">
      <div class="muted" style="margin-bottom:6px">Play</div>
      <div class="mixrow" id="groups"></div>
      <div class="muted" style="margin-bottom:6px">Decades <span id="decadeSummary"></span></div>
      <div class="mixrow" id="decades"></div>
      <div class="muted" style="margin-bottom:6px">Tempo <span id="tempoSummary"></span></div>
      <div class="mixrow" id="tempos"></div>
      <div class="muted" style="margin-bottom:6px">Genres <span id="genreSummary"></span></div>
      <div class="mixtools" style="margin:0 0 8px">
        <input type="search" id="genreFind" placeholder="Find a genre…" aria-label="Find a genre">
        <button class="ghost" id="allGenres" type="button">All genres</button>
      </div>
      <div class="genres" id="genres"></div>
      <div class="muted" style="margin:14px 0 6px">Styles<span id="styleFor"></span> <span id="styleSummary"></span></div>
      <div class="mixtools" style="margin:0 0 8px">
        <input type="search" id="styleFind" placeholder="Find a style…" aria-label="Find a style">
        <button class="ghost" id="allStyles" type="button">All styles</button>
      </div>
      <div class="genres" id="styles"></div>
      <div class="mixtools">
        <button id="applyMix" type="button">Apply</button>
        <button class="ghost" id="resetMix" type="button">Back to normal</button>
        <span class="muted" id="mixCount"></span>
      </div>
      <div id="mixMsg"></div>
      </div>
      <div class="pane" id="paneStation" role="tabpanel" aria-labelledby="tabStation" hidden>
      <div class="stats">
        <div>NAS</div><div id="nas"></div>
        <div>Library</div><div id="library"></div>
        <div>Chart positions</div><div><span id="charts"></span><div class="bar"><i id="chartsBar"></i></div></div>
        <div>Levelling</div><div><span id="levelling"></span><div class="bar"><i id="levelBar"></i></div></div>
        <div>Listeners</div><div id="listeners"></div>
        <div>Mix</div><div id="mixNow"></div>
        <div>Presenter</div><div id="presenter"></div>
        <div>DJ</div><div id="dj"></div>
        <div>Voiced ahead</div><div id="ahead"></div>
        <div>Standby</div><div id="standby"></div>
        <div>Weather</div><div id="weather"></div>
        <div>Backup</div><div id="backup"></div>
        <div>Up for</div><div id="uptime"></div>
        <div>Stream</div><div id="stream" style="word-break:break-all"></div>
      </div>
      <div class="keys">
        <div class="label" style="margin-top:16px">Listening keys <span class="hint">the way in from outside the house</span></div>
        <div class="muted small">Your HTTPS address:
          <input id="keyAddr" type="text" placeholder="https://radio.your-domain" spellcheck="false">
          <button type="button" id="keyAddrSave" class="small ghost">Save</button></div>
        <div id="keyList"></div>
        <div class="keyadd"><input id="keyName" type="text" placeholder="New key, e.g. Kitchen Echo" maxlength="40">
          <button type="button" id="keyAdd">Add key</button></div>
        <div id="keyMsg" class="muted small"></div>
      </div>
      </div>
    </div>
    </div>
  </div>
</div>
<div class="bottom">
  <div class="loghead"><span>Log</span><label><input type="checkbox" id="follow" checked> Follow</label></div>
  <div id="log" aria-live="off"></div>
</div>
<script>
const $ = id => document.getElementById(id);

// Mix / Station tabs (the choice is remembered in this browser)
function showTab(name) {
  for (const [t, pane] of [["Mix", "paneMix"], ["Station", "paneStation"]]) {
    const on = t === name;
    $("tab" + t).setAttribute("aria-selected", on);
    $(pane).hidden = !on;
  }
  try { localStorage.setItem("dinoradio-tab", name); } catch (e) {}
}
$("tabMix").onclick = () => showTab("Mix");
$("tabStation").onclick = () => showTab("Station");
try { if (localStorage.getItem("dinoradio-tab") === "Station") showTab("Station"); } catch (e) {}
const audio = $("audio");
let streamUrl = "";
let playing = false;

function fmtMinutes(m) {
  if (m == null) return "";
  const d = Math.floor(m / 1440), h = Math.floor((m % 1440) / 60), mm = m % 60;
  return (d ? d + "d " : "") + (h ? h + "h " : "") + mm + "m";
}
function chip(text) { return text ? ' <span class="chip">' + esc(text) + '</span>' : ""; }
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }

// ------------------------------------------------------------------ the mix panel
const GROUP_NAMES = {top10: "Top 10 hits", chart: "Other chart hits", other: "Album tracks & unknown"};
let mix = null, chosenGroups = new Set(), chosenGenres = new Set(), chosenStyles = new Set(), dirty = false;
let notGenres = new Set(), notStyles = new Set(), chosenDecades = new Set(), chosenTempos = new Set();
const tagNames = {};    // key -> how it's written, remembered so excluded ones can always be shown
async function loadMix() {
  try {
    mix = await (await fetch("/api/live", {cache: "no-store"})).json();
    chosenGroups = new Set(mix.chosen.groups); chosenGenres = new Set(mix.chosen.genres);
    chosenStyles = new Set(mix.chosen.styles || []); dirty = false;
    notGenres = new Set(mix.chosen.not_genres || []); notStyles = new Set(mix.chosen.not_styles || []);
    chosenDecades = new Set(mix.chosen.decades || []);
    chosenTempos = new Set(mix.chosen.tempos || []);
    drawMix();
    if (mix.styles_unread) setTimeout(() => { if (!dirty) loadMix(); }, 15000);   // styles still being read
  } catch (e) { $("mixMsg").textContent = "Couldn't load the mix settings."; }
}
function drawMix() {
  if (!mix) return;
  const r = mix.ratio, on = [...chosenGroups];
  const tot = on.reduce((n, k) => n + Math.max(0, r[k]), 0) || 1;
  $("groups").innerHTML = ["top10", "chart", "other"].map(k =>
    `<label class="tog ${chosenGroups.has(k) ? "on" : ""}"><input type="checkbox" data-g="${k}" ${chosenGroups.has(k) ? "checked" : ""}>` +
    `${GROUP_NAMES[k]} <span class="n">${(mix.groups[k] || 0).toLocaleString()}` +
    (chosenGroups.has(k) && on.length > 1 ? ` · ${Math.round(100 * Math.max(0, r[k]) / tot)}%` : "") + `</span></label>`).join("");
  $("decades").innerHTML = (mix.decades || []).map(d =>
    `<label class="tog ${chosenDecades.has(d.key) ? "on" : ""}"><input type="checkbox" data-d="${esc(d.key)}" ${chosenDecades.has(d.key) ? "checked" : ""}>` +
    `${esc(d.name)} <span class="n">${d.count.toLocaleString()}</span></label>`).join("") ||
    `<span class="muted">Years not known yet</span>`;
  $("decadeSummary").textContent = chosenDecades.size ? `(${chosenDecades.size} chosen)` : "(all)";
  const known = (mix.tempos || []).filter(t => t.key !== "unknown").reduce((n, t) => n + t.count, 0);
  $("tempos").innerHTML = known ? (mix.tempos || []).map(t =>
    `<label class="tog ${chosenTempos.has(t.key) ? "on" : ""}"><input type="checkbox" data-t="${esc(t.key)}" ${chosenTempos.has(t.key) ? "checked" : ""}>` +
    `${esc(t.name)}${t.range ? ` <span class="rng">(${esc(t.range)})</span>` : ""} <span class="n">${t.count.toLocaleString()}</span></label>`).join("") :
    `<span class="muted">Tempos not known yet - run Analyse new music on a Mac (see the README)</span>`;
  $("tempoSummary").textContent = chosenTempos.size ? `(${chosenTempos.size} chosen)` : "(all)";
  drawList("genres", mix.genres, chosenGenres, notGenres, $("genreFind").value, "genreSummary", "allGenres", "");
  $("styleFor").textContent = chosenGenres.size ? " in the chosen genres" : "";
  drawList("styles", mix.styles || [], chosenStyles, notStyles, $("styleFind").value, "styleSummary", "allStyles",
    mix.styles_unread ? `Still reading styles from ${mix.styles_unread.toLocaleString()} songs' tags…` : "");
  $("mixCount").textContent = dirty ? "Not applied yet" : (mix.matching != null ? `${mix.matching.toLocaleString()} songs in the mix` : "");
}
let stylesAsk = 0;
async function refreshStyles() {
  // only the styles found among the songs of the chosen genres (and Play choices)
  const ask = ++stylesAsk;
  const q = new URLSearchParams({for: "1"});
  chosenGenres.forEach(g => q.append("genre", g));
  chosenGroups.forEach(g => q.append("group", g));
  chosenDecades.forEach(d => q.append("decade", d));
  try {
    const d = await (await fetch("/api/live?" + q, {cache: "no-store"})).json();
    if (ask !== stylesAsk) return;                     // a newer change has been made since
    mix.styles = d.styles; mix.styles_unread = d.styles_unread;
    const have = new Set(d.styles.map(s => s.key));
    chosenStyles.forEach(s => { if (!have.has(s)) chosenStyles.delete(s); });   // (excluded ones are kept)
    drawMix();
  } catch (e) { /* keep the list as it was */ }
}
$("tempos").addEventListener("change", e => {
  const k = e.target.dataset.t; if (!k) return;
  e.target.checked ? chosenTempos.add(k) : chosenTempos.delete(k); dirty = true; drawMix();
});
$("decades").addEventListener("change", e => {
  const k = e.target.dataset.d; if (!k) return;
  e.target.checked ? chosenDecades.add(k) : chosenDecades.delete(k); dirty = true; drawMix(); refreshStyles();
});
$("groups").addEventListener("change", e => {
  const k = e.target.dataset.g; if (!k) return;
  e.target.checked ? chosenGroups.add(k) : chosenGroups.delete(k); dirty = true; drawMix(); refreshStyles();
});
function drawList(id, items, chosen, nots, findText, summaryId, allId, note) {
  items.forEach(g => tagNames[g.key] = g.name);
  // excluded ones always stay visible (so they can be un-excluded), even if this list doesn't have them
  const have = new Set(items.map(g => g.key));
  items = items.concat([...nots].filter(k => !have.has(k)).map(k => ({key: k, name: tagNames[k] || k, count: 0})));
  const find = findText.trim().toLowerCase();
  const keep = g => chosen.has(g.key) || nots.has(g.key);
  const list = items.filter(g => !find || g.name.toLowerCase().includes(find) || keep(g));
  const shown = find ? list : list.filter((g, i) => i < 60 || keep(g));
  $(id).innerHTML = (note ? `<span class="muted" style="padding:4px;width:100%">${esc(note)}</span>` : "") +
    (items.length ? "" : `<span class="muted" style="padding:4px">None found</span>`) +
    shown.map(g => {
      const st = chosen.has(g.key) ? "on" : nots.has(g.key) ? "no" : "";
      const tip = st === "on" ? "Playing - click to exclude" : st === "no" ? "Never played - click to clear" : "Click to play only these (twice to exclude)";
      return `<span class="tog ${st}" role="button" tabindex="0" title="${tip}" data-k="${esc(g.key)}">` +
        `${esc(g.name)} <span class="n">${g.count.toLocaleString()}</span></span>`;
    }).join("") +
    (!find && list.length > shown.length ? `<span class="muted" style="padding:4px">+ ${list.length - shown.length} more - type to find them</span>` : "");
  const bits = [];
  if (chosen.size) bits.push(`${chosen.size} chosen`);
  if (nots.size) bits.push(`${nots.size} excluded`);
  $(summaryId).textContent = bits.length ? `(${bits.join(", ")})` : "(all)";
  $(allId).disabled = !chosen.size && !nots.size;
}
for (const [id, set, nots, find, all] of [["genres", () => chosenGenres, () => notGenres, "genreFind", "allGenres"],
                                           ["styles", () => chosenStyles, () => notStyles, "styleFind", "allStyles"]]) {
  // each click moves a button on: off -> play only these -> never play -> off
  const cycle = e => {
    const el = e.target.closest(".tog[data-k]"); if (!el) return;
    const k = el.dataset.k;
    if (set().has(k)) { set().delete(k); nots().add(k); }
    else if (nots().has(k)) { nots().delete(k); }
    else { set().add(k); }
    dirty = true; drawMix();
    if (id === "genres") refreshStyles();
  };
  $(id).addEventListener("click", cycle);
  $(id).addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); cycle(e); } });
  $(find).addEventListener("input", drawMix);
  $(all).onclick = () => { set().clear(); nots().clear(); dirty = true; drawMix(); if (id === "genres") refreshStyles(); };
}
async function applyMix(groups, genres, styles, not_genres = [], not_styles = [], decades = [], tempos = []) {
  $("mixMsg").className = ""; $("mixMsg").textContent = "Applying…";
  $("applyMix").disabled = $("resetMix").disabled = true;
  try {
    const r = await fetch("/api/live", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({groups, genres, styles, not_genres, not_styles, decades, tempos})});
    const d = await r.json();
    $("mixMsg").textContent = d.message; $("mixMsg").className = d.ok ? "" : "bad";
    if (d.ok) { await loadMix(); refresh(); }
  } catch (e) { $("mixMsg").textContent = "Couldn't reach the radio."; $("mixMsg").className = "bad"; }
  $("applyMix").disabled = $("resetMix").disabled = false;
}
$("applyMix").onclick = () => applyMix([...chosenGroups], [...chosenGenres], [...chosenStyles], [...notGenres], [...notStyles], [...chosenDecades], [...chosenTempos]);
$("resetMix").onclick = () => {
  // show it straight away; the radio catches up a moment later
  $("genreFind").value = ""; $("styleFind").value = "";
  chosenGroups = new Set(["top10", "chart", "other"]); chosenGenres = new Set(); chosenStyles = new Set();
  notGenres = new Set(); notStyles = new Set(); chosenDecades = new Set(); chosenTempos = new Set();
  dirty = false; drawMix(); refreshStyles();
  applyMix(["top10", "chart", "other"], [], []);
};
loadMix();

// correcting the tempo of the song on air (read at double or half its real speed)
$("bpmFix").addEventListener("click", async e => {
  const b = e.target.closest("button[data-f]");
  if (!b) return;
  const r = await fetch("/api/bpm", {method: "POST", headers: {"Content-Type": "application/json"},
                                    body: JSON.stringify({factor: parseFloat(b.dataset.f)})});
  const d = await r.json();
  $("bpmMsg").textContent = d.ok === false ? d.message : `${d.was} \u2192 ${d.bpm} BPM (the Mac writes it into the tag next time)`;
  setTimeout(() => { $("bpmMsg").textContent = ""; }, 8000);
  refresh();
});

// a song's tempo, in brackets after its name
const bpm = b => b ? ` <span class="bpm">(${b} BPM)</span>` : "";

// the progress bar moves on between refreshes
let prog = null;
const mmss = t => { t = Math.max(0, Math.round(t)); return Math.floor(t / 60) + ":" + String(t % 60).padStart(2, "0"); };
function drawProgress() {
  $("prog").hidden = !prog;
  if (!prog) return;
  const el = Math.min(prog.len, prog.el + (Date.now() - prog.at) / 1000);
  $("progBar").style.width = (100 * el / prog.len) + "%";
  $("progEl").textContent = mmss(el);
  $("progLeft").textContent = "-" + mmss(prog.len - el);
}
setInterval(drawProgress, 1000);

// Listening keys (Station tab)
let keysSig = "";
async function keyCmd(cmd) {
  const r = await fetch("/api/keys", {method: "POST", headers: {"Content-Type": "application/json"},
                                     body: JSON.stringify({cmd})});
  const d = await r.json();
  $("keyMsg").textContent = d.ok === false ? d.message : "";
  keysSig = "";
  refresh();
  return d;
}
function drawKeys(k) {
  if (!k) return;
  const sig = JSON.stringify(k);
  if (sig === keysSig) return;
  keysSig = sig;
  if (document.activeElement !== $("keyAddr")) $("keyAddr").value = k.address || "";
  const base = k.address || "https://<your address>";
  $("keyList").innerHTML = k.keys.length ? k.keys.map(x => {
    const link = base + "/listen/" + x.key;
    const now = x.listening ? ` · <span style="color:var(--green)">${x.listening} listening</span>` : "";
    const last = x.last_used ? ` · last used ${esc(x.last_used)}${x.last_from ? ", " + esc(x.last_from) : ""}` : " · not used yet";
    return `<div class="keyrow"><div><span class="kn">${esc(x.name)}${x.on ? "" : '<span class="koff">switched off</span>'}</span>` +
      `<span class="muted small">${now}${last}</span></div>` +
      `<div class="kb"><button type="button" class="ghost" data-copy="${esc(link)}">Copy link</button>` +
      `<button type="button" class="ghost" data-k="${esc(x.name)}" data-v="${x.on ? "off" : "on"}">${x.on ? "Switch off" : "Switch on"}</button>` +
      `<button type="button" class="ghost" data-k="${esc(x.name)}" data-v="remove">Remove</button></div>` +
      `<div class="kl">${esc(link)}</div></div>`;
  }).join("") : '<div class="muted small" style="margin-top:6px">No keys yet - add one for each device or person.</div>';
}
$("keyList").addEventListener("click", async e => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.copy) {
    try { await navigator.clipboard.writeText(b.dataset.copy); $("keyMsg").textContent = "Link copied."; }
    catch (err) { $("keyMsg").textContent = "Select the link under the name and copy it."; }
    return;
  }
  if (b.dataset.v === "remove" && !confirm("Remove the key for " + b.dataset.k + "? Anyone using it is cut off.")) return;
  keyCmd(b.dataset.v + " " + b.dataset.k);
});
$("keyAdd").onclick = async () => {
  const n = $("keyName").value.trim();
  if (!n) return;
  const d = await keyCmd("add " + n);
  if (d.ok !== false) { $("keyName").value = ""; $("keyMsg").textContent = "Added - copy its link and put it in the player."; }
};
$("keyName").addEventListener("keydown", e => { if (e.key === "Enter") $("keyAdd").click(); });
$("keyAddrSave").onclick = () => keyCmd("address " + $("keyAddr").value.trim());

async function refresh() {
  try {
    const r = await fetch("/api/status", {cache: "no-store"});
    const s = await r.json();
    $("station").textContent = s.station;
    document.title = s.station;
    const st = $("state");
    st.textContent = s.state + (s.state === "STANDBY" && s.standby_minutes != null ? " · " + s.standby_minutes + " min" : "");
    st.className = "badge " + (s.state === "ON AIR" ? "onair" : s.state === "STANDBY" ? "standby" : "off");
    const now = s.now || {};
    $("nowTitle").innerHTML = esc(now.title || "—") + bpm(now.bpm) + chip(now.chart);
    $("bpmFix").hidden = !now.bpm;
    $("nowArtist").textContent = now.kind === "standby" ? "Standby track" : (now.artist || "");
    $("nowDj").hidden = !now.dj || now.dj === "(standby message)";
    $("nowDj").textContent = now.dj ? "“" + now.dj + "”" : "";
    prog = now.length ? {el: now.elapsed, len: now.length, at: Date.now()} : null;
    drawProgress();
    drawKeys(s.keys);
    const up = s.upcoming || [];
    $("upcoming").innerHTML = up.length ? up.map((c, n) => [c, n]).reverse().map(([c, n]) => {   // the next song sits just above Now playing

      const who = esc(c.presenter || "DJ");
      const dj = c.dj === "ready" || c.dj === "on" ? ` <span class="chip" title="${esc(c.script || "")}">${who}</span>` :
                 c.dj === "waiting" ? ` <span class="sb">${who} voicing</span>` : "";
      return `<li><span class="when">${esc(c.eta || "")}</span><span class="what">${esc(c.title)}${bpm(c.bpm)} <span class="a">· ` +
        (c.kind === "standby" ? "standby" : esc(c.artist)) + `</span>${chip(c.chart)}${dj}</span>` +
        `<span class="in">${c.in_min != null ? (n === 0 ? "next" : c.in_min < 1 ? "in under a min" : "in " + c.in_min + " min") : ""}</span></li>`;
    }).join("") : '<li class="muted">Nothing planned yet</li>';
    $("nas").innerHTML = s.nas === "Connected" ? esc(s.nas) : '<span class="err">' + esc(s.nas) + '</span>';
    $("library").textContent = s.library;
    const c = s.charts, l = s.levelling;
    $("charts").textContent = c.checked + " of " + c.songs + " songs · " + c.top10 + " top 10 · " + c.hits + " hits — " + c.message;
    $("chartsBar").style.width = (c.songs ? 100 * c.checked / c.songs : 0) + "%";
    $("levelling").textContent = l.levelled + " of " + l.total + " tracks" +
      (l.shaped != null && l.shaped < l.total ? " (endings: " + l.shaped + ")" : "") +
      ((l.tempo_tag || 0) + (l.tempo_mac || 0) ? " · tempo: " + ((l.tempo_tag || 0) + (l.tempo_mac || 0)) : "");
    $("levelBar").style.width = (l.total ? 100 * l.levelled / l.total : 0) + "%";
    $("dj").textContent = s.dj;
    $("presenter").textContent = s.presenter || "—";
    $("mixNow").textContent = s.mix || "—";
    const L = s.listeners || {};
    $("listeners").innerHTML = L.message ? esc(L.message) :
      `${L.count || 0} now · most today ${L.peak_today || 0}` +
      (L.list || []).map(l => `<div class="muted" style="font-size:13px">${esc(l.who)}${l.where ? ", " + esc(l.where) : ""} · ` +
        `${l.minutes < 120 ? l.minutes + " min" : (l.minutes / 60).toFixed(1) + " h"}</div>`).join("");
    $("ahead").textContent = s.voiced_ahead || "—";
    $("standby").textContent = s.standby_tracks + " tracks, " + s.standby_messages + " messages";
    $("backup").textContent = s.backup || "—";
    $("weather").textContent = s.weather || "—";
    $("uptime").textContent = fmtMinutes(s.uptime_minutes);
    streamUrl = location.protocol + "//" + location.hostname + ":" + s.stream_port + "/" + s.stream_mount;
    $("stream").innerHTML = '<a style="color:var(--blue)" href="' + esc(streamUrl) + '">' + esc(streamUrl) + '</a>';
    const pl = s.played || [];
    $("played").innerHTML = pl.length ? pl.map(h =>
      `<li><span class="when">${esc(h.at)}</span><span class="what">${esc(h.title)}${bpm(h.bpm)} <span class="a">· ${esc(h.artist)}</span>` +
      chip(h.chart) + (h.kind === "standby" ? ' <span class="sb">standby</span>' : '') + `</span></li>`).join("") :
      '<li class="muted">Nothing yet</li>';
    $("updated").textContent = "updated " + new Date().toLocaleTimeString();
  } catch (e) {
    $("state").textContent = "CAN'T REACH THE RADIO";
    $("state").className = "badge off";
  }
}

let lastLog = 0;
async function refreshLog() {
  try {
    const r = await fetch("/api/log?after=" + lastLog, {cache: "no-store"});
    const lines = await r.json();
    if (!lines.length) return;
    const box = $("log");
    const frag = document.createDocumentFragment();
    for (const l of lines) {
      lastLog = l.n;
      const div = document.createElement("div");
      div.className = "l " + l.level;
      div.innerHTML = '<span class="t">' + esc(l.t) + '</span> <span class="src">' + esc(l.src) + '</span> ' + esc(l.msg);
      frag.appendChild(div);
    }
    box.appendChild(frag);
    while (box.children.length > 600) box.removeChild(box.firstChild);
    if ($("follow").checked) box.scrollTop = box.scrollHeight;
  } catch (e) {}
}

$("play").onclick = () => {
  if (playing) {
    audio.pause(); audio.removeAttribute("src"); audio.load();
    playing = false; $("play").textContent = "▶ Listen"; $("pstate").textContent = "";
  } else if (streamUrl) {
    audio.src = streamUrl + "?t=" + Date.now();      // always the live point, not an old buffer
    audio.volume = $("vol").value;
    audio.play().then(() => { playing = true; $("play").textContent = "■ Stop"; })
      .catch(e => { $("pstate").textContent = "Couldn't play: " + e.message; });
  }
};
$("vol").oninput = () => { audio.volume = $("vol").value; };
audio.addEventListener("waiting", () => { if (playing) $("pstate").textContent = "Buffering…"; });
audio.addEventListener("playing", () => { $("pstate").textContent = "Live"; });
audio.addEventListener("error", () => {
  if (!playing) return;
  $("pstate").textContent = "Reconnecting…";
  setTimeout(() => { if (playing) { audio.src = streamUrl + "?t=" + Date.now(); audio.play().catch(() => {}); } }, 3000);
});

refresh(); refreshLog();
setInterval(refresh, 2000);
setInterval(refreshLog, 2000);
</script>
</body>
</html>
"""
