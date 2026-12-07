"""Loxone zone playback and control command handlers (Loxone App 17.3 schema compliant)."""

from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Match, Optional
from urllib.parse import unquote

from ..responses import CommandResult, build_empty_response, build_response
from ..websocket import LoxoneZoneState

logger = logging.getLogger("loxone.handlers.zone")

EQ_BAND_NAMES = [
    "31 Hz",
    "62 Hz",
    "125 Hz",
    "250 Hz",
    "500 Hz",
    "1 kHz",
    "2 kHz",
    "4 kHz",
    "8 kHz",
    "16 kHz",
]


class ZoneHandlers:
    """Handles zone commands like play, pause, volume, seek, repeat, shuffle, status, recent, equalizer."""

    def __init__(
        self,
        get_zone_state: Callable[[int], Optional[LoxoneZoneState]],
        send_player_command: Callable[[int, str, Any], Awaitable[None]],
        get_recent_items: Optional[Callable[[int], Awaitable[Dict[str, Any]]]] = None,
        clear_recent_items: Optional[Callable[[int], Awaitable[None]]] = None,
    ) -> None:
        self.get_zone_state = get_zone_state
        self.send_player_command = send_player_command
        self._get_recent_items = get_recent_items
        self._clear_recent_items = clear_recent_items
        self._eq_bands: Dict[int, List[int]] = {}
        self._loudness: Dict[int, bool] = {}

    async def get_status(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns the current state array for a zone."""
        zone_id = self._extract_zone_id(command, match)
        state = self.get_zone_state(zone_id)
        return build_response(command, "status", [state.to_dict()] if state else [])

    async def dynamic_command(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles dynamic playback commands with exact Loxone App 17.3 response schemas."""
        clean_cmd = command.split("?")[0].strip("/")
        parts = clean_cmd.split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1

        if len(parts) <= idx:
            return build_empty_response(command)

        try:
            zone_id = int(parts[idx])
        except ValueError:
            return build_empty_response(command)

        action = parts[idx + 1].lower() if len(parts) > idx + 1 else "play"
        param = unquote(parts[idx + 2]) if len(parts) > idx + 2 else None

        logger.debug("Zone command: zone=%d action=%s param=%s", zone_id, action, param)

        state = self.get_zone_state(zone_id)

        if action in ("play", "resume"):
            await self.send_player_command(zone_id, action, None)
            return build_response(command, action, True)

        if action == "pause":
            await self.send_player_command(zone_id, "pause", None)
            return build_response(command, "pause", True)

        if action in ("stop", "off"):
            await self.send_player_command(zone_id, action, None)
            return build_response(command, action, True)

        if action == "on":
            await self.send_player_command(zone_id, "power_on", None)
            return build_response(command, "on", True)

        if action == "volume":
            vol_val = self._parse_volume(zone_id, param)
            if vol_val is not None:
                await self.send_player_command(zone_id, "volume", vol_val)
            return build_response(command, "volume", True)

        if action == "position":
            if param is not None and param.strip() != "":
                try:
                    pos = max(0, int(float(param)))
                    await self.send_player_command(zone_id, "seek", pos)
                    return build_response(command, "position", [{"position": pos}])
                except ValueError:
                    pass
            current_pos = int(state.time) if state else 0
            return build_response(command, "position", [{"position": max(0, current_pos)}])

        if action == "queueplus":
            await self.send_player_command(zone_id, "next", None)
            return build_response(command, "queueplus", {"action": "queueplus"})

        if action == "queueminus":
            await self.send_player_command(zone_id, "previous", None)
            return build_response(command, "queueminus", {"action": "queueminus"})

        if action == "repeat":
            repeat_mode = self._parse_repeat(zone_id, param)
            await self.send_player_command(zone_id, "repeat", repeat_mode)
            return build_response(command, "repeat", {"repeat": repeat_mode})

        if action == "shuffle":
            shuffle_val = self._parse_shuffle(zone_id, param)
            await self.send_player_command(zone_id, "shuffle", shuffle_val)
            return build_response(command, "shuffle", {"shuffle": shuffle_val})

        return build_empty_response(command)

    async def loudness(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/<pid>/loudness[/<0|1>]."""
        parts = command.split("?")[0].strip("/").split("/")
        zone_id = self._extract_zone_id(command, match)
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        val = parts[idx + 2] if len(parts) > idx + 2 else None
        if val is not None and val != "":
            self._loudness[zone_id] = val.lower() in ("1", "true", "on", "enable")
        return build_response(command, "loudness", bool(self._loudness.get(zone_id, False)))

    async def get_eq(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns 10-band equalizer settings conforming to GetEqualizerSchema."""
        zone_id = self._extract_cfg_or_zone_id(command)
        bands = self._eq_bands.get(zone_id, [0] * 10)
        eq_list = [
            {
                "id": str(i),
                "name": EQ_BAND_NAMES[i],
                "low": -10,
                "high": 10,
                "step": 1,
                "value": bands[i],
            }
            for i in range(10)
        ]
        return build_response(command, "geteq", eq_list)

    async def set_eq(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/seteq/<pid>/<values> or audio/cfg/seteq/<pid>/<band>/<val>."""
        parts = command.split("?")[0].strip("/").split("/")
        zone_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        bands = list(self._eq_bands.get(zone_id, [0] * 10))

        if len(parts) >= 6:
            try:
                band_idx = int(parts[4])
                val = max(-10, min(10, int(float(parts[5]))))
                if 0 <= band_idx < 10:
                    bands[band_idx] = val
                    self._eq_bands[zone_id] = bands
                    self._sync_eq_to_state(zone_id, bands)
                    return build_response(
                        command,
                        "seteq",
                        {
                            "id": str(band_idx),
                            "name": EQ_BAND_NAMES[band_idx],
                            "type": "equalizer",
                            "values": bands,
                        },
                    )
            except ValueError:
                pass
        elif len(parts) >= 5:
            raw_vals = unquote(parts[4]).split(",")
            if len(raw_vals) == 10:
                try:
                    bands = [max(-10, min(10, int(float(v)))) for v in raw_vals]
                    self._eq_bands[zone_id] = bands
                    self._sync_eq_to_state(zone_id, bands)
                except ValueError:
                    pass

        return build_response(
            command,
            "seteq",
            [{"band": i, "value": bands[i]} for i in range(10)],
        )

    async def equalizer(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Sets or gets equalizer settings."""
        zone_id = self._extract_cfg_or_zone_id(command)
        bands = self._eq_bands.get(zone_id, [0] * 10)
        return build_response(
            command,
            "equalizer",
            {"success": True, "bands": bands, "equalizerSettings": ",".join(str(b) for b in bands)},
        )

    async def get_recent(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns or clears recently played tracks for a zone ({items, ts})."""
        parts = command.split("?")[0].strip("/").split("/")
        zone_id = self._extract_zone_id(command, match)
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        sub_action = parts[idx + 2].lower() if len(parts) > idx + 2 else ""

        if sub_action == "clear" and self._clear_recent_items:
            await self._clear_recent_items(zone_id)
            return build_response(command, "recent", {"items": [], "ts": int(time.time())})

        if self._get_recent_items:
            rec = await self._get_recent_items(zone_id)
            if isinstance(rec, dict):
                return build_response(
                    command,
                    "recent",
                    {
                        "items": list(rec.get("items", [])),
                        "ts": int(rec.get("ts") or time.time()),
                    },
                )

        return build_response(command, "recent", {"items": [], "ts": int(time.time())})

    def _sync_eq_to_state(self, zone_id: int, bands: List[int]) -> None:
        state = self.get_zone_state(zone_id)
        if state:
            state.equalizerSettings = ",".join(str(b) for b in bands)

    def _extract_zone_id(self, command: str, match: Optional[Match[str]]) -> int:
        if match and "zone" in match.groupdict():
            return int(match.group("zone"))
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        try:
            return int(parts[idx])
        except (IndexError, ValueError):
            return 1

    def _extract_cfg_or_zone_id(self, command: str) -> int:
        parts = command.split("?")[0].strip("/").split("/")
        for p in parts:
            if p.isdigit():
                return int(p)
        return 1

    def _parse_volume(self, zone_id: int, param: Optional[str]) -> Optional[int]:
        if param is None or param == "":
            return None
        state = self.get_zone_state(zone_id)
        current_vol = state.volume if state else 30

        low = param.strip().lower()
        if low in ("+", "plus", "up"):
            return max(0, min(100, current_vol + 3))
        if low in ("-", "minus", "down"):
            return max(0, min(100, current_vol - 3))
        if low.startswith("+") or low.startswith("-"):
            try:
                delta = int(float(low))
                return max(0, min(100, current_vol + delta))
            except ValueError:
                return None
        try:
            val = int(float(low))
            return max(0, min(100, val))
        except ValueError:
            return None

    def _parse_repeat(self, zone_id: int, param: Optional[str]) -> int:
        if param is not None and param.strip() != "":
            low = param.strip().lower()
            if low in ("3", "one", "track"):
                return 3
            if low in ("1", "all", "queue"):
                return 1
            if low in ("0", "off", "none"):
                return 0
        # Cycle: 0 -> 1 -> 3 -> 0
        state = self.get_zone_state(zone_id)
        cur = state.plrepeat if state else 0
        return 1 if cur == 0 else (3 if cur == 1 else 0)

    def _parse_shuffle(self, zone_id: int, param: Optional[str]) -> bool:
        if param is not None and param.strip() != "":
            low = param.strip().lower()
            if low in ("1", "on", "enable", "true"):
                return True
            if low in ("0", "off", "disable", "false"):
                return False
        state = self.get_zone_state(zone_id)
        return not bool(state.plshuffle) if state else True
