"""Loxone queue management command handlers (Loxone App 17.3 schema compliant)."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, Match, Optional
from urllib.parse import unquote

from ..responses import CommandResult, build_response

logger = logging.getLogger("loxone.handlers.queue")


class QueueHandlers:
    """Handles queue retrieval, item selection, moving, removal, insertion, and clearing."""

    def __init__(
        self,
        get_queue_items: Callable[[int, int, int], Awaitable[Dict[str, Any]]],
        control_queue: Callable[[int, str, Any], Awaitable[None]],
    ) -> None:
        self.get_queue_items = get_queue_items
        self.control_queue = control_queue

    async def get_queue(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns the current queue of a zone conforming to GetQueueSchema."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        start = int(parts[idx + 2]) if len(parts) > idx + 2 and parts[idx + 2].isdigit() else 0
        raw_limit = parts[idx + 3] if len(parts) > idx + 3 else "50"
        try:
            limit = int(raw_limit)
            if limit <= 0:
                limit = 200
        except ValueError:
            limit = 50

        queue_data = await self.get_queue_items(zone_id, start, limit)
        # Ensure required top-level fields exist
        normalized = {
            "id": str(queue_data.get("id", zone_id)),
            "items": list(queue_data.get("items", [])),
            "shuffle": bool(queue_data.get("shuffle", False)),
            "start": int(queue_data.get("start", start)),
            "totalitems": int(queue_data.get("totalitems", len(queue_data.get("items", [])))),
        }
        return build_response(command, "getqueue", [normalized])

    async def queue_play(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Plays a specific item in the queue: audio/<pid>/queue/play/<uniqueId>."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        item_id = unquote("/".join(parts[idx + 3 :])) if len(parts) > idx + 3 else ""

        await self.control_queue(zone_id, "play_item", item_id)
        return build_response(command, "queue", {"play": item_id})

    async def queue_remove(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Removes a specific item from the queue: audio/<pid>/queue/remove/<uid>."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        start_idx = idx + 3 if len(parts) > idx + 1 and parts[idx + 1] == "queue" else idx + 2
        item_id = unquote("/".join(parts[start_idx:])) if len(parts) > start_idx else ""

        await self.control_queue(zone_id, "remove", item_id)
        return build_response(command, "remove", {"deleted": item_id})

    async def queue_move(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Moves an item in the queue: audio/<pid>/queue/move/<src>/before/<target> or .../end."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        rest = parts[idx + 3 :]

        src = ""
        target = "end"
        if "before" in rest:
            b_idx = rest.index("before")
            src = unquote("/".join(rest[:b_idx]))
            target = unquote("/".join(rest[b_idx + 1 :])) or "end"
        elif rest and rest[-1] == "end":
            src = unquote("/".join(rest[:-1]))
            target = "end"
        else:
            src = unquote("/".join(rest))

        await self.control_queue(zone_id, "move", {"src": src, "target": target})
        return build_response(command, "move", "ok")

    async def queue_clear(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Clears the queue of a zone."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1

        await self.control_queue(zone_id, "clear", None)
        return build_response(command, "clear", "ok")

    async def queue_add(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Appends an item to the queue."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        media_id = unquote("/".join(parts[idx + 2 :])) if len(parts) > idx + 2 else ""

        await self.control_queue(zone_id, "add", media_id)
        return build_response(command, "queueadd", "ok")

    async def queue_insert(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Inserts an item next in the queue."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        media_id = unquote("/".join(parts[idx + 2 :])) if len(parts) > idx + 2 else ""

        await self.control_queue(zone_id, "insert", media_id)
        return build_response(command, "queueinsert", "ok")

    async def queue_and_play(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Adds an item and starts playing immediately."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        media_id = unquote("/".join(parts[idx + 2 :])) if len(parts) > idx + 2 else ""

        await self.control_queue(zone_id, "play_media", media_id)
        return build_response(command, "queueandplay", "ok")
