"""Loxone grouped playback, grouped volume, master volume, and dynamic group handlers."""

from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Match, Optional
from urllib.parse import unquote

from ..responses import CommandResult, build_response
from ..websocket import LoxoneZoneState

logger = logging.getLogger("loxone.handlers.group")


class GroupHandlers:
    """Handles audio/grouped/*, audio/cfg/dgroup/update/*, and audio/<pid>/mastervolume/*."""

    def __init__(
        self,
        get_zone_state: Callable[[int], Optional[LoxoneZoneState]],
        send_player_command: Callable[[int, str, Any], Awaitable[None]],
        update_dynamic_group: Optional[Callable[[str, List[int]], Awaitable[str]]] = None,
    ) -> None:
        self.get_zone_state = get_zone_state
        self.send_player_command = send_player_command
        self._update_dynamic_group = update_dynamic_group
        self._groups: Dict[str, List[int]] = {}

    async def grouped_playback(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/grouped/(play|pause|resume|stop)/<id,id,...>."""
        parts = command.split("?")[0].strip("/").split("/")
        action = parts[2].lower() if len(parts) > 2 else "play"
        response_name = f"grouped_{action}" if action in ("play", "pause", "resume", "stop") else "grouped_play"
        response_mode = "pause" if action in ("pause", "stop") else "play"
        zone_ids = self._parse_zone_list(parts[3] if len(parts) > 3 else "")

        players: List[Dict[str, Any]] = []
        cmd_action = "play" if action in ("play", "resume") else action
        for zid in zone_ids:
            if not self.get_zone_state(zid):
                continue
            try:
                await self.send_player_command(zid, cmd_action, None)
                players.append({"playerid": zid, "mode": response_mode})
            except Exception as exc:
                logger.debug("Grouped %s failed for zone %d: %s", action, zid, exc)

        return build_response(command, response_name, {"players": players})

    async def grouped_volume(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/grouped/volume/<0-100|plus|minus|+N|-N>/<id,id,...>."""
        parts = command.split("?")[0].strip("/").split("/")
        val_token = unquote(parts[3]).strip().lower() if len(parts) > 3 else ""
        zone_ids = self._parse_zone_list(parts[4] if len(parts) > 4 else "")

        players: List[Dict[str, Any]] = []
        for zid in zone_ids:
            state = self.get_zone_state(zid)
            if not state:
                continue
            cur = max(0, min(100, int(state.volume)))
            if val_token in ("+", "plus", "up"):
                target = max(0, min(100, cur + 3))
            elif val_token in ("-", "minus", "down"):
                target = max(0, min(100, cur - 3))
            elif val_token.startswith("+") or val_token.startswith("-"):
                try:
                    target = max(0, min(100, cur + int(float(val_token))))
                except ValueError:
                    continue
            else:
                try:
                    target = max(0, min(100, int(float(val_token))))
                except ValueError:
                    continue

            try:
                await self.send_player_command(zid, "volume", target)
                players.append({"playerid": zid, "volume": target})
            except Exception as exc:
                logger.debug("Grouped volume failed for zone %d: %s", zid, exc)

        return build_response(command, "grouped_volume", {"players": players})

    async def master_volume(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/<pid>/mastervolume/<vol>."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        raw_vol = parts[idx + 2] if len(parts) > idx + 2 else "0"
        try:
            target = max(0, min(100, int(float(raw_vol))))
        except ValueError:
            return build_response(command, "mastervolume", {"success": False, "error": "invalid-volume"})

        state = self.get_zone_state(zone_id)
        if not state:
            return build_response(command, "mastervolume", {"success": False, "error": "zone-not-found"})

        await self.send_player_command(zone_id, "volume", target)
        return build_response(command, "mastervolume", {"success": True, "target": target})

    async def dynamic_group_update(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/dgroup/update/<groupId|new>[/<id,id,...>]."""
        parts = command.split("?")[0].strip("/").split("/")
        group_id_raw = unquote(parts[4]) if len(parts) > 4 else "new"
        zone_ids = self._parse_zone_list(parts[5] if len(parts) > 5 else "")

        if not zone_ids:
            self._groups.pop(group_id_raw, None)
            if self._update_dynamic_group:
                group_id = await self._update_dynamic_group(group_id_raw, [])
                return build_response(command, "dgroup_update", {"id": group_id})
            return build_response(command, "dgroup_update", {"id": group_id_raw})

        group_id = (
            f"grp-{zone_ids[0]}-ma-{int(time.time())}"
            if group_id_raw == "new"
            else group_id_raw
        )
        if self._update_dynamic_group:
            group_id = await self._update_dynamic_group(group_id, zone_ids)
        self._groups[group_id] = zone_ids
        return build_response(command, "dgroup_update", {"id": group_id})

    @staticmethod
    def _parse_zone_list(token: str) -> List[int]:
        out: List[int] = []
        for s in unquote(token or "").split(","):
            s = s.strip()
            if s.isdigit() and int(s) > 0:
                out.append(int(s))
        return out
