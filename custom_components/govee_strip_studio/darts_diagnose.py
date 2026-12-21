"""Darts system check: latency summary and plain-language findings.

Pure functions over the snapshot that ``studio_darts`` collects (no Home Assistant
import; tests load this file directly).  The snapshot follows the chain a throw takes:

    darts computer (agent) -> Autodarts board -> darts-caller -> Home Assistant
    -> Bluetooth -> LED strip

Findings are shown as-is in the Darts panel, so their texts are German.

Part of Light Studio, built on teh-hippo/ha-govee-led-ble (MIT).
"""

from __future__ import annotations

from typing import Any

SLOW_MS = 1000  # a reaction slower than this is noticeably late
WEAK_WIFI_DBM = -67
WEAK_BLE_DBM = -85
JITTER_MS = 50
SLOW_HTTP_MS = 300


def _de(value: float, digits: int = 1) -> str:
    """German decimal comma for the panel."""
    return f"{value:.{digits}f}".replace(".", ",")


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))]


def summarize(traces: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Time from event to strip, per playback ("ha" / "native"), of finished reactions."""
    out: dict[str, dict[str, Any]] = {}
    for playback in ("ha", "native"):
        times = [t["strip_ms"] for t in traces if t.get("playback") == playback and t.get("outcome") == "ok"]
        if times:
            out[playback] = {
                "count": len(times),
                "median_ms": round(_percentile(times, 0.5)),
                "p90_ms": round(_percentile(times, 0.9)),
                "max_ms": round(max(times)),
                "slow": sum(ms >= SLOW_MS for ms in times),
            }
    return out


def _finding(level: str, area: str, text: str) -> dict[str, str]:
    return {"level": level, "area": area, "text": text}


def _agent_findings(agent: dict[str, Any] | None) -> list[dict[str, str]]:
    if not agent or not agent.get("configured"):
        return [_finding("info", "agent", "Status-Agent auf dem Darts-Rechner nicht eingerichtet – Dienste, WLAN und Logs dort sind nicht sichtbar.")]
    if not agent.get("reachable"):
        return [_finding("bad", "agent", f"Status-Agent nicht erreichbar: {agent.get('error') or 'keine Antwort'}")]
    data = agent.get("data") or {}
    out: list[dict[str, str]] = []
    for name, service in (data.get("services") or {}).items():
        if service.get("active") != "active":
            out.append(_finding("bad", name, f"Dienst {name} läuft nicht ({service.get('active')})."))
        elif service.get("restarts"):
            out.append(_finding("warn", name, f"Dienst {name} ist {service['restarts']}× abgestürzt und neu gestartet worden."))
    net = data.get("network") or {}
    interfaces = (net.get("interfaces") or {}).values()
    wifi = [i for i in interfaces if i.get("kind") == "wifi" and i.get("state") == "up"]
    wired = [i for i in interfaces if i.get("kind") == "ethernet" and i.get("state") == "up"]
    if wifi and not wired:
        out.append(_finding("warn", "network", "Darts-Rechner hängt im WLAN, das LAN-Kabel ist nicht verbunden. Ein Kabel ist der zuverlässigste Weg."))
    for w in wifi:
        signal = w.get("signal_dbm")
        if signal is not None and signal <= WEAK_WIFI_DBM:
            freq = w.get("freq_mhz")
            band = "" if not freq else ", 2,4 GHz" if freq < 3000 else ", 5 GHz" if freq < 5925 else ", 6 GHz"
            out.append(_finding("warn", "network", f"WLAN-Signal schwach ({signal:.0f} dBm{band}). Ab etwa −65 dBm wird es stabil."))
    ping = net.get("ping_ms") or {}
    if net.get("ping_loss_pct"):
        out.append(_finding("bad", "network", f"{net['ping_loss_pct']:.0f} % Paketverlust zum Router."))
    elif ping.get("max", 0) >= JITTER_MS:
        out.append(_finding("warn", "network", f"Schwankende Antwortzeit zum Router ({ping['min']:.0f}–{ping['max']:.0f} ms)."))
    system = data.get("system") or {}
    cpus = system.get("cpus") or 1
    if system.get("load") and system["load"][0] > cpus:
        out.append(_finding("warn", "system", f"Darts-Rechner ist ausgelastet (Last {_de(system['load'][0])} bei {cpus} Kernen)."))
    return out


def _chain_findings(s: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    feed = s.get("feed") or {}
    if not s.get("host"):
        return [_finding("bad", "darts-caller", "Keine darts-caller-Adresse eingerichtet.")]
    if not feed.get("connected"):
        out.append(_finding("bad", "darts-caller", f"Home Assistant ist nicht mit darts-caller verbunden: {feed.get('error') or 'Verbindungsaufbau läuft'}"))
    auth = (s.get("autodarts") or {}).get("state")
    if feed.get("connected") and auth not in ("authenticated", "unknown", None):
        out.append(_finding("bad", "darts-caller", "darts-caller ist nicht bei Autodarts angemeldet – es kommen keine Würfe an."))
    rtt = s.get("rtt") or {}
    if (ms := rtt.get("caller_ms")) is not None and ms >= SLOW_HTTP_MS:
        out.append(_finding("warn", "darts-caller", f"darts-caller antwortet langsam ({ms:.0f} ms)."))
    board = s.get("board") or {}
    if board and not board.get("reachable"):
        out.append(_finding("warn", "autodarts", "Autodarts Board Manager nicht erreichbar (Dartpositionen fehlen)."))
    elif board.get("status") and not board.get("running"):
        out.append(_finding("info", "autodarts", f"Board-Erkennung läuft nicht ({board['status']})."))
    if not s.get("enabled"):
        out.append(_finding("info", "led", "LED-Reaktionen sind ausgeschaltet."))
    return out


def _strip_findings(strip: dict[str, Any] | None) -> list[dict[str, str]]:
    if not strip:
        return [_finding("info", "strip", "Kein LED-Streifen für Darts gewählt.")]
    if strip.get("error"):
        return [_finding("bad", "strip", f"LED-Streifen: {strip['error']}")]
    out: list[dict[str, str]] = []
    if not strip.get("connected"):
        out.append(_finding("warn", "strip", "Bluetooth zum Streifen ist getrennt – die nächste Reaktion braucht einige Sekunden für den Verbindungsaufbau."))
    rssi = strip.get("rssi")
    if rssi is not None and rssi <= WEAK_BLE_DBM:
        out.append(_finding("warn", "strip", f"Bluetooth-Signal zum Streifen schwach ({rssi} dBm)."))
    polls = strip.get("polls") or {}
    if polls.get("slow"):
        out.append(
            _finding(
                "warn",
                "strip",
                f"Die Zustandsabfrage von Home Assistant hat das Bluetooth {polls['slow']}× für ≥ 1 s belegt "
                f"(zuletzt {_de(polls.get('last_s') or 0)} s, max. {_de(polls.get('max_s') or 0)} s). Würfe in dieser Zeit warten.",
            )
        )
    player = strip.get("player") or {}
    if player.get("errors"):
        out.append(_finding("warn", "strip", f"{player['errors']} Bluetooth-Schreibfehler im laufenden Effekt ({player.get('last_error')})."))
    return out


def _trace_findings(traces: list[dict[str, Any]], summary: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    done = [t for t in traces if t.get("outcome") == "ok" and t.get("strip_ms") is not None]
    slow = [t for t in done if t["strip_ms"] >= SLOW_MS]
    if slow:
        causes = []
        if n := sum(bool(t.get("poll_overlap")) for t in slow):
            causes.append(f"{n}× während einer Zustandsabfrage")
        if n := sum(not t.get("ble_connected", True) for t in slow):
            causes.append(f"{n}× mit Verbindungsaufbau")
        if n := sum(t.get("playback") == "native" for t in slow):
            causes.append(f"{n}× nativer Upload")
        tail = f" – davon {', '.join(causes)}" if causes else ""
        out.append(_finding("warn", "latency", f"{len(slow)} von {len(done)} Reaktionen kamen ≥ 1 s zu spät{tail}."))
    if (native := summary.get("native")) and native["median_ms"] >= 1500:
        out.append(
            _finding(
                "info",
                "latency",
                f"Native Effekte brauchen im Mittel {_de(native['median_ms'] / 1000)} s zum Hochladen. "
                "Für sofortige Reaktionen „Home Assistant“ als Wiedergabe wählen.",
            )
        )
    if n := sum(t.get("outcome") == "error" for t in traces):
        out.append(_finding("bad", "latency", f"{n} Reaktionen sind mit Fehler abgebrochen."))
    return out


def findings(snapshot: dict[str, Any]) -> list[dict[str, str]]:
    """Everything worth a look, worst first."""
    traces = snapshot.get("traces") or []
    out = (
        _agent_findings(snapshot.get("agent"))
        + _chain_findings(snapshot)
        + _strip_findings(snapshot.get("strip"))
        + _trace_findings(traces, snapshot.get("summary") or summarize(traces))
    )
    rank = {"bad": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda f: rank.get(f["level"], 3))
