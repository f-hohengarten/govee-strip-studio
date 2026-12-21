"""Darts in Home Assistant: Autodarts games via darts-caller.

One connection to darts-caller (``darts_feed.DartsFeed``) serves three things:

* LED reactions: events are classified by ``darts_rules`` and played as saved Strip
  Studio effects on one strip; short effects return to the idle look of the player
  whose turn it is.  Every game event is also fired on the bus as
  ``govee_strip_studio_darts`` for custom automations.
* The caller in the browser: darts-caller's ``mirror`` events (which sound files to
  play) are forwarded to the "Darts" panel, which plays them on an output device of
  the viewer's choice; the files themselves are proxied by ``DartsSoundView``.
* Remote control of darts-caller: voice, announcements and board (``darts_caller``).
* System check: every LED reaction is timed from event to strip, and the whole chain
  (darts computer via its agent, Autodarts, darts-caller, Bluetooth) can be checked and
  restarted from the panel (``darts_diagnose``, ``tools/darts_agent``).

The connection runs whenever a darts-caller address is set; ``enabled`` only switches
the LED reactions.

Part of Light Studio, built on teh-hippo/ha-govee-led-ble (MIT).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

import aiohttp
from aiohttp import web
import voluptuous as vol

from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .darts_diagnose import findings, summarize
from .darts_caller import COMMANDS, mirror_files, option_commands, sound_path_ok, validate_options
from .darts_feed import DartsFeed
from .darts_presets import DARTS_GROUP, apply_presets
from .darts_rules import (
    DEFAULT_DURATION,
    STATE_TRIGGERS,
    TRIGGER_GROUPS,
    TRIGGERS,
    Reaction,
    board_throws,
    duration_of,
    game_update,
    idle_candidates,
    pick,
    react,
)
from .studio_render import Effect, StudioValidationError

if TYPE_CHECKING:
    from .strip_studio import StripStudio

_LOGGER = logging.getLogger(__name__)

EVENT_TYPE = f"{DOMAIN}_darts"
DEFAULT_PORT = 8079
DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": DEFAULT_PORT,
    "entry_id": None,
    "rules": {},
    "caller": {},
    "agent": {},
}
WS = f"{DOMAIN}/darts"
PANEL_PATH = "darts"
PANEL_ELEMENT = "govee-darts-panel"
SOUND_URL = f"/api/{DOMAIN}/darts/sound"
AUTH_POLL_SECONDS = 60
BOARD_MANAGER_PORT = 3180  # Autodarts Board Manager on the darts-caller computer: dart coordinates
MAX_SOUND_BYTES = 8 * 1024 * 1024
AGENT_PORT = 8091  # tools/darts_agent on the darts-caller computer: services, network, restarts
AGENT_SERVICES = ("autodarts", "darts-caller")
TRACE_LENGTH = 50
_AGENT_TOKEN = re.compile(r"[A-Za-z0-9_\-.~]{8,200}")
_DATA = f"{DOMAIN}_darts"
# Caller-internal messages that are not game events (no bus event, no LED reaction).
_CALLER_EVENTS = {"mirror", "welcome", "sync"}


def validate_agent(raw: Any) -> dict[str, Any]:
    """Address and token of the status agent; an empty token means "not set up"."""
    if not isinstance(raw, dict) or not str(raw.get("token") or "").strip():
        return {}
    token = str(raw["token"]).strip()
    if not _AGENT_TOKEN.fullmatch(token):
        raise StudioValidationError("the agent token looks wrong: copy it exactly as install.sh printed it")
    try:
        port = AGENT_PORT if raw.get("port") in (None, "") else int(raw["port"])
    except (TypeError, ValueError) as err:
        raise StudioValidationError("agent port must be a number") from err
    if not 1 <= port <= 65535:
        raise StudioValidationError("agent port must be between 1 and 65535")
    return {"port": port, "token": token}


def validate_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalise a darts configuration coming from the panel."""
    host = str(raw.get("host") or "").strip()
    if len(host) > 253 or any(c in host for c in "/ :?#@"):
        raise StudioValidationError("enter only the IP address or host name of the darts-caller computer")
    try:
        port = DEFAULT_PORT if raw.get("port") in (None, "") else int(raw["port"])
    except (TypeError, ValueError) as err:
        raise StudioValidationError("port must be a number") from err
    if not 1 <= port <= 65535:
        raise StudioValidationError("port must be between 1 and 65535")
    rules: dict[str, dict[str, Any]] = {}
    for trigger, rule in (raw.get("rules") or {}).items():
        if trigger not in TRIGGERS or not isinstance(rule, dict) or not rule.get("effect_id"):
            continue
        entry: dict[str, Any] = {"effect_id": str(rule["effect_id"])}
        if rule.get("duration") is not None:
            try:
                entry["duration"] = max(0.5, min(60.0, float(rule["duration"])))
            except (TypeError, ValueError) as err:
                raise StudioValidationError("duration must be a number of seconds") from err
        rules[trigger] = entry
    entry_id = raw.get("entry_id") or None
    return {
        "enabled": bool(raw.get("enabled")) and bool(host),
        "host": host,
        "port": port,
        "entry_id": None if entry_id is None else str(entry_id),
        "rules": rules,
        "caller": validate_options(raw.get("caller")),
        "agent": validate_agent(raw.get("agent")),
    }


