"""Bi-directional state synchronization between Music Assistant and Loxone zones (Standalone Bridge)."""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from ..config import ServerConfig
from ..loxone.handlers.favorite_handlers import to_loxone_library_audiopath, to_ma_uri
from ..loxone.websocket import LoxoneWebSocketNotifier, LoxoneZoneState
from .client import MusicAssistantClient

logger = logging.getLogger("music_assistant.sync")


class MusicAssistantZoneSync:
    """Synchronizes Music Assistant players, Speaker Groups, queues, and library with Loxone AudioServer."""

    def __init__(
        self,
        config: ServerConfig,
        ma_client: MusicAssistantClient,
        notifier: LoxoneWebSocketNotifier,
    ) -> None:
        self.config = config
        self.ma_client = ma_client
        self.notifier = notifier

        self.zone_to_player: Dict[int, str] = {}
        self.player_to_zone: Dict[str, int] = {}
        self.zone_states: Dict[int, LoxoneZoneState] = {}
        self.ma_players: Dict[str, Dict[str, Any]] = {}
        self.ma_queues: Dict[str, Dict[str, Any]] = {}
        self._recent_by_zone: Dict[int, List[Dict[str, Any]]] = {}

        self.ma_client.register_event_handler(self._on_ma_event)

    @staticmethod
    def _is_protocol_player(player: Dict[str, Any]) -> bool:
        return str(player.get("type", "")).lower() == "protocol"

    @staticmethod
    def _is_group_player(player: Dict[str, Any]) -> bool:
        if str(player.get("type", "")).lower() == "group":
            return True
        pid = str(player.get("player_id", ""))
        return pid.startswith(("syncgroup_", "ugp_")) or bool(player.get("group_members"))

    def _resolve_image_url(self, item: Dict[str, Any]) -> str:
        """Extracts or proxies a Music Assistant image dict into an HTTP URL."""
        img = item.get("image")
        if not img and isinstance(item.get("metadata"), dict):
            imgs = item["metadata"].get("images") or []
            if imgs:
                img = imgs[0]
        if not img and isinstance(item.get("album"), dict):
            img = item["album"].get("image")

        if isinstance(img, str):
            if img.startswith(("http://", "https://")):
                return img
            return ""
        if isinstance(img, dict):
            path = str(img.get("path") or "")
            if path.startswith(("http://", "https://")) and img.get("remotely_accessible", True):
                return path
            provider = str(img.get("provider") or "")
            if path and provider:
                return f"{self.config.ma_url.rstrip('/')}/imageproxy?path={quote(path)}&provider={quote(provider)}&size=500"
        raw_url = str(item.get("image_url") or "")
        if raw_url.startswith(("http://", "https://")):
            return raw_url
        return ""

    async def initialize(self) -> None:
        """Initial bootstrap: fetches visible players, Speaker Groups, and queues from MA."""
        try:
            players = await self.ma_client.get_players()
            for p in players:
                pid = p.get("player_id")
                if not pid or self._is_protocol_player(p) or p.get("hide_in_ui") or p.get("enabled") is False:
                    continue
                self.ma_players[pid] = p

            queues = await self.ma_client.get_player_queues()
            for q in queues:
                qid = q.get("queue_id")
                if qid:
                    self.ma_queues[qid] = q

            self._build_default_zone_mapping()
            self._update_all_zone_states()
            logger.info("Initialized zone mapping: %d zones mapped to MA players/groups", len(self.zone_to_player))
        except Exception as exc:
            logger.error("Failed to initialize zone mapping from MA: %s", exc)

    def _build_default_zone_mapping(self) -> None:
        """Maps Speaker Groups first, then Players alphabetically to Loxone zones."""
        sorted_items = sorted(
            self.ma_players.items(),
            key=lambda kv: (
                0 if self._is_group_player(kv[1]) else 1,
                str(kv[1].get("display_name") or kv[1].get("name") or "").lower(),
            ),
        )
        zone_id = 1
        for pid, player in sorted_items:
            if pid not in self.player_to_zone:
                self.zone_to_player[zone_id] = pid
                self.player_to_zone[pid] = zone_id
                logger.debug("Mapped Zone %d -> MA %s '%s' (%s)", zone_id, "Group" if self._is_group_player(player) else "Player", player.get("name"), pid)
                zone_id += 1

    def apply_loxone_config(self, raw_config: Any) -> None:
        """Reconciles zone names / mappings from Loxone Config setconfig payload."""
        if not isinstance(raw_config, list):
            return

        server_mac = self.config.clean_mac
        players_config = []
        for item in raw_config:
            if isinstance(item, dict):
                for k, v in item.items():
                    if k.replace(":", "").replace("-", "").upper() == server_mac and isinstance(v, dict):
                        players_config = v.get("players", [])
                        break

        if not players_config:
            return

        for p_cfg in players_config:
            zid = int(p_cfg.get("id", 0))
            zname = str(p_cfg.get("name", "")).strip()
            if zid and zid in self.zone_states and zname:
                self.zone_states[zid].name = zname
                self.notifier.notify_zone_state_changed(self.zone_states[zid])

    def get_all_states(self) -> List[LoxoneZoneState]:
        return list(self.zone_states.values())

    def get_zone_state(self, zone_id: int) -> Optional[LoxoneZoneState]:
        return self.zone_states.get(zone_id)

    def _update_all_zone_states(self) -> None:
        for zid, pid in self.zone_to_player.items():
            self.zone_states[zid] = self._project_zone_state(zid, pid)

    def _project_zone_state(self, zone_id: int, player_id: str) -> LoxoneZoneState:
        player = self.ma_players.get(player_id, {})
        queue = self.ma_queues.get(player_id, {})
        cur_item = queue.get("current_item") or {}
        media_item = cur_item.get("media_item") or {}

        playback_state = str(player.get("playback_state", "idle")).lower()
        mode = "play" if "play" in playback_state else ("pause" if "pause" in playback_state else "stop")

        powered = player.get("powered", True)
        available = player.get("available", True)
        power_str = "offline" if not available else ("on" if powered else "off")

        if self._is_group_player(player) and player.get("group_volume") is not None:
            vol = player.get("group_volume")
        elif player.get("volume_level") is not None:
            vol = player.get("volume_level")
        elif player.get("group_volume") is not None:
            vol = player.get("group_volume")
        else:
            vol = 30
        volume = max(0, min(100, int(vol)))

        uri = cur_item.get("uri") or media_item.get("uri") or ""
        is_radio = "radio" in str(media_item.get("media_type", "")).lower() or "radio" in uri.lower()

        title = media_item.get("name") or cur_item.get("name") or ""
        artist = ""
        artists = media_item.get("artists", [])
        if artists and isinstance(artists, list):
            artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name"))
        album = ""
        alb = media_item.get("album")
        if alb and isinstance(alb, dict):
            album = alb.get("name", "")

        station = ""
        if is_radio:
            station = title
            audiotype = 1
            audiopath = uri
            duration = 0
        else:
            audiotype = 0
            audiopath = to_loxone_library_audiopath(uri)
            duration = int(cur_item.get("duration") or media_item.get("duration") or 0)

        elapsed = int(queue.get("elapsed_time") or player.get("elapsed_time") or 0)
        image_url = self._resolve_image_url(cur_item) or self._resolve_image_url(media_item)

        repeat_mode = str(queue.get("repeat_mode", "off")).lower()
        plrepeat = 3 if repeat_mode == "one" else (1 if repeat_mode == "all" else 0)
        plshuffle = 1 if queue.get("shuffle_enabled") else 0

        existing = self.zone_states.get(zone_id)
        zone_name = (existing.name if existing and existing.name else None) or player.get("display_name") or player.get("name") or f"Zone {zone_id}"

        return LoxoneZoneState(
            playerid=zone_id,
            name=zone_name,
            power=power_str,
            mode=mode,
            clientState="on" if available else "off",
            time=max(0, elapsed),
            duration=max(0, duration),
            volume=volume,
            title=title,
            artist=artist,
            album=album,
            station=station,
            sourceName="Music Assistant" if mode == "play" else "",
            coverurl=image_url,
            audiopath=audiopath,
            audiotype=audiotype,
            type=2,
            plrepeat=plrepeat,
            plshuffle=plshuffle,
            qindex=int(queue.get("current_index") or 0),
        )

    def _on_ma_event(self, event: Dict[str, Any]) -> None:
        evt_type = str(event.get("event", "")).lower()
        obj_id = str(event.get("object_id", ""))
        data = event.get("data")

        if evt_type in ("player_updated", "player_added") and isinstance(data, dict):
            pid = data.get("player_id") or obj_id
            if self._is_protocol_player(data) or data.get("hide_in_ui"):
                return
            self.ma_players[pid] = data
            zid = self.player_to_zone.get(pid)
            if zid:
                state = self._project_zone_state(zid, pid)
                self.zone_states[zid] = state
                self.notifier.notify_zone_state_changed(state)

        elif evt_type in ("queue_updated", "queue_items_updated") and isinstance(data, dict):
            qid = data.get("queue_id") or obj_id
            self.ma_queues[qid] = data
            zid = self.player_to_zone.get(qid)
            if zid:
                state = self._project_zone_state(zid, qid)
                self.zone_states[zid] = state
                self.notifier.notify_zone_state_changed(state)
                items_cnt = int(data.get("items") or 0)
                self.notifier.notify_queue_updated(zid, items_cnt)

    # --- Actions invoked by Loxone Handlers ---

    async def handle_player_command(self, zone_id: int, action: str, param: Any) -> None:
        player_id = self.zone_to_player.get(zone_id)
        if not player_id:
            return
        player = self.ma_players.get(player_id, {})
        if action in ("play", "resume"):
            await self.ma_client.player_cmd(player_id, "power", {"powered": True})
            await self.ma_client.player_cmd(player_id, "play")
        elif action == "pause":
            await self.ma_client.player_cmd(player_id, "pause")
        elif action == "stop":
            await self.ma_client.player_cmd(player_id, "stop")
        elif action == "off":
            await self.ma_client.player_cmd(player_id, "power", {"powered": False})
        elif action == "power_on":
            await self.ma_client.player_cmd(player_id, "power", {"powered": True})
        elif action == "volume":
            vol = max(0, min(100, int(param)))
            cmd_name = "group_volume" if self._is_group_player(player) else "volume_set"
            await self.ma_client.player_cmd(player_id, cmd_name, {"volume_level": vol})
        elif action == "seek":
            await self.ma_client.queue_cmd(player_id, "seek", {"position": int(param)})
        elif action == "next":
            await self.ma_client.queue_cmd(player_id, "next")
        elif action == "previous":
            await self.ma_client.queue_cmd(player_id, "previous")
        elif action == "repeat":
            mode_str = "one" if param == 3 else ("all" if param == 1 else "off")
            await self.ma_client.queue_cmd(player_id, "repeat", {"repeat_mode": mode_str})
        elif action == "shuffle":
            await self.ma_client.queue_cmd(player_id, "shuffle", {"shuffle_enabled": bool(param)})

    async def handle_play_media(
        self,
        zone_id: int,
        media_path: str,
        parent_path: Optional[str] = None,
        shuffle: Optional[bool] = None,
    ) -> None:
        player_id = self.zone_to_player.get(zone_id)
        if not player_id:
            return
        target = to_ma_uri(media_path)
        parent = to_ma_uri(parent_path) if parent_path else None
        if parent:
            try:
                await self.ma_client.play_media(player_id, parent, option="replace", start_item=target, shuffle=shuffle)
                return
            except Exception:
                pass
        await self.ma_client.play_media(player_id, target, option="replace", shuffle=shuffle)

    async def handle_queue_control(self, zone_id: int, cmd: str, param: Any) -> None:
        player_id = self.zone_to_player.get(zone_id)
        if not player_id:
            return
        if cmd == "clear":
            await self.ma_client.queue_cmd(player_id, "clear")
        elif cmd in ("play_item", "play"):
            await self.ma_client.queue_cmd(player_id, "play_index", {"index": param})
        elif cmd == "remove":
            await self.ma_client.queue_cmd(player_id, "delete_item", {"item_id_or_index": param})
        elif cmd == "play_media":
            await self.ma_client.play_media(player_id, to_ma_uri(str(param)), option="play")
        elif cmd == "add":
            await self.ma_client.play_media(player_id, to_ma_uri(str(param)), option="add")
        elif cmd == "insert":
            await self.ma_client.play_media(player_id, to_ma_uri(str(param)), option="next")

    async def get_queue_data(self, zone_id: int, start: int, limit: int) -> Dict[str, Any]:
        player_id = self.zone_to_player.get(zone_id)
        items: List[Dict[str, Any]] = []
        q_meta = self.ma_queues.get(player_id or "", {})
        if player_id:
            raw_items = await self.ma_client.get_queue_items(player_id, limit=limit, offset=start)
            for idx, item in enumerate(raw_items):
                media = item.get("media_item") or {}
                uri = item.get("uri") or media.get("uri") or ""
                is_radio = "radio" in str(media.get("media_type", "")).lower() or "radio" in uri.lower()
                title = media.get("name") or item.get("name") or "Track"
                uid = str(item.get("queue_item_id") or (start + idx))
                entry: Dict[str, Any] = {
                    "unique_id": uid,
                    "id": uid,
                    "qindex": start + idx,
                    "title": title,
                    "artist": (media.get("artists", [{}])[0].get("name") if media.get("artists") else ""),
                    "album": (media.get("album", {}).get("name") if isinstance(media.get("album"), dict) else ""),
                    "duration": int(item.get("duration") or 0),
                    "coverurl": self._resolve_image_url(item) or self._resolve_image_url(media),
                    "audiotype": 1 if is_radio else 0,
                    "audiopath": uri if is_radio else to_loxone_library_audiopath(uri or f"library://track/{uid}"),
                }
                if is_radio:
                    entry["station"] = title
                items.append(entry)
        return {
            "id": str(zone_id),
            "items": items,
            "shuffle": bool(q_meta.get("shuffle_enabled", False)),
            "start": start,
            "totalitems": max(int(q_meta.get("items") or 0), start + len(items)),
        }

    # --- Library & Radio Formatting Helpers ---

    def _fmt_track(self, t: Dict[str, Any], idx: int = 1) -> Dict[str, Any]:
        tid = str(t.get("item_id") or idx)
        artists = t.get("artists") or []
        artist_name = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name"))
        alb = t.get("album")
        album_name = alb.get("name", "") if isinstance(alb, dict) else ""
        cov = self._resolve_image_url(t)
        return {
            "id": tid,
            "name": t.get("name") or "Track",
            "title": t.get("name") or "Track",
            "artist": artist_name,
            "album": album_name,
            "duration": int(t.get("duration") or 0),
            "audiopath": t.get("uri") or f"library://track/{tid}",
            "coverurl": cov,
            "type": 2,
        }

    async def get_radios(self) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_radios()
        out = []
        for idx, r in enumerate(raw):
            rid = str(r.get("item_id") or (idx + 1))
            cov = self._resolve_image_url(r)
            out.append({
                "id": rid,
                "name": r.get("name") or "Radio",
                "station": r.get("name") or "Radio",
                "coverurl": cov,
                "audiopath": r.get("uri") or f"library://radio/{rid}",
                "favorite": bool(r.get("favorite", False)),
                "type": 2,
            })
        out.sort(key=lambda x: (not x["favorite"], x["name"].lower()))
        return out

    async def get_playlists(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_playlists(limit=limit, offset=offset)
        return [
            {
                "id": str(p.get("item_id") or (i + 1)),
                "name": p.get("name") or "Playlist",
                "totalitems": int(p.get("item_count") or 0),
                "coverurl": self._resolve_image_url(p),
                "audiopath": p.get("uri") or f"library://playlist/{p.get('item_id', i + 1)}",
            }
            for i, p in enumerate(raw)
        ]

    async def get_albums(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_albums(limit=limit, offset=offset)
        out = []
        for i, a in enumerate(raw):
            artists = a.get("artists") or []
            artist_name = artists[0].get("name", "") if artists and isinstance(artists[0], dict) else ""
            out.append({
                "id": str(a.get("item_id") or (i + 1)),
                "name": a.get("name") or "Album",
                "artist": artist_name,
                "coverurl": self._resolve_image_url(a),
                "audiopath": a.get("uri") or f"library://album/{a.get('item_id', i + 1)}",
            })
        return out

    async def get_artists(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_artists(limit=limit, offset=offset)
        return [
            {
                "id": str(ar.get("item_id") or (i + 1)),
                "name": ar.get("name") or "Künstler",
                "coverurl": self._resolve_image_url(ar),
                "audiopath": ar.get("uri") or f"library://artist/{ar.get('item_id', i + 1)}",
            }
            for i, ar in enumerate(raw)
        ]

    async def get_tracks(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_tracks(limit=limit, offset=offset)
        return [self._fmt_track(t, i + 1) for i, t in enumerate(raw)]

    async def get_album_tracks(self, album_id: str) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_album_tracks(album_id)
        return [self._fmt_track(t, i + 1) for i, t in enumerate(raw)]

    async def get_artist_albums(self, artist_id: str) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_artist_albums(artist_id)
        return [
            {
                "id": str(a.get("item_id") or (i + 1)),
                "name": a.get("name") or "Album",
                "coverurl": self._resolve_image_url(a),
                "audiopath": a.get("uri") or f"library://album/{a.get('item_id', i + 1)}",
            }
            for i, a in enumerate(raw)
        ]

    async def get_artist_tracks(self, artist_id: str) -> List[Dict[str, Any]]:
        raw = await self.ma_client.get_artist_tracks(artist_id)
        return [self._fmt_track(t, i + 1) for i, t in enumerate(raw)]

    async def get_playlist_tracks(self, playlist_id: str) -> List[Dict[str, Any]]:
        if playlist_id in ("favorites", "favorite"):
            raw = await self.ma_client.get_tracks(limit=200, offset=0, favorite=True)
            return [self._fmt_track(t, i + 1) for i, t in enumerate(raw)]
        raw = await self.ma_client.get_playlist_tracks(playlist_id)
        return [self._fmt_track(t, i + 1) for i, t in enumerate(raw)]

    async def search_library(self, query: str, limit: int = 20) -> Dict[str, List[Dict[str, Any]]]:
        raw = await self.ma_client.search(query, limit=limit)
        return {
            "tracks": [self._fmt_track(t, i + 1) for i, t in enumerate(raw.get("tracks") or [])],
            "albums": [
                {
                    "id": str(a.get("item_id") or (i + 1)),
                    "name": a.get("name") or "Album",
                    "coverurl": self._resolve_image_url(a),
                    "audiopath": a.get("uri") or f"library://album/{a.get('item_id', i + 1)}",
                }
                for i, a in enumerate(raw.get("albums") or [])
            ],
            "artists": [
                {
                    "id": str(ar.get("item_id") or (i + 1)),
                    "name": ar.get("name") or "Künstler",
                    "coverurl": self._resolve_image_url(ar),
                    "audiopath": ar.get("uri") or f"library://artist/{ar.get('item_id', i + 1)}",
                }
                for i, ar in enumerate(raw.get("artists") or [])
            ],
            "playlists": [
                {
                    "id": str(p.get("item_id") or (i + 1)),
                    "name": p.get("name") or "Playlist",
                    "coverurl": self._resolve_image_url(p),
                    "audiopath": p.get("uri") or f"library://playlist/{p.get('item_id', i + 1)}",
                }
                for i, p in enumerate(raw.get("playlists") or [])
            ],
            "radios": [
                {
                    "id": str(r.get("item_id") or (i + 1)),
                    "name": r.get("name") or "Radio",
                    "coverurl": self._resolve_image_url(r),
                    "audiopath": r.get("uri") or f"library://radio/{r.get('item_id', i + 1)}",
                }
                for i, r in enumerate(raw.get("radio") or [])
            ],
        }

    async def play_tts(self, zone_ids: List[int], text: str, lang: Optional[str], volume: Optional[int]) -> None:
        for zid in zone_ids:
            pid = self.zone_to_player.get(zid)
            if not pid:
                continue
            tts_uri = f"tts://{lang + '/' if lang else ''}{text}"
            try:
                await self.ma_client.play_media(pid, tts_uri)
            except Exception as exc:
                logger.warning("TTS playback error for zone %d: %s", zid, exc)

    async def play_alert(self, zone_ids: List[int], alert_type: str, volume: Optional[int]) -> None:
        for zid in zone_ids:
            pid = self.zone_to_player.get(zid)
            if not pid:
                continue
            logger.info("Triggering alert '%s' on zone %d", alert_type, zid)
