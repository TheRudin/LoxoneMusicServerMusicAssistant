"""Loxone WebSocket notification, connection registry, and state broadcasting."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from aiohttp import web

from .config import ServerConfig
from .responses import serialize_result

logger = logging.getLogger("loxone.websocket")

_AUDIOPATH_PREFIXES = (
    "library://",
    "library:",
    "spotify:",
    "spotify@",
    "http://",
    "https://",
    "ma:",
    "radio:",
    "playlist:",
    "album:",
    "artist:",
    "track:",
)


def _looks_like_audiopath(value: str) -> bool:
    low = (value or "").strip().lower()
    return any(low.startswith(p) for p in _AUDIOPATH_PREFIXES)


@dataclass
class LoxoneZoneState:
    """Wire representation of an AudioServer zone state for Loxone clients."""

    playerid: int
    name: str
    power: str = "on"  # "on" | "off" | "offline"
    mode: str = "stop"  # "play" | "pause" | "stop"
    clientState: str = "on"  # "on" | "off"
    time: int = 0
    duration: int = 0
    volume: int = 30
    title: str = ""
    artist: str = ""
    album: str = ""
    station: str = ""
    sourceName: str = ""
    coverurl: str = ""
    audiopath: str = ""
    audiotype: int = 0  # 0=File, 1=Radio, 2=Playlist, 3=LineIn, 4=AirPlay, 5=Spotify
    type: int = 2  # FileType.File
    plrepeat: int = 0  # 0=None, 1=Queue, 3=Track
    plshuffle: int = 0  # 0=Off, 1=On
    equalizerSettings: str = "0,0,0,0,0,0,0,0,0,0"
    syncedzones: List[int] = field(default_factory=list)
    mastervolume: int = 0
    qindex: int = 0
    parent: Optional[Dict[str, Any]] = None
    qid: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        # Never expose raw URIs/audiopaths as human-readable title or station
        if (not d["title"] or _looks_like_audiopath(d["title"])) and d["name"]:
            d["title"] = d["name"]
        if d["station"] and _looks_like_audiopath(d["station"]):
            d["station"] = ""
        # Clamp volume and numeric fields for strict Zod validation
        d["volume"] = max(0, min(100, int(d.get("volume") or 0)))
        d["time"] = max(0, int(d.get("time") or 0))
        d["duration"] = max(0, int(d.get("duration") or 0))
        d["qindex"] = max(0, int(d.get("qindex") or 0))
        d["plrepeat"] = d["plrepeat"] if d["plrepeat"] in (0, 1, 3) else 0
        d["plshuffle"] = 1 if d.get("plshuffle") else 0
        if d["mode"] not in ("play", "pause", "stop", "resume"):
            d["mode"] = "stop"
        if d["power"] not in ("on", "off", "offline", "starting", "rebooting", "updating"):
            d["power"] = "off"
        if d.get("qid") is None:
            d.pop("qid", None)
        return d


class LoxoneWebSocketNotifier:
    """Manages active WebSocket connections and broadcasts zone state updates."""

    def __init__(
        self,
        config: ServerConfig,
        get_all_states: Callable[[], List[LoxoneZoneState]],
        router: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.get_all_states = get_all_states
        self.router = router
        self.connections: Set[Tuple[web.WebSocketResponse, str]] = set()
        self.recent_commands: List[Dict[str, Any]] = []
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._start_time = time.time()

    def record_command(self, source: str, proto: str, command: str) -> None:
        """Records a recent command for diagnosis."""
        trimmed = command[:120] + "..." if len(command) > 120 else command
        self.recent_commands.append({
            "time": int(time.time()),
            "source": source,
            "proto": proto,
            "command": trimmed,
        })
        if len(self.recent_commands) > 40:
            self.recent_commands = self.recent_commands[-40:]

    def get_connection_info(self) -> List[Dict[str, Any]]:
        """Returns details on currently connected WebSocket clients."""
        res = []
        for ws, srv in list(self.connections):
            res.append({"server": srv, "closed": bool(ws.closed)})
        return res

    def get_recent_commands(self) -> List[Dict[str, Any]]:
        """Returns recent commands received via HTTP or WebSocket."""
        return list(self.recent_commands)

    def set_router(self, router: Any) -> None:
        """Sets or updates the router for WS command dispatch."""
        self.router = router

    def _build_hw_events(self) -> List[Dict[str, Any]]:
        """Constructs hardware telemetry events expected by Miniserver."""
        uptime = int(time.time() - self._start_time)
        client_id = f"{self.config.clean_mac}#1"
        events = [
            {"client_id": client_id, "event_id": 2005, "value": 0},
            {"client_id": client_id, "event_id": 2101, "value": 67},
            {"client_id": client_id, "event_id": 2100, "value": 0},
            {"client_id": client_id, "event_id": 2102, "value": 0},
            {"client_id": client_id, "event_id": 2103, "value": 0},
            {"client_id": client_id, "event_id": 2105, "value": uptime},
            {"client_id": client_id, "event_id": 2106, "value": 56},
        ]
        for serial in self.config.stereo_extensions or {}:
            for channel in (1, 2):
                events.extend(
                    {"client_id": f"{serial}#{channel}", "event_id": event_id, "value": value}
                    for event_id, value in ((2100, 0), (2101, 0), (2102, 0), (2103, 0), (2104, 1), (2105, uptime))
                )
        return events

    async def start(self) -> None:
        """Starts the periodic heartbeat task."""
        self._running = True
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def stop(self) -> None:
        """Stops the heartbeat loop and closes all connections."""
        self._running = False
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None

        for ws, _ in list(self.connections):
            try:
                await ws.close()
            except Exception:
                pass
        self.connections.clear()

    async def handle_connection(self, request: web.Request, server_name: str) -> web.WebSocketResponse:
        """Upgrades HTTP connection to WebSocket and registers the client."""
        requested_proto = request.headers.get("Sec-WebSocket-Protocol")
        protocols: tuple[str, ...] = (
            tuple(p.strip() for p in requested_proto.split(",") if p.strip())
            if requested_proto
            else ("remotecontrol", "miniserver")
        )
        ws = web.WebSocketResponse(heartbeat=None, protocols=protocols)
        await ws.prepare(request)

        entry = (ws, server_name)
        self.connections.add(entry)
        logger.info(
            "Loxone WebSocket connected on %s from %s (total: %d)",
            server_name,
            request.remote,
            len(self.connections),
        )

        snapshot_sent = False
        fallback_task: Optional[asyncio.Task[None]] = None

        async def _send_zone_snapshot(force: bool = False) -> None:
            nonlocal snapshot_sent
            if (snapshot_sent and not force) or ws.closed:
                return
            snapshot_sent = True
            states = self.get_all_states()
            for state in states:
                try:
                    await ws.send_str(json.dumps({"audio_event": [state.to_dict()]}))
                except Exception:
                    break

        async def _app_snapshot_fallback() -> None:
            try:
                await asyncio.sleep(5.0)
                await _send_zone_snapshot()
            except asyncio.CancelledError:
                pass

        try:
            # 1. Send identification string immediately
            greeting = self.config.get_identification(server_name)
            await ws.send_str(greeting)

            # 2. Miniserver (msHttp) receives hw_event and initial zone states immediately;
            #    Loxone App (appHttp) is still "initializing" until secure/authenticate/ is
            #    answered and drops earlier audio_event frames (see sonn-audio/core #469).
            if server_name == "msHttp":
                hw_payload = json.dumps({"hw_event": self._build_hw_events()})
                await ws.send_str(hw_payload)
                await _send_zone_snapshot()
            else:
                fallback_task = asyncio.create_task(_app_snapshot_fallback())

            # 3. Listen for incoming messages and execute commands via router
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    command = msg.data.strip()
                    logger.debug("Received WS text from %s: %s", server_name, command)
                    if command:
                        self.record_command(server_name, "ws", command)
                    if command and self.router:
                        try:
                            result = await self.router.dispatch(command)
                            response_text = serialize_result(result)
                            await ws.send_str(response_text)
                        except Exception as exc:
                            logger.warning("Error processing WS command '%s': %s", command, exc)
                            err_payload = json.dumps({"command": command, "error": str(exc)})
                            await ws.send_str(err_payload)
                        if server_name != "msHttp" and command.lower().startswith("secure/authenticate"):
                            if fallback_task and not fallback_task.done():
                                fallback_task.cancel()
                            await _send_zone_snapshot()
                        elif server_name == "msHttp" and command.lower().strip("/") == "audio/cfg/ready":
                            # Miniserver transitions to SERVERSTATE_ONLINE right around audio/cfg/ready;
                            # re-push hw_event and every zone's audio_event so per-zone clientState
                            # turns online immediately without waiting for a playback/volume change.
                            try:
                                await ws.send_str(json.dumps({"hw_event": self._build_hw_events()}))
                            except Exception:
                                pass
                            await _send_zone_snapshot(force=True)
                elif msg.type == web.WSMsgType.ERROR:
                    logger.warning("WS connection error on %s: %s", server_name, ws.exception())
        finally:
            if fallback_task and not fallback_task.done():
                fallback_task.cancel()
            self.connections.discard(entry)
            logger.info("Loxone WebSocket disconnected from %s (remaining: %d)", server_name, len(self.connections))

        return ws

    def _schedule_broadcast(self, message: str) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcast_message(message))
        except RuntimeError:
            pass

    async def broadcast_message(self, message: str) -> None:
        """Broadcasts a raw JSON string to all open WebSocket connections."""
        for ws, srv in list(self.connections):
            if ws.closed:
                self.connections.discard((ws, srv))
                continue
            try:
                await ws.send_str(message)
            except Exception as exc:
                logger.debug("Failed to send WS message to %s: %s", srv, exc)
                self.connections.discard((ws, srv))

    def notify_zone_state_changed(self, state: LoxoneZoneState) -> None:
        """Broadcasts an updated zone state to all clients."""
        payload = json.dumps({"audio_event": [state.to_dict()]})
        self._schedule_broadcast(payload)

    def notify_queue_updated(self, zone_id: int, queue_size: int) -> None:
        """Broadcasts audio_queue_event."""
        payload = json.dumps(
            {
                "audio_queue_event": [
                    {
                        "playerid": int(zone_id),
                        "queuesize": int(queue_size),
                        "restrictions": 1,
                    }
                ]
            }
        )
        self._schedule_broadcast(payload)

    def notify_room_favorites_changed(self, zone_id: int, count: int) -> None:
        """Broadcasts roomfavchanged_event."""
        payload = json.dumps(
            {
                "roomfavchanged_event": [
                    {
                        "playerid": int(zone_id),
                        "count": int(count),
                    }
                ]
            }
        )
        self._schedule_broadcast(payload)

    def notify_recently_played_changed(self, zone_id: int, ts: Optional[int] = None) -> None:
        """Broadcasts recentlyplayedchanged_event."""
        payload = json.dumps(
            {
                "recentlyplayedchanged_event": [
                    {
                        "playerid": int(zone_id),
                        "ts": int(ts if ts is not None else time.time()),
                    }
                ]
            }
        )
        self._schedule_broadcast(payload)

    def notify_global_search_result(
        self,
        result_payload: Dict[str, Any],
        search_type: str,
        unique: str,
    ) -> None:
        """Broadcasts an unsolicited globalsearch_result ticket (type: local | tunein | spotify)."""
        payload = json.dumps(
            {
                "globalsearch_result": result_payload,
                "type": search_type,
                "unique": unique,
            }
        )
        self._schedule_broadcast(payload)

    def notify_custom_url_changed(self, action: str, station_id: str) -> None:
        """Broadcasts customurl_changed_event (object shape per Loxone 17.3 schema)."""
        payload = json.dumps(
            {
                "customurl_changed_event": {
                    "action": action,
                    "id": str(station_id),
                }
            }
        )
        self._schedule_broadcast(payload)

    def notify_service_changed(self) -> None:
        """Broadcasts service_changed_event (object shape per Loxone 17.3 schema)."""
        payload = json.dumps(
            {
                "service_changed_event": {
                    "action": "serviceschanged",
                }
            }
        )
        self._schedule_broadcast(payload)

    def notify_restart(self) -> None:
        """Broadcasts restart_event (boolean per Loxone 17.3 schema)."""
        payload = json.dumps({"restart_event": True})
        self._schedule_broadcast(payload)

    async def _heartbeat_loop(self) -> None:
        tick = 0
        while self._running:
            try:
                await asyncio.sleep(10.0)
                tick += 1
                hw_payload = json.dumps({"hw_event": self._build_hw_events()})
                zone_payloads: Optional[List[str]] = None
                if tick % 6 == 0:
                    zone_payloads = [
                        json.dumps({"audio_event": [s.to_dict()]})
                        for s in self.get_all_states()
                    ]
                for ws, srv in list(self.connections):
                    if srv == "msHttp":
                        try:
                            await ws.send_str(hw_payload)
                            if zone_payloads:
                                for zp in zone_payloads:
                                    await ws.send_str(zp)
                        except Exception:
                            self.connections.discard((ws, srv))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error in heartbeat loop: %s", exc)