class DartsController:
    """One darts-caller connection: LED reactions, caller audio and remote control."""

    def __init__(self, studio: StripStudio) -> None:
        self.studio = studio
        self.hass: HomeAssistant = studio.hass
        self.feed: DartsFeed | None = None
        self.player: str | None = None  # playerIndex whose turn it is
        self.active: str | None = None  # trigger currently shown
        self.callers: dict[str, Any] = {}  # from darts-caller's "welcome"
        self.autodarts: dict[str, Any] | None = None  # darts-caller's own Autodarts login
        self.game: dict[str, Any] = {}
        self.throws: list[dict[str, Any]] = []  # current visit with board coordinates
        self._board_task: asyncio.Task | None = None
        self.listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._revert: asyncio.TimerHandle | None = None
        self._generation = 0  # bumped by every event; a stale revert must not undo a newer effect
        self._lock = asyncio.Lock()
        self._applied_session = 0
        self._auth_task: asyncio.Task | None = None
        # System check: one entry per LED reaction, newest last; latest round trips.
        self.traces: deque[dict[str, Any]] = deque(maxlen=TRACE_LENGTH)
        self._trace_seq = 0
        self.rtt: dict[str, float | None] = {}
        self.board: dict[str, Any] = {}
        self.agent_state: dict[str, Any] = {}

    @property
    def config(self) -> dict[str, Any]:
        return self.studio.data.setdefault("darts", dict(DEFAULT_CONFIG))

    def status(self) -> dict[str, Any]:
        feed = self.feed.status() if self.feed is not None else None
        agent = self.config.get("agent") or {}
        return {
            **self.config,
            "agent": {"port": agent.get("port", AGENT_PORT), "configured": bool(agent.get("token"))},
            "feed": feed,
            "player": self.player,
            "active": self.active,
            "callers": self.callers,
            "autodarts": self.autodarts,
            "game": self.game,
            "throws": self.throws,
        }

    def _broadcast(self, payload: dict[str, Any]) -> None:
        for listener in list(self.listeners):
            listener(payload)

    def _notify(self) -> None:
        self._broadcast({"type": "status", "status": self.status()})

    # -- connection ----------------------------------------------------------------
    async def async_restart(self, *, force: bool = True) -> None:
        """(Re)connect after a configuration change; ``force=False`` keeps a matching link."""
        cfg = self.config
        if not cfg.get("enabled"):
            self._cancel_revert()
            self.active = None
        target = (cfg.get("host"), cfg.get("port"))
        if not force and self.feed is not None and (self.feed.host, self.feed.port) == target:
            self._notify()
            return
        await self.async_stop()
        self.callers, self.autodarts, self.game, self.throws = {}, None, {}, []
        if not cfg.get("host"):
            self._notify()
            return
        self.feed = DartsFeed(
            async_get_clientsession(self.hass, verify_ssl=False),
            cfg["host"],
            cfg["port"],
            self._on_event,
            self._on_feed_status,
        )
        self.feed.start(lambda coro: self.hass.async_create_background_task(coro, f"{DOMAIN} darts-caller feed"))
        self._auth_task = self.hass.async_create_background_task(self._auth_loop(), f"{DOMAIN} darts-caller login")
        self._notify()

    async def async_stop(self) -> None:
        self._cancel_revert()
        if self._auth_task is not None:
            self._auth_task.cancel()
            self._auth_task = None
        if self.feed is not None:
            await self.feed.stop()
            self.feed = None

    @callback
    def _on_feed_status(self) -> None:
        if self.feed is not None and self.feed.connected and self._auth_task is not None:
            # Refresh the login state right away instead of waiting for the next poll.
            self.hass.async_create_task(self._refresh_auth())
        self._notify()

    async def _auth_loop(self) -> None:
        while True:
            await self._refresh_auth()
            await asyncio.sleep(AUTH_POLL_SECONDS)

    async def _refresh_auth(self) -> None:
        """darts-caller's own Autodarts login: without it, it never sees a game."""
        feed = self.feed
        if feed is None:
            return
        http = "http" if feed.scheme == "ws" else "https"
        state: dict[str, Any]
        started = time.monotonic()
        try:
            async with async_get_clientsession(self.hass, verify_ssl=False).get(
                f"{http}://{feed.host}:{feed.port}/api/auth/status", ssl=False, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                data = await resp.json(content_type=None) if resp.status == 200 else None
            if isinstance(data, dict):
                state = {"state": str(data.get("state") or "unknown"), "error": data.get("error")}
            else:
                state = {"state": "unknown", "error": None}  # older callers have no login API
            self.rtt["caller_ms"] = round(1000 * (time.monotonic() - started))
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            state = {"state": "unreachable", "error": str(err) or type(err).__name__}
            self.rtt["caller_ms"] = None
        if state != self.autodarts:
            self.autodarts = state
            self._notify()

    # -- caller control ------------------------------------------------------------
    async def async_send(self, command: str) -> None:
        if command not in COMMANDS:
            raise StudioValidationError("unknown darts-caller command")
        # Favourites change the voice list: ask for a fresh "welcome".
        await self._send([command, "hello"] if command.startswith("fav:") else [command])

    async def _send(self, commands: list[str]) -> None:
        if self.feed is None or not self.feed.connected:
            raise StudioValidationError("darts-caller is not connected")
        for command in commands:
            await self.feed.send(command)

    async def async_set_options(self, changes: dict[str, Any]) -> None:
        """Store caller options (``None`` forgets one) and send the changed ones."""
        merged = {**self.config.get("caller", {}), **changes}
        options = validate_options({k: v for k, v in merged.items() if v is not None})
        self.config["caller"] = options
        await self.studio.async_save()
        changed = {k for k in changes if k in options}
        if changed and self.feed is not None and self.feed.connected:
            commands = option_commands(options, changed)
            if changed & {"voice", "language", "gender"}:
                commands.append("hello")  # refresh the voice list shown in the panel
            await self._send(commands)
        self._notify()

    def _apply_stored_options(self) -> None:
        """Once per connection: a restarted darts-caller forgot what was set here."""
        feed = self.feed
        if feed is None or self._applied_session == feed.sessions:
            return
        self._applied_session = feed.sessions
        commands = option_commands(self.config.get("caller", {}))
        if commands:
            self.hass.async_create_task(self._send_quietly(commands))

    async def _send_quietly(self, commands: list[str]) -> None:
        try:
            await self._send(commands)
        except Exception as err:  # noqa: BLE001 - retried on the next connection
            _LOGGER.debug("Could not apply darts-caller options: %s", err)

    # -- events --------------------------------------------------------------------
    @callback
    def _on_event(self, msg: dict[str, Any]) -> None:
        event = msg.get("event")
        if event == "mirror":
            files = mirror_files(msg)
            if files:
                self._broadcast({"type": "play", "files": files})
            return
        if event == "welcome":
            self.callers = {
                "current": str(msg.get("caller") or ""),
                "available": [str(c) for c in msg.get("callersAvailable") or []],
                "favoured": [str(c) for c in msg.get("callersFavoured") or []],
            }
            self._notify()
            self._apply_stored_options()
            return
        if event in _CALLER_EVENTS:
            return
        self.hass.bus.async_fire(
            EVENT_TYPE,
            {
                "event": event,
                "player": msg.get("player"),
                "player_index": msg.get("playerIndex"),
                "game": msg.get("game") if isinstance(msg.get("game"), dict) else {},
                "data": msg.get("data") if isinstance(msg.get("data"), dict) else {},
            },
        )
        if game_update(self.game, msg):
            self._broadcast({"type": "game", "game": self.game})
        if str(event).startswith("dart") or event in ("Board Status", "match-started", "match-ended"):
            self._schedule_board()
        reaction = react(msg)
        if reaction.player is not None:
            self.player = reaction.player
        if event in ("match-ended", "lobby"):
            self.player = None
        if reaction.kind != "none" and self.config.get("enabled") and self.config.get("entry_id"):
            self._generation += 1
            self.hass.async_create_task(
                self._handle(reaction, self._generation, event=str(event), received=time.monotonic())
            )

    def _schedule_board(self) -> None:
        """Fetch the dart positions; a fetch already running picks up the newest state."""
        if self._board_task is None or self._board_task.done():
            self._board_task = self.hass.async_create_task(self._refresh_board())

    async def _refresh_board(self) -> None:
        feed = self.feed
        if feed is None:
            return
        started = time.monotonic()
        try:
            async with async_get_clientsession(self.hass).get(
                f"http://{feed.host}:{BOARD_MANAGER_PORT}/api/state", timeout=aiohttp.ClientTimeout(total=3)
            ) as resp:
                state = await resp.json(content_type=None) if resp.status == 200 else None
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Autodarts Board Manager not reachable: %s", err)
            self.board = {"reachable": False, "error": str(err) or type(err).__name__}
            self.rtt["board_ms"] = None
            return  # the board view falls back to the field names from darts-caller
        self.rtt["board_ms"] = round(1000 * (time.monotonic() - started))
        if isinstance(state, dict):
            self.board = {
                "reachable": True,
                "status": state.get("status"),
                "running": bool(state.get("running")),
                "connected": state.get("connected"),
            }
        throws = board_throws(state)
        if throws != self.throws:
            self.throws = throws
            self._broadcast({"type": "throws", "throws": throws})

    async def async_simulate(self, trigger: str) -> None:
        """Play one rule as if its event had happened (panel test buttons)."""
        if trigger not in TRIGGERS:
            raise StudioValidationError("unknown darts event")
        if not self.config.get("entry_id"):
            raise StudioValidationError("choose a strip for darts first")
        if pick(self.config["rules"], (trigger,)) is None:
            raise StudioValidationError("no effect is assigned to this event")
        self._generation += 1
        await self._handle(
            Reaction("trigger", (trigger,), None), self._generation, event="Test", received=time.monotonic()
        )

    async def _handle(
        self, reaction: Reaction, generation: int, *, event: str = "Rückkehr", received: float | None = None
    ) -> None:
        received = time.monotonic() if received is None else received
        async with self._lock:
            if generation != self._generation:
                return  # a newer event arrived while this one waited
            self._cancel_revert()
            if reaction.kind == "idle":
                await self._show_idle(event, received)
                return
            picked = pick(self.config["rules"], reaction.candidates)
            if picked is None:
                return
            trigger, rule = picked
            if await self._play(trigger, rule["effect_id"], event=event, received=received):
                duration = duration_of(trigger, rule)
                if duration is not None:
                    self._revert = self.hass.loop.call_later(
                        duration,
                        lambda: self.hass.async_create_task(self._handle(Reaction("idle"), generation)),
                    )

    async def _show_idle(self, event: str = "Rückkehr", received: float | None = None) -> None:
        picked = pick(self.config["rules"], idle_candidates(self.player))
        if picked is not None:
            await self._play(picked[0], picked[1]["effect_id"], event=event, received=received)

    async def _play(self, trigger: str, effect_id: str, *, event: str = "", received: float | None = None) -> bool:
        entry_id = self.config.get("entry_id")
        saved = self.studio.data["effects"].get(effect_id)
        if not entry_id or saved is None:
            return False
        effect = Effect.from_dict(saved["effect"])
        trace = self._trace_start(entry_id, event, trigger, saved["name"], effect.playback, received)
        try:
            # live: running players swap in place and native uploads coalesce, so rapid
            # throws never queue up stale effects.
            await self.studio.async_play(
                entry_id, effect, name=saved["name"], live=True, on_strip=lambda error: self._trace_end(trace, error)
            )
        except Exception as err:  # noqa: BLE001 - keep reacting to the next throw
            _LOGGER.warning("Light Studio could not play %s for darts event %s: %s", saved.get("name"), trigger, err)
            self._trace_end(trace, str(err) or type(err).__name__)
            return False
        self.active = trigger
        self._notify()
        return True

    # -- system check --------------------------------------------------------------
    def _trace_start(
        self, entry_id: str, event: str, trigger: str, name: str, playback: str, received: float | None
    ) -> dict[str, Any]:
        now = time.monotonic()
        received = now if received is None else received
        self._trace_seq += 1
        try:
            strip = self.studio.ble_health(entry_id)
        except Exception:  # noqa: BLE001 - diagnostics only
            strip = {}
        polls = strip.get("polls") or {}
        trace: dict[str, Any] = {
            "id": self._trace_seq,
            "at": time.time() - (now - received),
            "event": event,
            "trigger": trigger,
            "effect": name,
            "playback": playback,
            "wait_ms": round(1000 * (now - received)),  # queued behind earlier reactions
            "strip_ms": None,
            "outcome": None,
            "error": None,
            "ble_connected": strip.get("connected", True),
            "ble_busy": strip.get("busy", False),
            "poll_overlap": bool(polls.get("running")),
            "_received": received,
            "_polls": polls.get("count", 0),
        }
        self.traces.append(trace)
        self._broadcast({"type": "trace", "trace": _public(trace)})
        return trace

    def _trace_end(self, trace: dict[str, Any], error: str | None) -> None:
        if trace["outcome"] is not None:
            return
        trace["strip_ms"] = round(1000 * (time.monotonic() - trace["_received"]))
        trace["outcome"] = "ok" if error is None else error if error in ("superseded", "stopped", "cancelled") else "error"
        trace["error"] = None if trace["outcome"] != "error" else error
        polls = self.studio.polls.get(self.config.get("entry_id") or "", {})
        if polls.get("running") or polls.get("count", 0) != trace["_polls"]:
            trace["poll_overlap"] = True
        self._broadcast({"type": "trace", "trace": _public(trace)})

    async def _refresh_agent(self) -> None:
        agent = self.config.get("agent") or {}
        host = self.config.get("host")
        if not agent.get("token") or not host:
            self.agent_state = {"configured": False}
            return
        started = time.monotonic()
        try:
            async with async_get_clientsession(self.hass).get(
                f"http://{host}:{agent['port']}/status",
                headers={"Authorization": f"Bearer {agent['token']}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 401:
                    raise ConnectionError("token rejected")
                resp.raise_for_status()
                data = await resp.json()
            self.agent_state = {"configured": True, "reachable": True, "ms": round(1000 * (time.monotonic() - started)), "data": data}
        except (aiohttp.ClientError, TimeoutError, ValueError, ConnectionError) as err:
            self.agent_state = {"configured": True, "reachable": False, "error": str(err) or type(err).__name__}

    async def async_diagnose(self) -> dict[str, Any]:
        """Check every link of the chain now; the panel calls this while its system view is open."""
        await asyncio.gather(self._refresh_auth(), self._refresh_board(), self._refresh_agent())
        entry_id = self.config.get("entry_id")
        strip: dict[str, Any] | None = None
        if entry_id:
            try:
                strip = self.studio.ble_health(entry_id)
            except StudioValidationError as err:
                strip = {"error": str(err)}
        traces = [_public(t) for t in self.traces]
        status = self.status()
        snapshot = {
            "host": status["host"],
            "enabled": status["enabled"],
            "feed": status["feed"],
            "autodarts": status["autodarts"],
            "rtt": dict(self.rtt),
            "board": dict(self.board),
            "agent": self.agent_state,
            "strip": strip,
            "traces": traces,
            "summary": summarize(traces),
        }
        snapshot["findings"] = findings(snapshot)
        return snapshot

    async def async_action(self, action: str) -> dict[str, Any]:
        """Restart or test one link of the chain."""
        if action == "feed_reconnect":
            await self.async_restart(force=True)
            return {}
        if action in ("strip_reconnect", "strip_benchmark"):
            entry_id = self.config.get("entry_id")
            if not entry_id:
                raise StudioValidationError("choose a strip for darts first")
            if action == "strip_reconnect":
                result = await self.studio.async_reconnect(entry_id)
            else:
                result = await self.studio.async_benchmark(entry_id, 10)
            async with self._lock:
                await self._show_idle("Nach Test")  # the benchmark left test colours on the strip
            return result
        service = action.removeprefix("restart:")
        if service in AGENT_SERVICES and action.startswith("restart:"):
            return await self._agent_restart(service)
        raise StudioValidationError("unknown action")

    async def _agent_restart(self, service: str) -> dict[str, Any]:
        agent = self.config.get("agent") or {}
        if not agent.get("token") or not self.config.get("host"):
            raise StudioValidationError("set up the status agent first")
        try:
            async with async_get_clientsession(self.hass).post(
                f"http://{self.config['host']}:{agent['port']}/restart/{service}",
                headers={"Authorization": f"Bearer {agent['token']}"},
                timeout=aiohttp.ClientTimeout(total=70),
            ) as resp:
                result = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise StudioValidationError(f"agent not reachable: {err}") from err
        if not isinstance(result, dict) or not result.get("ok"):
            output = result.get("output") if isinstance(result, dict) else None
            raise StudioValidationError(f"restart of {service} failed: {output or result}")
        return result

    async def async_set_agent(self, raw: dict[str, Any]) -> None:
        current = self.config.get("agent") or {}
        merged = {"port": raw.get("port", current.get("port")), "token": raw.get("token") or current.get("token")}
        self.config["agent"] = {} if raw.get("remove") else validate_agent(merged)
        await self.studio.async_save()
        await self._refresh_agent()
        self._notify()

    def _cancel_revert(self) -> None:
        if self._revert is not None:
            self._revert.cancel()
            self._revert = None

    # -- configuration -------------------------------------------------------------
    async def async_configure(self, raw: dict[str, Any]) -> None:
        """Connection and LED settings from the panel or the set_darts_mode action."""
        config = validate_config({**raw, "caller": self.config.get("caller", {}), "agent": self.config.get("agent", {})})
        if config["entry_id"] is not None:
            self.studio.coordinator(config["entry_id"])  # must be a loaded strip
        self.studio.data["darts"] = config
        await self.studio.async_save()
        await self.async_restart(force=False)

    def panel_info(self) -> dict[str, Any]:
        devices = []
        for entry in self.studio._entries():
            try:
                info = self.studio.device_info(entry.entry_id)
            except StudioValidationError:
                continue
            devices.append({"entry_id": info["entry_id"], "title": info["title"]})
        effects = {
            effect_id: {"name": item.get("name"), "group": item.get("group"), "playback": item.get("effect", {}).get("playback")}
            for effect_id, item in self.studio.data["effects"].items()
        }
        return {
            "status": self.status(),
            "devices": devices,
            "effects": effects,
            "darts_group": DARTS_GROUP,
            "triggers": [[group, [list(item) for item in items]] for group, items in TRIGGER_GROUPS],
            "state_triggers": sorted(STATE_TRIGGERS),
            "default_duration": DEFAULT_DURATION,
        }


def _public(trace: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in trace.items() if not k.startswith("_")}


# -- sound proxy -----------------------------------------------------------------------


class DartsSoundView(HomeAssistantView):
    """Serves darts-caller's sound files to the Darts panel (same origin, no certificate prompt)."""

    url = SOUND_URL
    name = f"api:{DOMAIN}:darts_sound"
    requires_auth = True

    def __init__(self, controller: DartsController) -> None:
        self.controller = controller

    async def get(self, request: web.Request) -> web.StreamResponse:
        user = request.get("hass_user")
        if user is None or not user.is_admin:
            return web.Response(status=403)
        encoded = request.query.get("path", "")
        feed = self.controller.feed
        if feed is None:
            return web.Response(status=503, text="darts-caller is not configured")
        if not sound_path_ok(encoded):
            return web.Response(status=400, text="not a sound file")
        http = "http" if feed.scheme == "ws" else "https"
        # darts-caller expects the whole file path as one encoded path segment.
        url = f"{http}://{feed.host}:{feed.port}/sounds/{quote(unquote(encoded), safe='')}"
        try:
            async with async_get_clientsession(self.controller.hass, verify_ssl=False).get(
                url, ssl=False, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status != 200:
                    return web.Response(status=resp.status)
                # Read the whole file (``content.read(n)`` returns only what has arrived so far).
                body = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    body += chunk
                    if len(body) > MAX_SOUND_BYTES:
                        return web.Response(status=413)
                content_type = resp.content_type or "audio/mpeg"
        except (aiohttp.ClientError, TimeoutError) as err:
            return web.Response(status=502, text=str(err) or "darts-caller unreachable")
        return web.Response(
            body=bytes(body),
            content_type=content_type,
            headers={"Cache-Control": "private, max-age=604800"},
        )


# -- websocket API -----------------------------------------------------------------------


def _controller(hass: HomeAssistant) -> DartsController:
    return hass.data[_DATA]


def _error(connection: websocket_api.ActiveConnection, msg_id: int, err: Exception) -> None:
    connection.send_error(msg_id, "darts_error", str(err) or type(err).__name__)


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/info"})
@websocket_api.require_admin
@callback
def ws_info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], _controller(hass).panel_info())


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/subscribe"})
@websocket_api.require_admin
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    controller = _controller(hass)

    @callback
    def forward(payload: dict[str, Any]) -> None:
        connection.send_event(msg["id"], payload)

    controller.listeners.add(forward)

    @callback
    def unsubscribe() -> None:
        controller.listeners.discard(forward)

    connection.subscriptions[msg["id"]] = unsubscribe
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/set", vol.Required("config"): dict})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    controller = _controller(hass)
    try:
        await controller.async_configure(msg["config"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"], controller.status())


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/caller", vol.Required("options"): dict})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_caller(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    controller = _controller(hass)
    try:
        await controller.async_set_options(msg["options"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"], controller.status())


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/command", vol.Required("command"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_command(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        await _controller(hass).async_send(msg["command"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/simulate", vol.Required("trigger"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_simulate(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        await _controller(hass).async_simulate(msg["trigger"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/presets"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_presets(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Install the ready-made darts effects; never overwrites the user's own choices."""
    controller = _controller(hass)
    studio = controller.studio
    try:
        effects = dict(studio.data["effects"])
        darts = dict(studio.data["darts"])
        rules = dict(darts.get("rules") or {})
        added, assigned = apply_presets(effects, rules)
        for effect_id in added:  # same validation and shape as effects saved from the panel
            effects[effect_id]["effect"] = Effect.from_dict(effects[effect_id]["effect"]).to_dict()
        darts["rules"] = rules
        studio.data["effects"] = effects
        studio.data["darts"] = validate_config(darts)
        await studio.async_save()
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"], {**controller.panel_info(), "added": added, "assigned": assigned})


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/diagnose"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_diagnose(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        result = await _controller(hass).async_diagnose()
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): f"{WS}/action", vol.Required("action"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_action(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    try:
        result = await _controller(hass).async_action(msg["action"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{WS}/agent",
        vol.Optional("port"): vol.Any(int, None),
        vol.Optional("token"): vol.Any(str, None),
        vol.Optional("remove", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_agent(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    controller = _controller(hass)
    try:
        await controller.async_set_agent(msg)
    except Exception as err:  # noqa: BLE001
        _error(connection, msg["id"], err)
        return
    connection.send_result(msg["id"], controller.status())


async def async_setup_darts(hass: HomeAssistant, controller: DartsController, static_url: str, version: str) -> None:
    """Register the Darts panel, its websocket API and the sound proxy; connect."""
    hass.data[_DATA] = controller
    for handler in (
        ws_info, ws_subscribe, ws_set, ws_caller, ws_command, ws_simulate, ws_presets, ws_diagnose, ws_action, ws_agent
    ):
        websocket_api.async_register_command(hass, handler)
    hass.http.register_view(DartsSoundView(controller))
    if (Path(__file__).parent / "studio_frontend" / "darts_panel.js").is_file():
        frontend.async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="Darts",
            sidebar_icon="mdi:bullseye-arrow",
            frontend_url_path=PANEL_PATH,
            require_admin=True,
            config={
                "_panel_custom": {
                    "name": PANEL_ELEMENT,
                    "module_url": f"{static_url}/darts_panel.js?v={version}",
                    "embed_iframe": False,
                    "trust_external": False,
                }
            },
            update=True,
        )
    # Connects in the background and keeps retrying, so the strip need not be loaded yet.
    await controller.async_restart()
