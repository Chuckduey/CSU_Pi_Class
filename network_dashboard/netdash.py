#!/usr/bin/env python3
"""Network dashboard: live ping + traceroute to a few services.

Run:  python netdash.py        then open http://localhost:8050
Works on Windows (ping/tracert) and Linux / Raspberry Pi (ping/traceroute).
Standard library only - no pip installs needed.
"""

import json
import os
import platform
import re
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = 8050
PING_INTERVAL = 1.0        # seconds between pings to each target
PING_TIMEOUT_MS = 1000
TRACE_INTERVAL = 60        # seconds between traceroutes to each target
TRACE_MAX_HOPS = 20
TRACE_HISTORY = 10         # completed traces kept for per-hop loss stats
HISTORY_SECONDS = 3600     # ping history kept in memory

TARGETS = [
    {"name": "Google DNS", "host": "8.8.8.8"},
    {"name": "Google", "host": "google.com"},
    {"name": "Outlook", "host": "outlook.microsoft.com"},
    {"name": "YouTube", "host": "youtube.com"},
]

WINDOWS = platform.system() == "Windows"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
HERE = os.path.dirname(os.path.abspath(__file__))

TIME_RE = re.compile(r"(?:time|zeit|temps|tiempo)\s*[=<]\s*([\d.,]+)\s*ms", re.I)
IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
RTT_RE = re.compile(r"(<1|\d+(?:\.\d+)?)\s*ms|(\*)")

lock = threading.Lock()
pings = [deque(maxlen=int(HISTORY_SECONDS / PING_INTERVAL)) for _ in TARGETS]
traces = [{"running": False, "started": None, "finished": None, "hops": [], "live_hops": [],
           "path_changed": False, "error": None} for _ in TARGETS]
trace_history = [deque(maxlen=TRACE_HISTORY) for _ in TARGETS]
trace_now = [threading.Event() for _ in TARGETS]


def ping_once(host):
    """Return round-trip time in ms, or None if the host didn't answer."""
    if WINDOWS:
        cmd = ["ping", "-4", "-n", "1", "-w", str(PING_TIMEOUT_MS), host]
    else:
        cmd = ["ping", "-4", "-c", "1", "-W", str(max(1, PING_TIMEOUT_MS // 1000)), host]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=PING_TIMEOUT_MS / 1000 + 3,
                             creationflags=NO_WINDOW).stdout
    except (subprocess.TimeoutExpired, OSError):
        return None
    m = TIME_RE.search(out)
    if not m:
        return None   # timeout, unreachable, or DNS failure
    return float(m.group(1).replace(",", "."))


def ping_loop(i):
    host = TARGETS[i]["host"]
    while True:
        start = time.time()
        ms = ping_once(host)
        with lock:
            pings[i].append((round(start, 3), ms))
        time.sleep(max(0.0, PING_INTERVAL - (time.time() - start)))


def parse_hop(line):
    """Parse one tracert/traceroute line into a hop dict, or None."""
    m = re.match(r"^\s*(\d+)\s+(.*)$", line)
    if not m:
        return None
    rest = m.group(2)
    ip_m = IP_RE.search(rest)
    ip = ip_m.group(1) if ip_m else None
    if ip:
        rest = rest.replace(ip, " ")
    rtts = []
    for val, star in RTT_RE.findall(rest):
        if star:
            rtts.append(None)
        else:
            rtts.append(0.5 if val == "<1" else float(val))
    if not rtts:
        return None
    return {"hop": int(m.group(1)), "ip": ip, "rtts": rtts}


def run_trace(i):
    host = TARGETS[i]["host"]
    if WINDOWS:
        cmd = ["tracert", "-4", "-d", "-h", str(TRACE_MAX_HOPS), "-w", "800", host]
    else:
        cmd = ["traceroute", "-4", "-n", "-q", "3", "-w", "1", "-m", str(TRACE_MAX_HOPS), host]
    with lock:
        traces[i].update(running=True, started=time.time(), live_hops=[], error=None)
    hops = []
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, creationflags=NO_WINDOW)
        for line in proc.stdout:
            hop = parse_hop(line)
            if hop:
                hops.append(hop)
                with lock:
                    traces[i]["live_hops"] = list(hops)
        proc.wait()
        if not hops:
            err = "no hops parsed (host unresolvable?)"
            with lock:
                traces[i]["error"] = err
    except OSError as e:
        with lock:
            traces[i]["error"] = "traceroute not available: %s" % e
    with lock:
        prev = trace_history[i][-1] if trace_history[i] else None
        path = [h["ip"] for h in hops if h["ip"]]
        changed = prev is not None and path != [h["ip"] for h in prev if h["ip"]]
        if hops:
            trace_history[i].append(hops)
        traces[i].update(running=False, finished=time.time(), path_changed=changed,
                         hops=hops, live_hops=[])


def trace_loop(i):
    while True:
        run_trace(i)
        trace_now[i].wait(TRACE_INTERVAL)
        trace_now[i].clear()


def hop_stats(i):
    """mtr-style loss / average per hop number across recent traces."""
    stats = {}
    for hops in trace_history[i]:
        for h in hops:
            s = stats.setdefault(h["hop"], {"sent": 0, "lost": 0, "sum": 0.0, "ips": set()})
            for r in h["rtts"]:
                s["sent"] += 1
                if r is None:
                    s["lost"] += 1
                else:
                    s["sum"] += r
            if h["ip"]:
                s["ips"].add(h["ip"])
    out = {}
    for n, s in stats.items():
        got = s["sent"] - s["lost"]
        out[n] = {"loss": round(100 * s["lost"] / s["sent"]) if s["sent"] else 0,
                  "avg": round(s["sum"] / got, 1) if got else None,
                  "ips": len(s["ips"])}
    return out


def snapshot(since):
    with lock:
        return {
            "now": time.time(),
            "trace_interval": TRACE_INTERVAL,
            "targets": [
                {
                    "name": t["name"],
                    "host": t["host"],
                    "pings": [p for p in pings[i] if p[0] > since],
                    "trace": traces[i],
                    "hop_stats": hop_stats(i),
                    "traces_kept": len(trace_history[i]),
                }
                for i, t in enumerate(TARGETS)
            ],
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self.send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/state":
            since = float(q.get("since", ["0"])[0])
            self.send(200, json.dumps(snapshot(since)).encode(), "application/json")
        elif url.path == "/api/trace":
            i = int(q.get("target", ["-1"])[0])
            for j in (range(len(TARGETS)) if i < 0 else [i]):
                trace_now[j].set()
            self.send(200, b'{"ok":true}', "application/json")
        else:
            self.send(404, b"not found", "text/plain")


def main():
    for i in range(len(TARGETS)):
        threading.Thread(target=ping_loop, args=(i,), daemon=True).start()
        threading.Thread(target=trace_loop, args=(i,), daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("Network dashboard running at http://localhost:%d  (Ctrl+C to stop)" % PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
