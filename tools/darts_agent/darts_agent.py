#!/usr/bin/env python3
"""Status and restart agent for the darts computer (Autodarts + darts-caller).

Runs as a systemd user service on the computer that runs Autodarts and darts-caller.
Light Studio's darts system view (Home Assistant) asks it for what Home Assistant cannot
see from outside: service states, network quality, recent errors.  It can restart the
two darts services and nothing else.

    GET  /status             services, network, system, recent log errors
    POST /restart/<service>  autodarts | darts-caller

Every request needs ``Authorization: Bearer <token>``; the token is read from
``~/.config/darts-agent/token`` (created by install.sh).  Standard library only.
"""

from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

PORT = int(os.environ.get("DARTS_AGENT_PORT", "8091"))
TOKEN_FILE = Path(os.environ.get("DARTS_AGENT_TOKEN_FILE", Path.home() / ".config/darts-agent/token"))
# service -> runs as a systemd user service (True) or a system service (False)
SERVICES = {
    "autodarts": True,
    "darts-caller": False,
}
LOG_PATTERN = r"(?i)\b(error|exception|traceback|warning|disconnected|failed|timed out)\b"
LOG_MINUTES = 60
LOG_LINES = 12


def run(*cmd: str, timeout: float = 10) -> tuple[int, str]:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as err:
        return 1, str(err)
    return done.returncode, (done.stdout or done.stderr).strip()


def systemctl(user: bool, *args: str) -> list[str]:
    return ["systemctl", *(["--user"] if user else []), *args]


def service_status(name: str, user: bool) -> dict:
    _, out = run(*systemctl(user, "show", name, "-p", "ActiveState,SubState,ActiveEnterTimestampMonotonic,NRestarts,MainPID"))
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    since = int(props.get("ActiveEnterTimestampMonotonic") or 0) / 1e6
    _, logs = run(
        "journalctl", *(["--user"] if user else []), "-u", name, "--since", f"-{LOG_MINUTES}min",
        "-g", LOG_PATTERN, "-o", "short-iso", "-n", str(LOG_LINES), "--no-pager", "-q",
    )
    return {
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState"),
        "uptime_s": round(time.monotonic() - since) if since else None,
        "restarts": int(props.get("NRestarts") or 0),
        "pid": int(props.get("MainPID") or 0) or None,
        "log": [line[:300] for line in logs.splitlines() if line and not line.startswith("-- ")],
    }


def network() -> dict:
    out: dict = {"interfaces": {}}
    for iface in sorted(Path("/sys/class/net").iterdir()):
        if iface.name == "lo" or iface.name.startswith(("tailscale", "docker", "veth", "virbr", "br-")):
            continue
        kind = "wifi" if (iface / "wireless").exists() else "ethernet"
        state = (iface / "operstate").read_text().strip() if (iface / "operstate").exists() else "unknown"
        out["interfaces"][iface.name] = {"kind": kind, "state": state}
        if kind == "wifi" and state == "up":
            _, link = run("iw", "dev", iface.name, "link")
            wifi = {}
            for key, pattern in (
                ("ssid", r"SSID: (.+)"),
                ("freq_mhz", r"freq: ([\d.]+)"),
                ("signal_dbm", r"signal: (-?\d+)"),
                ("rx_mbit", r"rx bitrate: ([\d.]+)"),
                ("tx_mbit", r"tx bitrate: ([\d.]+)"),
            ):
                if m := re.search(pattern, link):
                    wifi[key] = m.group(1) if key == "ssid" else float(m.group(1))
            out["interfaces"][iface.name].update(wifi)
    _, route = run("ip", "route", "show", "default")
    gateway = m.group(1) if (m := re.search(r"default via (\S+)", route)) else None
    out["gateway"] = gateway
    if gateway:
        _, ping = run("ping", "-c", "5", "-i", "0.2", "-W", "1", "-q", gateway, timeout=8)
        if m := re.search(r"(\d+(?:\.\d+)?)% packet loss", ping):
            out["ping_loss_pct"] = float(m.group(1))
        if m := re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms", ping):
            out["ping_ms"] = {"min": float(m.group(1)), "avg": float(m.group(2)), "max": float(m.group(3))}
    return out


def system() -> dict:
    load = Path("/proc/loadavg").read_text().split()[:3]
    mem = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    temps = []
    for zone in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        try:
            temps.append(int(zone.read_text()) / 1000)
        except (OSError, ValueError):
            pass
    return {
        "hostname": os.uname().nodename,
        "uptime_s": round(float(Path("/proc/uptime").read_text().split()[0])),
        "load": [float(x) for x in load],
        "cpus": os.cpu_count(),
        "mem_used_pct": round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]), 1),
        "temp_c": max(temps) if temps else None,
    }


def status() -> dict:
    return {
        "agent": 1,
        "system": system(),
        "network": network(),
        "services": {name: service_status(name, user) for name, user in SERVICES.items()},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "darts-agent/1"

    def _authorized(self) -> bool:
        expected = TOKEN_FILE.read_text().strip() if TOKEN_FILE.exists() else ""
        given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
        elif self.path == "/status":
            self._send(200, status())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        m = re.fullmatch(r"/restart/([a-z-]+)", self.path)
        if not m or m.group(1) not in SERVICES:
            self._send(404, {"error": "unknown service"})
            return
        name = m.group(1)
        code, out = run(*systemctl(SERVICES[name], "restart", name), timeout=60)
        self.log_message("restart %s -> %s %s", name, code, out)
        self._send(200 if code == 0 else 500, {"service": name, "ok": code == 0, "output": out[:500]})

    def log_message(self, fmt: str, *args) -> None:  # journald adds the timestamp
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")


def main() -> None:
    if not TOKEN_FILE.exists():
        sys.exit(f"token file missing: {TOKEN_FILE} (run install.sh)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
