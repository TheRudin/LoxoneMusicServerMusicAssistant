"""Music Assistant Native Plugin Provider for Loxone AudioServer Emulation."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from .config import ServerConfig
from .crypto import LoxoneCrypto
from .discovery import LoxoneDiscoveryService
from .handlers.alert_handlers import AlertHandlers
from .handlers.config_handlers import ConfigHandlers
from .handlers.favorite_handlers import (
    FavoriteHandlers,
    RoomFavoritesStore,
    to_loxone_library_audiopath,
    to_ma_uri,
)
from .handlers.group_handlers import GroupHandlers
from .handlers.queue_handlers import QueueHandlers
from .handlers.secure_handlers import SecureHandlers
from .handlers.zone_handlers import ZoneHandlers
from .router import LoxoneRouter
from .server import LoxoneServer
from .websocket import LoxoneWebSocketNotifier, LoxoneZoneState

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.event import MassEvent
    from music_assistant_models.provider import ProviderManifest
    from music_assistant.mass import MusicAssistant

try:
    from music_assistant.models.plugin import PluginProvider
    from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
    from music_assistant_models.enums import (
        ConfigEntryType,
        MediaType,
        PlayerType,
        QueueOption,
        RepeatMode,
    )
except ImportError:
    # Standalone / unit-test fallback when running outside Music Assistant
    class PluginProvider:  # type: ignore[no-redef]
        def __init__(self, mass: Any, manifest: Any, config: Any) -> None:
            self.mass = mass
            self.manifest = manifest
            self.config = config

        def get_config_value(self, key: str, default: Any = None) -> Any:
            if hasattr(self.config, "get_value"):
                return self.config.get_value(key)
            return default

    class ConfigEntry:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    class ConfigValueOption:  # type: ignore[no-redef]
        def __init__(self, title: str = "", value: Any = None, **kwargs: Any) -> None:
            self.title = title
            self.value = value
            self.__dict__.update(kwargs)

    class ConfigEntryType:  # type: ignore[no-redef]
        STRING = "string"
        INTEGER = "integer"
        BOOLEAN = "boolean"

    class PlayerType:  # type: ignore[no-redef]
        PLAYER = "player"
        GROUP = "group"
        STEREO_PAIR = "stereo_pair"
        PROTOCOL = "protocol"

    class QueueOption:  # type: ignore[no-redef]
        PLAY = "play"
        REPLACE = "replace"
        NEXT = "next"
        ADD = "add"

    class RepeatMode:  # type: ignore[no-redef]
        OFF = "off"
        ONE = "one"
        ALL = "all"

    class MediaType:  # type: ignore[no-redef]
        TRACK = "track"
        ALBUM = "album"
        ARTIST = "artist"
        PLAYLIST = "playlist"
        RADIO = "radio"
        AUDIOBOOK = "audiobook"
        PODCAST = "podcast"


LOGGER = logging.getLogger("music_assistant.providers.loxone")

CONF_SERVER_NAME = "server_name"
CONF_LISTEN_IP = "listen_ip"
CONF_APP_PORT = "app_http_port"
CONF_MS_PORT = "ms_http_port"
CONF_UDP_PORT = "udp_discovery_port"
CONF_MAC_ADDRESS = "mac_address"
CONF_MINISERVER_SERIAL = "miniserver_serial"
CONF_MINISERVER_IP = "miniserver_ip"

MAX_CONFIGURABLE_ZONES = 12


async def _maybe_await(value: Any) -> Any:
    """Awaits coroutines, collects async iterables, and passes sync values through."""
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    if hasattr(value, "__aiter__"):
        return [it async for it in value]
    return value


def _player_type_str(player: Any) -> str:
    raw = getattr(player, "type", "")
    if hasattr(raw, "value"):
        return str(raw.value).lower()
    return str(raw).lower().split(".")[-1]


def _is_protocol_player(player: Any) -> bool:
    return _player_type_str(player) == "protocol"


def _is_group_player(player: Any) -> bool:
    ptype = _player_type_str(player)
    if ptype == "group":
        return True
    pid = str(getattr(player, "player_id", "") or "")
    if pid.startswith(("syncgroup_", "ugp_")):
        return True
    members = getattr(player, "group_members", None)
    return bool(members and len(members) > 0 and getattr(player, "synced_to", None) is None)


def _player_display_name(player: Any, fallback: str = "") -> str:
    return str(getattr(player, "display_name", None) or getattr(player, "name", None) or fallback)


def _collect_mappable_players(mass: Any) -> List[Any]:
    """Collects visible, enabled Music Assistant players AND Speaker Groups (excluding internal protocols)."""
    raw_players: List[Any] = []
    if hasattr(mass, "players") and mass.players is not None:
        players_ctrl = mass.players
        if hasattr(players_ctrl, "all_players") and callable(players_ctrl.all_players):
            try:
                res = players_ctrl.all_players(return_unavailable=True, return_disabled=False)
                if isinstance(res, (list, tuple)):
                    raw_players = list(res)
            except TypeError:
                try:
                    res = players_ctrl.all_players()
                    if isinstance(res, (list, tuple)):
                        raw_players = list(res)
                except Exception:
                    pass
            except Exception as exc:
                LOGGER.debug("all_players() failed: %s", exc)

        if not raw_players and hasattr(players_ctrl, "all") and isinstance(players_ctrl.all, (list, tuple)):
            raw_players = list(players_ctrl.all)
        elif not raw_players and hasattr(players_ctrl, "_players") and isinstance(players_ctrl._players, dict):
            raw_players = list(players_ctrl._players.values())
        elif not raw_players:
            try:
                raw_players = list(players_ctrl)
            except Exception:
                raw_players = []

    mappable: List[Any] = []
    seen_ids: set[str] = set()
    for p in raw_players:
        pid = getattr(p, "player_id", None)
        if not pid:
            continue
        pid_str = str(pid)
        if pid_str in seen_ids:
            continue
        if _is_protocol_player(p):
            continue
        if not _is_group_player(p) and getattr(p, "hide_in_ui", False) is True:
            continue
        if getattr(p, "enabled", True) is False:
            continue
        seen_ids.add(pid_str)
        mappable.append(p)

    # Sort: Speaker Groups first, then Stereo Pairs, then individual Players (alphabetically within each)
    def _sort_key(p: Any) -> Tuple[int, str]:
        ptype = _player_type_str(p)
        rank = 0 if _is_group_player(p) else (1 if ptype == "stereo_pair" else 2)
        return (rank, _player_display_name(p, str(getattr(p, "player_id", ""))).lower())

    mappable.sort(key=_sort_key)
    return mappable


def _build_player_options(mass: Any) -> tuple[ConfigValueOption, ...]:
    """Builds Music Assistant UI dropdown options clearly distinguishing Speaker Groups and Players."""
    options: List[ConfigValueOption] = [
        ConfigValueOption(title="Deaktiviert (Keine Zone)", value="disabled"),
        ConfigValueOption(title="Automatisch (Nächster freier Player / Gruppe)", value="auto"),
    ]
    for p in _collect_mappable_players(mass):
        pid = str(getattr(p, "player_id"))
        name = _player_display_name(p, pid)
        ptype = _player_type_str(p)
        if _is_group_player(p):
            members = getattr(p, "group_members", None) or getattr(p, "static_group_members", None) or []
            suffix = f" - {len(members)} Lautsprecher" if members else ""
            title = f"[Speaker Group] {name}{suffix} ({pid})"
        elif ptype == "stereo_pair":
            title = f"[Stereo-Paar] {name} ({pid})"
        else:
            title = f"{name} ({pid})"
        options.append(ConfigValueOption(title=title, value=pid))
    return tuple(options)


def _build_config_entries(mass: Any, defaults: Optional[ServerConfig] = None) -> tuple[Any, ...]:
    """Builds the provider ConfigEntry tuple for both module-level and instance config flows."""
    cfg = defaults or ServerConfig()
    player_options = _build_player_options(mass)

    entries: List[Any] = [
        ConfigEntry(
            key=CONF_SERVER_NAME,
            type=ConfigEntryType.STRING,
            default_value=cfg.server_name,
            label="Server Name",
            description="Name des emulierten Loxone AudioServers in Loxone Config & App",
            required=False,
        ),
        ConfigEntry(
            key=CONF_LISTEN_IP,
            type=ConfigEntryType.STRING,
            default_value=cfg.host,
            label="Bind IP Address",
            description="Netzwerk-Interface (0.0.0.0 für alle Interfaces)",
            required=False,
            advanced=True,
        ),
        ConfigEntry(
            key=CONF_APP_PORT,
            type=ConfigEntryType.INTEGER,
            default_value=cfg.app_port,
            label="Loxone App TCP Port",
            description="Port für Loxone App HTTP & WebSocket (Standard: 7091)",
            required=False,
            advanced=True,
        ),
        ConfigEntry(
            key=CONF_MS_PORT,
            type=ConfigEntryType.INTEGER,
            default_value=cfg.ms_port,
            label="Loxone Miniserver TCP Port",
            description="Port für Loxone Miniserver HTTP & WebSocket (Standard: 7095)",
            required=False,
            advanced=True,
        ),
        ConfigEntry(
            key=CONF_UDP_PORT,
            type=ConfigEntryType.INTEGER,
            default_value=cfg.discovery_port,
            label="Discovery UDP Port",
            description="Port für Loxone UDP-Erkennung (Standard: 7070)",
            required=False,
            advanced=True,
        ),
        ConfigEntry(
            key=CONF_MAC_ADDRESS,
            type=ConfigEntryType.STRING,
            default_value=cfg.mac_address,
            label="MAC Address",
            description="Feste MAC-Adresse des AudioServers für Loxone Pairing",
            required=False,
            advanced=True,
        ),
        ConfigEntry(
            key=CONF_MINISERVER_SERIAL,
            type=ConfigEntryType.STRING,
            default_value=cfg.master_serial,
            label="Miniserver Serial",
            description="Seriennummer des gekoppelten Miniservers (wird automatisch erkannt)",
            required=False,
            advanced=True,
        ),
        ConfigEntry(
            key=CONF_MINISERVER_IP,
            type=ConfigEntryType.STRING,
            default_value=cfg.miniserver_ip,
            label="Miniserver IP Address",
            description="IP-Adresse des Loxone Miniservers (wird bei Pairing automatisch übernommen)",
            required=False,
        ),
    ]

    for zid in range(1, MAX_CONFIGURABLE_ZONES + 1):
        if zid <= 4:
            label = f"Zone {zid} (AudioServer Ausgang {zid})"
            default_val = "auto"
        else:
            ext_num = (zid - 5) // 2 + 1
            out_num = (zid - 5) % 2 + 1
            label = f"Zone {zid} (Stereo Extension {ext_num} Ausg. {out_num})"
            default_val = "disabled"

        entries.append(
            ConfigEntry(
                key=f"zone_{zid}_player",
                type=ConfigEntryType.STRING,
                default_value=default_val,
                options=player_options,
                label=label,
                description=f"Music Assistant Speaker Group oder Player für Loxone Zone {zid}",
                required=False,
                category="Zone Mapping",
            )
        )
        entries.append(
            ConfigEntry(
                key=f"zone_{zid}_loxone_id",
                type=ConfigEntryType.STRING,
                label=f"{label} – Loxone Player-ID",
                description="Optionale Player-ID aus Loxone. Leer lassen für die automatische Slot-Zuordnung.",
                required=False,
                category="Zone Mapping",
            )
        )

    return tuple(entries)


async def get_config_entries(
    mass: Any,
    instance_id: Optional[str] = None,
    action: Optional[str] = None,
    values: Optional[Dict[str, Any]] = None,
) -> tuple[Any, ...]:
    """Module-level config entry hook invoked by Music Assistant 2.x config flow."""
    return _build_config_entries(mass)


async def setup(
    mass: Any,
    manifest: Any,
    config: Any,
) -> Any:
    """Initialize provider instance with given configuration."""
    return LoxonePlugin(mass, manifest, config)


class LoxonePlugin(PluginProvider):
    """Loxone AudioServer plugin provider for Music Assistant."""

    def __init__(
        self,
        mass: Any,
        manifest: Any,
        config: Any,
    ) -> None:
        super().__init__(mass, manifest, config)
        self.server_config = ServerConfig()
        self.crypto = LoxoneCrypto()
        self.router = LoxoneRouter()

        self.zone_to_player: Dict[int, str] = {}
        self.player_to_zone: Dict[str, int] = {}
        self.zone_states: Dict[int, LoxoneZoneState] = {}
        self._recent_by_zone: Dict[int, List[Dict[str, Any]]] = {}
        self._radio_catalog: Dict[str, Dict[str, Any]] = {}

        self.notifier = LoxoneWebSocketNotifier(
            self.server_config,
            get_all_states=lambda: list(self.zone_states.values()),
            router=self.router,
        )
        self.discovery = LoxoneDiscoveryService(self.server_config)
        self.server = LoxoneServer(self.server_config, self.router, self.notifier)
        self._unsub: Optional[Any] = None

    async def get_config_entries(self) -> tuple[Any, ...]:
        """Return Config entries to configure this provider in Music Assistant UI."""
        return _build_config_entries(self.mass, self.server_config)

    def _get_val(self, key: str) -> Any:
        val = None
        if hasattr(self, "get_config_value"):
            try:
                val = self.get_config_value(key)
            except Exception:
                pass
        if val is None and hasattr(self, "config") and hasattr(self.config, "get_value"):
            try:
                val = self.config.get_value(key)
            except Exception:
                pass
        if isinstance(val, (str, int, float, bool)):
            return val
        return None

    async def loaded_in_mass(self) -> None:
        """Called when Music Assistant starts the provider."""
        LOGGER.info("Starting Loxone AudioServer provider in Music Assistant...")

        if hasattr(self.mass, "storage_path") and self.mass.storage_path:
            self.server_config.data_dir = Path(self.mass.storage_path) / "loxone"

        if sname := self._get_val(CONF_SERVER_NAME):
            self.server_config.server_name = str(sname)
        if lip := self._get_val(CONF_LISTEN_IP):
            self.server_config.host = str(lip)
        if aport := self._get_val(CONF_APP_PORT):
            self.server_config.app_port = int(aport)
        if mport := self._get_val(CONF_MS_PORT):
            self.server_config.ms_port = int(mport)
        if uport := self._get_val(CONF_UDP_PORT):
            self.server_config.discovery_port = int(uport)
        if mac := self._get_val(CONF_MAC_ADDRESS):
            self.server_config.mac_address = str(mac).strip()
        if mserial := self._get_val(CONF_MINISERVER_SERIAL):
            self.server_config.master_serial = str(mserial).replace(":", "").replace("-", "").strip().upper()
        if ms_ip := self._get_val(CONF_MINISERVER_IP):
            self.server_config.miniserver_ip = str(ms_ip).strip()

        self._register_routes()
        self._sync_zones_from_mass()

        if hasattr(self.mass, "subscribe"):
            self._unsub = self.mass.subscribe(self._on_mass_event)

        try:
            await self.discovery.start()
        except Exception as exc:
            LOGGER.error("Failed to start Loxone discovery service: %s", exc)

        try:
            await self.server.start()
        except Exception as exc:
            LOGGER.error("Failed to start Loxone server: %s", exc)

        LOGGER.info(
            "Loxone AudioServer running inside Music Assistant on %s (UDP %d, App TCP %d, MS TCP %d, %d zones mapped)",
            self.server_config.host,
            self.server_config.discovery_port,
            self.server_config.app_port,
            self.server_config.ms_port,
            len(self.zone_to_player),
        )

        if self.server_config.uuid and self.server_config.miniserver_ip:
            asyncio.create_task(self.cfg.notify_miniserver_startup())

    async def unload(self, is_removed: bool = False) -> None:
        """Called when Music Assistant stops or removes the provider."""
        if callable(self._unsub):
            self._unsub()
            self._unsub = None

        await self.server.stop()
        await self.discovery.stop()
        LOGGER.info("Loxone AudioServer provider stopped")

    # ------------------------------------------------------------------
    # Player / Speaker Group Helpers & Zone Mapping
    # ------------------------------------------------------------------

    def _get_player(self, player_id: str) -> Any:
        if not hasattr(self.mass, "players") or self.mass.players is None:
            return None
        if hasattr(self.mass.players, "get_player"):
            try:
                p = self.mass.players.get_player(player_id)
                if p is not None:
                    return p
            except Exception:
                pass
        if hasattr(self.mass.players, "get"):
            try:
                p = self.mass.players.get(player_id)
                if p is not None:
                    return p
            except Exception:
                pass
        for p in _collect_mappable_players(self.mass):
            if str(getattr(p, "player_id", "")) == player_id:
                return p
        return None

    def _get_active_queue(self, player_id: str) -> Any:
        if not hasattr(self.mass, "player_queues") or self.mass.player_queues is None:
            return None
        pq = self.mass.player_queues
        for method in ("get_active_queue", "get_player_active_queue", "get_queue", "get"):
            fn = getattr(pq, method, None)
            if callable(fn):
                try:
                    q = fn(player_id)
                    if q is not None:
                        return q
                except Exception:
                    continue
        return None

    def _resolve_queue_id(self, player_id: str) -> str:
        q = self._get_active_queue(player_id)
        if q is not None:
            qid = getattr(q, "queue_id", None)
            if isinstance(qid, str) and qid:
                return qid
        return player_id

    def _read_player_volume(self, player: Any, fallback: int = 30) -> int:
        if player is None:
            return fallback
        if _is_group_player(player):
            gvol = getattr(player, "group_volume", None)
            if gvol is not None:
                return max(0, min(100, int(gvol)))
        vol = getattr(player, "volume_level", None)
        if vol is not None:
            return max(0, min(100, int(vol)))
        gvol = getattr(player, "group_volume", None)
        if gvol is not None:
            return max(0, min(100, int(gvol)))
        return fallback

    def _get_item_cover_url(self, item: Any, size: int = 512) -> str:
        """Resolves a reachable HTTP cover URL using Music Assistant's native metadata image proxy.

        Note: Music Assistant 2.10's /imageproxy strictly allows only sizes
        {0, 80, 160, 256, 512, 1024} (size=500 returns HTTP 400 Bad Request).
        """
        if item is None:
            return ""

        img_obj = getattr(item, "image", None)
        if img_obj is None and hasattr(item, "metadata") and getattr(item.metadata, "images", None):
            imgs = item.metadata.images
            if isinstance(imgs, (list, tuple)) and imgs:
                img_obj = imgs[0]
        if img_obj is None and hasattr(item, "album") and item.album is not None:
            img_obj = getattr(item.album, "image", None)

        if img_obj is not None:
            # Prefer Music Assistant's official metadata.get_image_url(img, size=..., prefer_proxy=True)
            if hasattr(self.mass, "metadata") and hasattr(self.mass.metadata, "get_image_url"):
                try:
                    url = self.mass.metadata.get_image_url(img_obj, size=size, prefer_proxy=True)
                    if isinstance(url, str) and url.startswith(("http://", "https://")):
                        return url
                except TypeError:
                    try:
                        url = self.mass.metadata.get_image_url(img_obj)
                        if isinstance(url, str) and url.startswith(("http://", "https://")):
                            return url
                    except Exception:
                        pass
                except Exception:
                    pass

            if isinstance(img_obj, str):
                if img_obj.startswith(("http://", "https://")):
                    return img_obj
            else:
                path = getattr(img_obj, "path", None) or getattr(img_obj, "url", None)
                if isinstance(path, str) and path.startswith(("http://", "https://")):
                    return path

        return ""

    def _project_zone_state(self, zid: int, pid: str, player: Any = None, queue: Any = None) -> LoxoneZoneState:
        """Projects Music Assistant Player/Group + PlayerQueue into a strict LoxoneZoneState."""
        player = player or self._get_player(pid)
        queue = queue or self._get_active_queue(pid)
        existing = self.zone_states.get(zid)

        name = (
            self.server_config.loxone_player_names.get(zid)
            or (existing.name if existing and existing.name else "")
            or _player_display_name(player, f"Zone {zid}")
        )

        vol = self._read_player_volume(player, existing.volume if existing else 30)

        # In Loxone's AudioServer protocol, `power` is the amplifier/zone availability state
        # ("on" | "off" | "offline") while `mode` ("play" | "pause" | "stop") is playback state.
        # Sending power="off" causes Loxone App 17.3 to block the zone with "Geräte sind offline"
        # (matching sonn-audio/core buildInitialState: power='on', clientState='on').
        power = "on"

        pb_raw = str(getattr(player, "playback_state", "idle") if player is not None else "idle").lower()
        if "play" in pb_raw:
            mode = "play"
        elif "pause" in pb_raw:
            mode = "pause"
        else:
            mode = "stop"

        title = existing.title if existing else ""
        artist = existing.artist if existing else ""
        album = existing.album if existing else ""
        station = existing.station if existing else ""
        coverurl = existing.coverurl if existing else ""
        audiopath = existing.audiopath if existing else ""
        audiotype = existing.audiotype if existing else 0
        duration = existing.duration if existing else 0
        elapsed = existing.time if existing else 0
        qindex = existing.qindex if existing else 0
        plrepeat = existing.plrepeat if existing else 0
        plshuffle = existing.plshuffle if existing else 0

        if queue is not None:
            q_state = str(getattr(queue, "state", "")).lower()
            if "play" in q_state:
                mode = "play"
                power = "on"
            elif "pause" in q_state and mode != "play":
                mode = "pause"

            rep_raw = str(getattr(queue, "repeat_mode", "off")).lower()
            plrepeat = 3 if rep_raw.endswith("one") else (1 if rep_raw.endswith("all") else 0)
            plshuffle = 1 if getattr(queue, "shuffle_enabled", False) else 0
            if getattr(queue, "current_index", None) is not None:
                qindex = int(queue.current_index)
            if getattr(queue, "elapsed_time", None) is not None:
                elapsed = int(queue.elapsed_time)

            cur = getattr(queue, "current_item", None)
            if cur is not None:
                media_item = getattr(cur, "media_item", None)
                streamdetails = getattr(cur, "streamdetails", None)
                uri = getattr(cur, "uri", None) or getattr(media_item, "uri", None) or ""
                is_radio = (
                    "radio" in str(getattr(media_item, "media_type", "")).lower()
                    or "radio" in uri.lower()
                )

                if is_radio:
                    audiotype = 1  # Radio
                    audiopath = uri
                    station_name = getattr(media_item, "name", None) or getattr(cur, "name", "") or ""
                    stream_title = getattr(streamdetails, "stream_title", None) if streamdetails else None
                    station = station_name
                    title = str(stream_title) if stream_title else station_name
                    artist = station_name if stream_title else ""
                    album = ""
                    duration = 0
                else:
                    audiotype = 0  # File / Library
                    audiopath = to_loxone_library_audiopath(uri)
                    station = ""
                    title = getattr(media_item, "name", None) or getattr(cur, "name", "") or ""
                    artist = self._extract_artist_name(media_item)
                    album = self._extract_album_name(media_item)
                    duration = int(getattr(cur, "duration", None) or getattr(media_item, "duration", 0) or 0)

                cov = self._get_item_cover_url(cur) or self._get_item_cover_url(media_item)
                if cov:
                    coverurl = cov
            elif mode == "stop":
                title = name
                artist = ""
                album = ""
                station = ""
                duration = 0
                elapsed = 0

        state = LoxoneZoneState(
            playerid=zid,
            name=name,
            power=power,
            mode=mode,
            clientState="on",
            time=max(0, int(elapsed)),
            duration=max(0, int(duration)),
            volume=vol,
            title=title,
            artist=artist,
            album=album,
            station=station,
            sourceName="Music Assistant" if mode == "play" else "",
            coverurl=coverurl,
            audiopath=audiopath,
            audiotype=audiotype,
            type=2,
            plrepeat=plrepeat,
            plshuffle=plshuffle,
            equalizerSettings=existing.equalizerSettings if existing else "0,0,0,0,0,0,0,0,0,0",
            syncedzones=existing.syncedzones if existing else [],
            mastervolume=existing.mastervolume if existing else 0,
            qindex=qindex,
        )
        return state

    def _sync_zones_from_mass(self) -> None:
        """Maps Music Assistant Speaker Groups and Players to Loxone zones respecting plugin config."""
        mappable = _collect_mappable_players(self.mass)
        player_map: Dict[str, Any] = {str(getattr(p, "player_id")): p for p in mappable}

        new_zone_to_player: Dict[int, str] = {}
        new_player_to_zone: Dict[str, int] = {}
        assigned_pids: set[str] = set()
        slot_map = self.server_config.slot_to_loxone_id

        # Reserve pinned IDs before resolving slots so positional mappings cannot
        # overwrite a pin after the Miniserver changes its player list.
        pinned_ids: set[int] = set()
        zone_ids_by_slot: Dict[int, Optional[int]] = {}
        for slot_idx in range(1, MAX_CONFIGURABLE_ZONES + 1):
            configured_id = self._get_val(f"zone_{slot_idx}_loxone_id")
            value = str(configured_id).strip() if configured_id is not None else ""
            if not value:
                continue
            zone_ids_by_slot[slot_idx] = None
            if not value.isdecimal() or int(value) == 0:
                LOGGER.warning("Invalid Loxone Player-ID for slot %d: %r", slot_idx, value)
                continue
            lox_zid = int(value)
            if lox_zid in pinned_ids:
                LOGGER.warning("Ignoring duplicate Loxone Player-ID %d in slot %d", lox_zid, slot_idx)
                continue
            pinned_ids.add(lox_zid)
            zone_ids_by_slot[slot_idx] = lox_zid

        for slot_idx in range(1, MAX_CONFIGURABLE_ZONES + 1):
            if slot_idx not in zone_ids_by_slot:
                lox_zid = slot_map.get(slot_idx, slot_idx)
                zone_ids_by_slot[slot_idx] = None if lox_zid in pinned_ids else lox_zid

        # Step 1: Explicitly mapped zones (Speaker Groups or Players)
        for slot_idx, lox_zid in sorted(zone_ids_by_slot.items()):
            if lox_zid is None:
                continue
            cfg_val = self._get_val(f"zone_{slot_idx}_player")
            if cfg_val and str(cfg_val).strip().lower() not in ("auto", "disabled", "none", ""):
                cfg_pid = str(cfg_val).strip()
                target = player_map.get(cfg_pid) or self._get_player(cfg_pid)
                if target is not None:
                    player_map[cfg_pid] = target
                    new_zone_to_player[lox_zid] = cfg_pid
                    new_player_to_zone[cfg_pid] = lox_zid
                    assigned_pids.add(cfg_pid)
                    LOGGER.info(
                        "Configured Output Slot %d (Loxone Player-ID %d) -> %s '%s' (%s)",
                        slot_idx,
                        lox_zid,
                        "Speaker Group" if _is_group_player(target) else "Player",
                        _player_display_name(target, cfg_pid),
                        cfg_pid,
                    )
                else:
                    LOGGER.warning("Configured player/group '%s' for Zone %d not found in Music Assistant", cfg_pid, slot_idx)

        # Step 2: Auto-assignment only for slots set to "auto" (default for slots 1..4)
        remaining_players = [p for p in mappable if str(getattr(p, "player_id")) not in assigned_pids]
        rem_idx = 0
        for slot_idx, lox_zid in sorted(zone_ids_by_slot.items()):
            if lox_zid is None or lox_zid in new_zone_to_player:
                continue
            cfg_val = self._get_val(f"zone_{slot_idx}_player")
            default_mode = "auto" if slot_idx <= 4 else "disabled"
            effective = str(cfg_val).strip().lower() if cfg_val not in (None, "") else default_mode
            if effective != "auto":
                continue
            if rem_idx < len(remaining_players):
                p = remaining_players[rem_idx]
                pid = str(getattr(p, "player_id"))
                new_zone_to_player[lox_zid] = pid
                new_player_to_zone[pid] = lox_zid
                assigned_pids.add(pid)
                rem_idx += 1
                LOGGER.info(
                    "Auto-assigned Output Slot %d (Loxone Player-ID %d) -> %s '%s' (%s)",
                    slot_idx,
                    lox_zid,
                    "Speaker Group" if _is_group_player(p) else "Player",
                    _player_display_name(p, pid),
                    pid,
                )

        self.zone_to_player = new_zone_to_player
        self.player_to_zone = new_player_to_zone

        # Remove stale zones that are no longer mapped
        for old_zid in list(self.zone_states.keys()):
            if old_zid not in self.zone_to_player:
                self.zone_states.pop(old_zid, None)

        for zid, pid in self.zone_to_player.items():
            state = self._project_zone_state(zid, pid, player=player_map.get(pid))
            self.zone_states[zid] = state
            if self.notifier:
                self.notifier.notify_zone_state_changed(state)

        LOGGER.info("Mapped %d Music Assistant zones to Loxone AudioServer", len(self.zone_to_player))

    def _on_mass_event(self, event: Any) -> None:
        """Receives real-time internal Music Assistant events and pushes Loxone WS updates."""
        event_type = str(getattr(event, "event", "")).lower().split(".")[-1]
        obj_id = str(getattr(event, "object_id", "") or "")
        data = getattr(event, "data", None)

        if event_type in ("player_added", "player_removed"):
            self._sync_zones_from_mass()
            return

        if event_type == "player_updated" and obj_id in self.player_to_zone:
            zid = self.player_to_zone[obj_id]
            state = self._project_zone_state(zid, obj_id, player=data)
            self.zone_states[zid] = state
            self.notifier.notify_zone_state_changed(state)
            return

        if event_type in ("queue_updated", "queue_items_updated", "queue_time_updated"):
            # Match either by queue_id == player_id or via active_queue
            zid = self.player_to_zone.get(obj_id)
            if zid is None:
                for candidate_zid, candidate_pid in self.zone_to_player.items():
                    if self._resolve_queue_id(candidate_pid) == obj_id:
                        zid = candidate_zid
                        break
            if zid is None:
                return

            pid = self.zone_to_player[zid]
            queue_obj = data if event_type != "queue_time_updated" else self._get_active_queue(pid)
            state = self._project_zone_state(zid, pid, queue=queue_obj)
            if event_type == "queue_time_updated" and isinstance(data, (int, float)):
                state.time = max(0, int(data))
            self.zone_states[zid] = state
            self.notifier.notify_zone_state_changed(state)

            if event_type in ("queue_updated", "queue_items_updated") and queue_obj is not None:
                items_count = getattr(queue_obj, "items", 0)
                if isinstance(items_count, int):
                    self.notifier.notify_queue_updated(zid, items_count)
                if state.mode == "play" and state.audiopath and state.title:
                    self._record_recent(zid, state)

    def _record_recent(self, zid: int, state: LoxoneZoneState) -> None:
        recents = self._recent_by_zone.setdefault(zid, [])
        if recents and recents[0].get("audiopath") == state.audiopath:
            return
        entry = {
            "audiopath": state.audiopath,
            "coverurl": state.coverurl,
            "title": state.title or state.station or state.name,
            "artist": state.artist,
            "album": state.album,
            "service": "custom_stream" if state.audiotype == 1 else "library",
            "type": 2,
        }
        recents.insert(0, entry)
        if len(recents) > 30:
            del recents[30:]
        self.notifier.notify_recently_played_changed(zid)

    # ------------------------------------------------------------------
    # Route Registration & Music Assistant Integration Callbacks
    # ------------------------------------------------------------------

    def _register_routes(self) -> None:
        """Registers all Loxone AudioServer v17 HTTP/WebSocket command routes."""
        self.secure = SecureHandlers(self.server_config.clean_master_serial, config=self.server_config)

        def on_player_name_updated(zone_id: int, name: str) -> None:
            if zone_id in self.zone_states:
                self.zone_states[zone_id].name = name
                LOGGER.info("Updated Loxone zone %s display name to '%s'", zone_id, name)
                self.notifier.notify_zone_state_changed(self.zone_states[zone_id])

        def get_extra_diagnostics() -> Dict[str, Any]:
            players_info = []
            for p in _collect_mappable_players(self.mass):
                prov = getattr(p, "provider", None)
                prov_str = getattr(prov, "instance_id", None) or str(prov) if prov is not None else ""
                players_info.append({
                    "player_id": str(getattr(p, "player_id", "")),
                    "name": _player_display_name(p),
                    "type": _player_type_str(p),
                    "is_group": _is_group_player(p),
                    "group_members": [str(m) for m in (getattr(p, "group_members", None) or [])],
                    "provider": prov_str,
                    "available": bool(getattr(p, "available", False)),
                    "powered": bool(getattr(p, "powered", False)),
                    "playback_state": str(getattr(p, "playback_state", "")),
                    "volume": self._read_player_volume(p, 0),
                })

            raw_all_info = []
            if hasattr(self.mass, "players") and hasattr(self.mass.players, "all_players"):
                try:
                    for p in self.mass.players.all_players(return_unavailable=True, return_disabled=True):
                        raw_all_info.append({
                            "player_id": str(getattr(p, "player_id", "")),
                            "name": _player_display_name(p),
                            "type": _player_type_str(p),
                            "enabled": getattr(p, "enabled", None),
                            "available": getattr(p, "available", None),
                            "hide_in_ui": getattr(p, "hide_in_ui", None),
                            "group_members": [str(m) for m in (getattr(p, "group_members", None) or [])],
                        })
                except Exception:
                    pass

            queues_info = []
            if hasattr(self.mass, "player_queues") and self.mass.player_queues is not None:
                try:
                    for q in self.mass.player_queues:
                        queues_info.append({
                            "queue_id": str(getattr(q, "queue_id", "")),
                            "display_name": str(getattr(q, "display_name", "")),
                            "active": bool(getattr(q, "active", False)),
                            "state": str(getattr(q, "state", "")),
                            "current_index": getattr(q, "current_index", None),
                            "items": getattr(q, "items", None),
                        })
                except Exception as exc:
                    queues_info.append({"error": str(exc)})

            return {
                "zone_to_player": {str(k): v for k, v in self.zone_to_player.items()},
                "slot_to_loxone_id": {str(k): v for k, v in self.server_config.slot_to_loxone_id.items()},
                "loxone_player_names": {str(k): v for k, v in self.server_config.loxone_player_names.items()},
                "ma_players": players_info,
                "ma_all_players_raw": raw_all_info,
                "ma_queues": queues_info,
                "last_play_attempt": getattr(self, "last_play_attempt", None),
                "last_play_error": getattr(self, "last_play_error", None),
            }

        self.cfg = ConfigHandlers(
            self.server_config,
            self.crypto,
            self._apply_loxone_config,
            notifier=self.notifier,
            on_player_name_updated=on_player_name_updated,
            get_extra_diagnostics=get_extra_diagnostics,
        )

        # ---- Zone playback & speaker group controls ----
        async def send_cmd(zid: int, action: str, param: Any) -> None:
            pid = self.zone_to_player.get(zid)
            if not pid or not hasattr(self.mass, "players"):
                return
            player = self._get_player(pid)
            qid = self._resolve_queue_id(pid)
            players = self.mass.players
            queues = getattr(self.mass, "player_queues", None)

            if action in ("play", "resume"):
                if hasattr(players, "cmd_power"):
                    try:
                        await players.cmd_power(pid, True)
                    except Exception:
                        pass
                # Prefer queue resume when queue has items; fallback to player cmd_play
                q = self._get_active_queue(pid)
                if q is not None and queues is not None and hasattr(queues, "resume") and getattr(q, "items", 0):
                    await queues.resume(qid)
                elif hasattr(players, "cmd_play"):
                    await players.cmd_play(pid)
            elif action == "power_on":
                if hasattr(players, "cmd_power"):
                    await players.cmd_power(pid, True)
            elif action == "off":
                if hasattr(players, "cmd_power"):
                    await players.cmd_power(pid, False)
                elif hasattr(players, "cmd_stop"):
                    await players.cmd_stop(pid)
            elif action == "pause":
                if hasattr(players, "cmd_pause"):
                    await players.cmd_pause(pid)
                elif queues is not None and hasattr(queues, "pause"):
                    await queues.pause(qid)
            elif action == "stop":
                if hasattr(players, "cmd_stop"):
                    await players.cmd_stop(pid)
                elif queues is not None and hasattr(queues, "stop"):
                    await queues.stop(qid)
            elif action == "volume":
                vol = max(0, min(100, int(param)))
                if _is_group_player(player) and hasattr(players, "cmd_group_volume"):
                    await players.cmd_group_volume(pid, vol)
                elif hasattr(players, "cmd_volume_set"):
                    await players.cmd_volume_set(pid, vol)
                if zid in self.zone_states:
                    self.zone_states[zid].volume = vol
                    self.notifier.notify_zone_state_changed(self.zone_states[zid])
            elif action == "seek":
                pos = max(0, int(param))
                if queues is not None and hasattr(queues, "seek"):
                    await queues.seek(qid, pos)
                elif hasattr(players, "cmd_seek"):
                    await players.cmd_seek(pid, pos)
            elif action in ("queueplus", "next"):
                if queues is not None and hasattr(queues, "next"):
                    await queues.next(qid)
                elif hasattr(players, "cmd_next_track"):
                    await players.cmd_next_track(pid)
            elif action in ("queueminus", "previous"):
                if queues is not None and hasattr(queues, "previous"):
                    await queues.previous(qid)
                elif hasattr(players, "cmd_previous_track"):
                    await players.cmd_previous_track(pid)
            elif action == "repeat":
                rep = RepeatMode.ONE if param == 3 else (RepeatMode.ALL if param == 1 else RepeatMode.OFF)
                if queues is not None and hasattr(queues, "set_repeat"):
                    await _maybe_await(queues.set_repeat(qid, rep))
                elif hasattr(players, "cmd_repeat"):
                    await players.cmd_repeat(pid, rep)
            elif action == "shuffle":
                shuf = bool(param)
                if queues is not None and hasattr(queues, "set_shuffle"):
                    await _maybe_await(queues.set_shuffle(qid, shuf))
                elif hasattr(players, "cmd_shuffle"):
                    await players.cmd_shuffle(pid, shuf)

        async def get_recent(zid: int) -> Dict[str, Any]:
            return {"items": list(self._recent_by_zone.get(zid, [])), "ts": int(time.time())}

        async def clear_recent(zid: int) -> None:
            self._recent_by_zone[zid] = []

        zone = ZoneHandlers(
            lambda zid: self.zone_states.get(zid),
            send_cmd,
            get_recent_items=get_recent,
            clear_recent_items=clear_recent,
        )

        # ---- Dynamic groups & grouped controls ----
        async def update_dynamic_group(group_id: str, zone_ids: List[int]) -> str:
            if hasattr(self.mass, "players"):
                players = self.mass.players
                if len(zone_ids) >= 2 and hasattr(players, "cmd_group_many"):
                    leader_pid = self.zone_to_player.get(zone_ids[0])
                    member_pids = [self.zone_to_player[z] for z in zone_ids[1:] if z in self.zone_to_player]
                    if leader_pid and member_pids:
                        try:
                            await players.cmd_group_many(leader_pid, member_pids)
                        except Exception as exc:
                            LOGGER.debug("Dynamic group_many failed: %s", exc)
            return group_id

        groups = GroupHandlers(
            lambda zid: self.zone_states.get(zid),
            send_cmd,
            update_dynamic_group=update_dynamic_group,
        )

        # ---- Queue controls (strict Loxone App 17.3 QueueItem schema) ----
        async def get_queue(zid: int, start: int, limit: int) -> Dict[str, Any]:
            pid = self.zone_to_player.get(zid)
            items: List[Dict[str, Any]] = []
            shuffle_flag = False
            total_items = 0
            if pid and hasattr(self.mass, "player_queues") and self.mass.player_queues is not None:
                qid = self._resolve_queue_id(pid)
                q_obj = self._get_active_queue(pid)
                if q_obj is not None:
                    shuffle_flag = bool(getattr(q_obj, "shuffle_enabled", False))
                    total_items = int(getattr(q_obj, "items", 0) or 0)
                try:
                    raw_items = await _maybe_await(
                        self.mass.player_queues.get_queue_items(qid, limit=limit, offset=start)
                    )
                    for idx_q, item in enumerate(raw_items or []):
                        media_item = getattr(item, "media_item", None)
                        uri = getattr(item, "uri", None) or getattr(media_item, "uri", None) or ""
                        is_radio = "radio" in str(getattr(media_item, "media_type", "")).lower() or "radio" in uri.lower()
                        title = getattr(media_item, "name", None) or getattr(item, "name", None) or "Track"
                        cov = self._get_item_cover_url(item) or self._get_item_cover_url(media_item)
                        uid = str(getattr(item, "queue_item_id", start + idx_q))
                        entry: Dict[str, Any] = {
                            "unique_id": uid,
                            "id": uid,
                            "qindex": start + idx_q,
                            "title": title,
                            "artist": self._extract_artist_name(media_item),
                            "album": self._extract_album_name(media_item),
                            "duration": int(getattr(item, "duration", 0) or 0),
                            "coverurl": cov,
                            "audiotype": 1 if is_radio else 0,
                            "audiopath": uri if is_radio else to_loxone_library_audiopath(uri or f"library://track/{uid}"),
                        }
                        if is_radio:
                            entry["station"] = title
                        items.append(entry)
                except Exception as exc:
                    LOGGER.warning("Error getting queue items for zone %d: %s", zid, exc)
            return {
                "id": str(zid),
                "items": items,
                "shuffle": shuffle_flag,
                "start": start,
                "totalitems": max(total_items, start + len(items)),
            }

        async def ctrl_queue(zid: int, cmd: str, param: Any) -> None:
            pid = self.zone_to_player.get(zid)
            if not pid or not hasattr(self.mass, "player_queues") or self.mass.player_queues is None:
                return
            qid = self._resolve_queue_id(pid)
            pq = self.mass.player_queues
            if cmd == "clear":
                if hasattr(pq, "clear"):
                    await _maybe_await(pq.clear(qid))
            elif cmd in ("play_item", "play"):
                if hasattr(pq, "play_index"):
                    target: Any = int(param) if str(param).isdigit() else str(param)
                    await _maybe_await(pq.play_index(qid, target))
            elif cmd == "remove":
                if hasattr(pq, "delete_item"):
                    target = int(param) if str(param).isdigit() else str(param)
                    await _maybe_await(pq.delete_item(qid, target))
            elif cmd == "move" and isinstance(param, dict):
                src = str(param.get("src", ""))
                target = str(param.get("target", "end"))
                if target == "end" and hasattr(pq, "move_item_end"):
                    await _maybe_await(pq.move_item_end(qid, src))
                elif hasattr(pq, "move_item"):
                    # Compute relative shift from current queue items
                    try:
                        q_items = await _maybe_await(pq.get_queue_items(qid, limit=500, offset=0))
                        ids = [str(getattr(it, "queue_item_id", "")) for it in (q_items or [])]
                        if src in ids and target in ids:
                            shift = ids.index(target) - ids.index(src)
                            if shift != 0:
                                await _maybe_await(pq.move_item(qid, src, shift))
                    except Exception as exc:
                        LOGGER.debug("Queue move failed: %s", exc)
            elif cmd == "add":
                await play_media(zid, to_ma_uri(str(param)), option=QueueOption.ADD)
            elif cmd == "insert":
                await play_media(zid, to_ma_uri(str(param)), option=QueueOption.NEXT)
            elif cmd == "play_media":
                await play_media(zid, to_ma_uri(str(param)), option=QueueOption.PLAY)

        queue = QueueHandlers(get_queue, ctrl_queue)

        # ---- Native Music Assistant Mediathek, Playlists, Radios & Search ----

        def _get_radio_controller() -> Any:
            music = getattr(self.mass, "music", None)
            if music is None:
                return None
            # Music Assistant 2.x uses `mass.music.radio` (singular)
            return getattr(music, "radio", None) or getattr(music, "radios", None)

        async def get_radios() -> List[Dict[str, Any]]:
            radios: List[Dict[str, Any]] = []
            radio_ctrl = _get_radio_controller()
            if radio_ctrl is not None and hasattr(radio_ctrl, "library_items"):
                try:
                    items = await _maybe_await(radio_ctrl.library_items(limit=500))
                    for r in items or []:
                        item_id = str(getattr(r, "item_id", len(radios) + 1))
                        name = getattr(r, "name", "Radio")
                        uri = getattr(r, "uri", None) or f"library://radio/{item_id}"
                        cover = self._get_item_cover_url(r)
                        is_fav = bool(getattr(r, "favorite", False))
                        entry = {
                            "id": item_id,
                            "name": name,
                            "station": name,
                            "cover": cover,
                            "coverurl": cover,
                            "thumbnail": cover,
                            "audiopath": uri,
                            "favorite": is_fav,
                            "type": 2,
                        }
                        radios.append(entry)
                        self._radio_catalog[item_id] = entry
                        self._radio_catalog[uri] = entry
                        self._radio_catalog[name.lower()] = entry
                except Exception as exc:
                    LOGGER.warning("Error getting Music Assistant radio stations: %s", exc)

            radios.sort(key=lambda x: (not x.get("favorite", False), x.get("name", "").lower()))
            return radios

        async def add_radio(name: str, url: str) -> Optional[Dict[str, Any]]:
            radio_ctrl = _get_radio_controller()
            if radio_ctrl is None or not hasattr(radio_ctrl, "add_item_to_library"):
                return None
            try:
                from music_assistant_models.media_items import ProviderMapping, Radio

                radio_item = Radio(
                    item_id=url,
                    provider="builtin",
                    name=name,
                    provider_mappings={
                        ProviderMapping(
                            item_id=url,
                            provider_domain="builtin",
                            provider_instance="builtin",
                            url=url,
                        )
                    },
                )
                added = await radio_ctrl.add_item_to_library(radio_item)
                return {
                    "id": str(getattr(added, "item_id", url)),
                    "name": getattr(added, "name", name),
                    "audiopath": getattr(added, "uri", url),
                }
            except Exception as exc:
                LOGGER.warning("Failed to add radio station '%s' to Music Assistant: %s", name, exc)
                return None

        async def delete_radio(station_id: str) -> bool:
            radio_ctrl = _get_radio_controller()
            if radio_ctrl is None or not hasattr(radio_ctrl, "remove_item_from_library"):
                return False
            try:
                await radio_ctrl.remove_item_from_library(station_id)
                return True
            except Exception as exc:
                LOGGER.warning("Failed to remove radio station '%s': %s", station_id, exc)
                return False

        async def get_library_counts() -> Dict[str, int]:
            counts: Dict[str, int] = {}
            music = getattr(self.mass, "music", None)
            if music is None:
                return counts
            for key, attr in (
                ("artists", "artists"),
                ("albums", "albums"),
                ("tracks", "tracks"),
                ("playlists", "playlists"),
                ("audiobooks", "audiobooks"),
                ("podcasts", "podcasts"),
            ):
                ctrl = getattr(music, attr, None)
                if ctrl is not None and hasattr(ctrl, "library_count"):
                    try:
                        c = await _maybe_await(ctrl.library_count())
                        if isinstance(c, int):
                            counts[key] = c
                    except Exception:
                        pass
            if hasattr(music, "tracks") and hasattr(music.tracks, "library_count"):
                try:
                    fav_c = await _maybe_await(music.tracks.library_count(favorite_only=True))
                    if isinstance(fav_c, int):
                        counts["favorites"] = fav_c
                except Exception:
                    pass
            return counts

        async def get_playlists(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            playlists: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "playlists") and hasattr(music.playlists, "library_items"):
                try:
                    items = await _maybe_await(music.playlists.library_items(offset=offset, limit=limit))
                    for p in items or []:
                        item_id = str(getattr(p, "item_id", len(playlists) + 1))
                        uri = getattr(p, "uri", None) or f"library://playlist/{item_id}"
                        cover = self._get_item_cover_url(p)
                        playlists.append({
                            "id": item_id,
                            "name": getattr(p, "name", "Playlist"),
                            "totalitems": int(getattr(p, "item_count", 0) or 0),
                            "cover": cover,
                            "coverurl": cover,
                            "audiopath": uri,
                        })
                except Exception as exc:
                    LOGGER.warning("Error getting playlists: %s", exc)
            return playlists

        async def get_albums(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            albums: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "albums") and hasattr(music.albums, "library_items"):
                try:
                    items = await _maybe_await(music.albums.library_items(offset=offset, limit=limit))
                    for a in items or []:
                        item_id = str(getattr(a, "item_id", len(albums) + 1))
                        uri = getattr(a, "uri", None) or f"library://album/{item_id}"
                        cover = self._get_item_cover_url(a)
                        albums.append({
                            "id": item_id,
                            "name": getattr(a, "name", "Album"),
                            "artist": self._extract_artist_name(a),
                            "cover": cover,
                            "coverurl": cover,
                            "audiopath": uri,
                        })
                except Exception as exc:
                    LOGGER.warning("Error getting albums: %s", exc)
            return albums

        async def get_artists(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            artists: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "artists") and hasattr(music.artists, "library_items"):
                try:
                    items = await _maybe_await(music.artists.library_items(offset=offset, limit=limit))
                    for ar in items or []:
                        item_id = str(getattr(ar, "item_id", len(artists) + 1))
                        uri = getattr(ar, "uri", None) or f"library://artist/{item_id}"
                        cover = self._get_item_cover_url(ar)
                        artists.append({
                            "id": item_id,
                            "name": getattr(ar, "name", "Künstler"),
                            "cover": cover,
                            "coverurl": cover,
                            "audiopath": uri,
                        })
                except Exception as exc:
                    LOGGER.warning("Error getting artists: %s", exc)
            return artists

        async def get_tracks(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            tracks: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "tracks") and hasattr(music.tracks, "library_items"):
                try:
                    items = await _maybe_await(music.tracks.library_items(offset=offset, limit=limit))
                    for t in items or []:
                        tracks.append(self._format_track_item(t, len(tracks) + 1))
                except Exception as exc:
                    LOGGER.warning("Error getting tracks: %s", exc)
            return tracks

        async def get_audiobooks(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            books: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "audiobooks") and hasattr(music.audiobooks, "library_items"):
                try:
                    items = await _maybe_await(music.audiobooks.library_items(offset=offset, limit=limit))
                    for ab in items or []:
                        item_id = str(getattr(ab, "item_id", len(books) + 1))
                        uri = getattr(ab, "uri", None) or f"library://audiobook/{item_id}"
                        cover = self._get_item_cover_url(ab)
                        books.append({
                            "id": item_id,
                            "name": getattr(ab, "name", "Hörbuch"),
                            "artist": ", ".join(getattr(ab, "authors", []) or []),
                            "duration": int(getattr(ab, "duration", 0) or 0),
                            "coverurl": cover,
                            "audiopath": uri,
                        })
                except Exception as exc:
                    LOGGER.debug("Error getting audiobooks: %s", exc)
            return books

        async def get_podcasts(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            pods: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "podcasts") and hasattr(music.podcasts, "library_items"):
                try:
                    items = await _maybe_await(music.podcasts.library_items(offset=offset, limit=limit))
                    for pc in items or []:
                        item_id = str(getattr(pc, "item_id", len(pods) + 1))
                        uri = getattr(pc, "uri", None) or f"library://podcast/{item_id}"
                        cover = self._get_item_cover_url(pc)
                        pods.append({
                            "id": item_id,
                            "name": getattr(pc, "name", "Podcast"),
                            "coverurl": cover,
                            "audiopath": uri,
                        })
                except Exception as exc:
                    LOGGER.debug("Error getting podcasts: %s", exc)
            return pods

        async def get_podcast_episodes(podcast_id: str) -> List[Dict[str, Any]]:
            eps: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "podcasts") and hasattr(music.podcasts, "episodes"):
                try:
                    items = await _maybe_await(music.podcasts.episodes(podcast_id, "library"))
                    for ep in items or []:
                        eps.append(self._format_track_item(ep, len(eps) + 1))
                except Exception as exc:
                    LOGGER.debug("Error getting podcast episodes for %s: %s", podcast_id, exc)
            return eps

        async def get_album_tracks(album_id: str) -> List[Dict[str, Any]]:
            tracks: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "albums"):
                try:
                    items = []
                    if hasattr(music.albums, "tracks"):
                        items = await _maybe_await(music.albums.tracks(album_id, "library"))
                    if not items and hasattr(music.albums, "get_library_album_tracks"):
                        items = await _maybe_await(music.albums.get_library_album_tracks(album_id))
                    for t in items or []:
                        tracks.append(self._format_track_item(t, len(tracks) + 1))
                except Exception as exc:
                    LOGGER.warning("Error getting album tracks for %s: %s", album_id, exc)
            return tracks

        async def get_artist_albums(artist_id: str) -> List[Dict[str, Any]]:
            albums: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "artists") and hasattr(music.artists, "albums"):
                try:
                    items = await _maybe_await(music.artists.albums(artist_id, "library"))
                    for a in items or []:
                        item_id = str(getattr(a, "item_id", len(albums) + 1))
                        albums.append({
                            "id": item_id,
                            "name": getattr(a, "name", "Album"),
                            "artist": self._extract_artist_name(a),
                            "coverurl": self._get_item_cover_url(a),
                            "audiopath": getattr(a, "uri", None) or f"library://album/{item_id}",
                        })
                except Exception as exc:
                    LOGGER.debug("Error getting artist albums for %s: %s", artist_id, exc)
            return albums

        async def get_artist_tracks(artist_id: str) -> List[Dict[str, Any]]:
            tracks: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if music and hasattr(music, "artists"):
                try:
                    items = []
                    if hasattr(music.artists, "tracks"):
                        items = await _maybe_await(music.artists.tracks(artist_id, "library"))
                    if not items and hasattr(music.artists, "top_tracks"):
                        items = await _maybe_await(music.artists.top_tracks(artist_id, "library"))
                    for t in items or []:
                        tracks.append(self._format_track_item(t, len(tracks) + 1))
                except Exception as exc:
                    LOGGER.debug("Error getting artist tracks for %s: %s", artist_id, exc)
            return tracks

        async def get_playlist_tracks(playlist_id: str) -> List[Dict[str, Any]]:
            tracks: List[Dict[str, Any]] = []
            music = getattr(self.mass, "music", None)
            if playlist_id in ("favorites", "favorite"):
                if music and hasattr(music, "tracks") and hasattr(music.tracks, "library_items"):
                    try:
                        items = await _maybe_await(music.tracks.library_items(favorite=True, limit=200))
                        for t in items or []:
                            tracks.append(self._format_track_item(t, len(tracks) + 1))
                        return tracks
                    except Exception as exc:
                        LOGGER.debug("Error getting favorite tracks: %s", exc)
            if music and hasattr(music, "playlists") and hasattr(music.playlists, "tracks"):
                try:
                    items = await _maybe_await(music.playlists.tracks(playlist_id, "library"))
                    for t in items or []:
                        tracks.append(self._format_track_item(t, len(tracks) + 1))
                except Exception as exc:
                    LOGGER.warning("Error getting playlist tracks for %s: %s", playlist_id, exc)
            return tracks

        async def search_library(query: str, limit: int = 20) -> Dict[str, List[Dict[str, Any]]]:
            out: Dict[str, List[Dict[str, Any]]] = {
                "tracks": [],
                "albums": [],
                "artists": [],
                "playlists": [],
                "radios": [],
            }
            music = getattr(self.mass, "music", None)
            if music is None or not hasattr(music, "search"):
                return out
            try:
                res = await _maybe_await(music.search(search_query=query, limit=limit))
                for t in getattr(res, "tracks", []) or []:
                    out["tracks"].append(self._format_track_item(t, len(out["tracks"]) + 1))
                for a in getattr(res, "albums", []) or []:
                    aid = str(getattr(a, "item_id", len(out["albums"]) + 1))
                    out["albums"].append({
                        "id": aid,
                        "name": getattr(a, "name", "Album"),
                        "artist": self._extract_artist_name(a),
                        "coverurl": self._get_item_cover_url(a),
                        "audiopath": getattr(a, "uri", None) or f"library://album/{aid}",
                    })
                for ar in getattr(res, "artists", []) or []:
                    arid = str(getattr(ar, "item_id", len(out["artists"]) + 1))
                    out["artists"].append({
                        "id": arid,
                        "name": getattr(ar, "name", "Künstler"),
                        "coverurl": self._get_item_cover_url(ar),
                        "audiopath": getattr(ar, "uri", None) or f"library://artist/{arid}",
                    })
                for p in getattr(res, "playlists", []) or []:
                    pid = str(getattr(p, "item_id", len(out["playlists"]) + 1))
                    out["playlists"].append({
                        "id": pid,
                        "name": getattr(p, "name", "Playlist"),
                        "coverurl": self._get_item_cover_url(p),
                        "audiopath": getattr(p, "uri", None) or f"library://playlist/{pid}",
                    })
                for r in getattr(res, "radio", []) or []:
                    rid = str(getattr(r, "item_id", len(out["radios"]) + 1))
                    out["radios"].append({
                        "id": rid,
                        "name": getattr(r, "name", "Radio"),
                        "coverurl": self._get_item_cover_url(r),
                        "audiopath": getattr(r, "uri", None) or f"library://radio/{rid}",
                    })
            except Exception as exc:
                LOGGER.warning("Music Assistant search failed for '%s': %s", query, exc)
            return out

        async def play_media(
            zid: int,
            media: str,
            parent: Optional[str] = None,
            shuffle: Optional[bool] = None,
            option: Any = None,
        ) -> None:
            pid = self.zone_to_player.get(zid)
            if not pid or not hasattr(self.mass, "player_queues"):
                self.last_play_error = {
                    "time": int(time.time()),
                    "zid": zid,
                    "error": f"Zone {zid} has no mapped player or group",
                }
                return

            target_media = to_ma_uri(media)
            target_parent = to_ma_uri(parent) if parent else None
            if target_parent and target_parent.startswith("library://artist/"):
                target_parent = None

            qid = self._resolve_queue_id(pid)
            play_opt = option if option is not None else QueueOption.REPLACE

            self.last_play_attempt = {
                "time": int(time.time()),
                "zid": zid,
                "pid": pid,
                "qid": qid,
                "media": target_media,
                "parent": target_parent,
                "shuffle": shuffle,
            }

            try:
                # 1. Power on & unmute player/group
                if hasattr(self.mass, "players"):
                    try:
                        await self.mass.players.cmd_power(pid, True)
                    except Exception:
                        pass
                    try:
                        if _is_group_player(self._get_player(pid)) and hasattr(self.mass.players, "cmd_group_volume_mute"):
                            await self.mass.players.cmd_group_volume_mute(pid, False)
                        elif hasattr(self.mass.players, "cmd_volume_mute"):
                            await self.mass.players.cmd_volume_mute(pid, False)
                    except Exception:
                        pass

                # 2. Optimistic UI state update (especially for radio stations)
                station_info = (
                    self._radio_catalog.get(target_media)
                    or self._radio_catalog.get(target_media.split("/")[-1])
                )
                if zid in self.zone_states:
                    state = self.zone_states[zid]
                    state.power = "on"
                    state.mode = "play"
                    if station_info:
                        state.station = station_info.get("station") or station_info.get("name", "")
                        state.title = station_info.get("name", "")
                        state.artist = ""
                        state.album = ""
                        state.coverurl = station_info.get("coverurl") or station_info.get("cover", "")
                        state.audiopath = target_media
                        state.audiotype = 1
                        state.type = 2
                    else:
                        state.audiopath = to_loxone_library_audiopath(target_media)
                        state.audiotype = 0
                    self.notifier.notify_zone_state_changed(state)

                # 3. Play via Music Assistant PlayerQueuesController
                kwargs: Dict[str, Any] = {"option": play_opt}
                if shuffle is not None:
                    kwargs["shuffle"] = shuffle

                played = False
                if target_parent:
                    try:
                        await self.mass.player_queues.play_media(
                            qid,
                            media=target_parent,
                            start_item=target_media,
                            **kwargs,
                        )
                        played = True
                    except Exception as parent_exc:
                        LOGGER.debug(
                            "Parent playback (%s @ %s) failed: %s; falling back to direct media",
                            target_parent,
                            target_media,
                            parent_exc,
                        )

                if not played:
                    await self.mass.player_queues.play_media(
                        qid,
                        media=target_media,
                        **kwargs,
                    )

                self.last_play_error = None
            except Exception as exc:
                LOGGER.error("Failed to play '%s' on zone %d (%s): %s", target_media, zid, pid, exc)
                self.last_play_error = {
                    "time": int(time.time()),
                    "zid": zid,
                    "pid": pid,
                    "media": target_media,
                    "error": str(exc),
                }

        fav_store = RoomFavoritesStore(self.server_config.data_dir)

        favs = FavoriteHandlers(
            get_radios=get_radios,
            get_playlists=get_playlists,
            play_media=play_media,
            get_albums=get_albums,
            get_artists=get_artists,
            get_tracks=get_tracks,
            get_playlist_tracks=get_playlist_tracks,
            get_album_tracks=get_album_tracks,
            get_artist_tracks=get_artist_tracks,
            get_artist_albums=get_artist_albums,
            get_audiobooks=get_audiobooks,
            get_podcasts=get_podcasts,
            get_podcast_episodes=get_podcast_episodes,
            get_library_counts=get_library_counts,
            search_library=search_library,
            add_radio=add_radio,
            delete_radio=delete_radio,
            favorites_store=fav_store,
            notifier=self.notifier,
        )

        # ---- Alerts & TTS ----
        async def play_tts(zids: List[int], text: str, lang: Optional[str], vol: Optional[int]) -> None:
            for zid in zids:
                pid = self.zone_to_player.get(zid)
                if pid and hasattr(self.mass, "players") and hasattr(self.mass.players, "cmd_play_announcement"):
                    try:
                        await self.mass.players.cmd_play_announcement(pid, url=f"tts://{text}", volume_level=vol)
                    except TypeError:
                        await self.mass.players.cmd_play_announcement(pid, url=f"tts://{text}")

        async def play_alert(zids: List[int], alert_type: str, vol: Optional[int]) -> None:
            for zid in zids:
                pid = self.zone_to_player.get(zid)
                if pid and hasattr(self.mass, "players") and hasattr(self.mass.players, "cmd_play_announcement"):
                    try:
                        await self.mass.players.cmd_play_announcement(pid, url=f"alert://{alert_type}", volume_level=vol)
                    except TypeError:
                        await self.mass.players.cmd_play_announcement(pid, url=f"alert://{alert_type}")

        alerts = AlertHandlers(play_tts, play_alert)

        # ==================================================================
        # Register Prefix Routes (most specific first)
        # ==================================================================
        self.router.register_prefix("secure/hello", self.secure.hello)
        self.router.register_prefix("secure/info/pairing", self.secure.info_pairing)
        self.router.register_prefix("secure/infopairing", self.secure.info_pairing)
        self.router.register_prefix("secure/authenticate", self.secure.authenticate)
        self.router.register_prefix("secure/init", self.secure.init)
        self.router.register_prefix("secure/forget", self.secure.forget)

        # Config & System
        self.router.register_prefix("audio/cfg/getkey/full", self.cfg.get_key_full)
        self.router.register_prefix("audio/cfg/getkey", self.cfg.get_key)
        self.router.register_prefix("audio/cfg/getconfig", self.cfg.get_config)
        self.router.register_prefix("audio/cfg/setconfigtimestamp", self.cfg.set_config_timestamp)
        self.router.register_prefix("audio/cfg/setconfig", self.cfg.set_config)
        self.router.register_prefix("audio/cfg/ready", self.cfg.ready)
        self.router.register_prefix("audio/cfg/miniservertime", self.cfg.miniserver_time)
        self.router.register_prefix("audio/cfg/identify", self.cfg.identify)
        self.router.register_prefix("audio/cfg/diagnosis", self.cfg.diagnosis)
        self.router.register_prefix("audio/cfg/restart", self.cfg.restart)
        self.router.register_prefix("audio/cfg/devicestartup", self.cfg.trigger_startup)
        self.router.register_prefix("audio/cfg/trigger_startup", self.cfg.trigger_startup)
        self.router.register_prefix("audio/cfg/playername", self.cfg.player_name)
        self.router.register_prefix("audio/cfg/volumes", self.cfg.volumes)
        self.router.register_prefix("audio/cfg/getinputs", self.cfg.get_inputs)
        self.router.register_prefix("audio/cfg/mac", self.cfg.mac)
        self.router.register_prefix("audio/cfg/healthcheck", self.cfg.healthcheck)
        self.router.register_prefix("audio/cfg/all", self.cfg.get_all)

        # Acknowledged Miniserver settings
        for setting_name in (
            "playeropts",
            "playercfg",
            "setasdefault",
            "speakertype",
            "groupopts",
            "presencemode",
            "miniserverip",
            "miniserverversion",
            "timezone",
            "bluetooth",
            "defaultvolume",
            "maxvolume",
            "eventvolumes",
        ):
            self.router.register_prefix(f"audio/cfg/{setting_name}", self.cfg.make_setting_ack(setting_name))

        # Native Mediathek (Local Library -> Music Assistant)
        self.router.register_prefix("audio/cfg/getmediafolder", favs.get_media_folder)
        self.router.register_prefix("audio/cfg/scanstatus", favs.scan_status)
        self.router.register_prefix("audio/cfg/rescan", favs.rescan)
        self.router.register_prefix("audio/cfg/storage/list", favs.storage_list)

        # Services (clean/empty — no fake Spotify!), Radios, Playlists, Favorites, Search
        self.router.register_prefix("audio/cfg/getservices", favs.get_services)
        self.router.register_prefix("audio/cfg/getavailableservices", favs.get_available_services)
        self.router.register_prefix("audio/cfg/getradios", favs.get_radios)
        self.router.register_prefix("audio/cfg/radios/add", favs.radios_add)
        self.router.register_prefix("audio/cfg/radios/del", favs.radios_del)
        self.router.register_prefix("audio/cfg/radios/delete", favs.radios_del)
        self.router.register_prefix("audio/cfg/getservicefolder", favs.get_service_folder)
        self.router.register_prefix("audio/cfg/getplaylists2", favs.get_playlists)
        self.router.register_prefix("audio/cfg/globalsearch/describe", favs.global_search_describe)
        self.router.register_prefix("audio/cfg/globalsearch", favs.global_search)
        self.router.register_prefix("audio/cfg/search", favs.search_category)
        self.router.register_prefix("audio/cfg/getroomfavs", favs.get_room_favs)
        self.router.register_prefix("audio/cfg/roomfavs", favs.room_favs_action)

        # ==================================================================
        # Register Regex Routes (specific routes BEFORE generic ones!)
        # ==================================================================
        self.router.register_regex(re.compile(r"^audio/cfg/geteq/\d+/?$"), zone.get_eq)
        self.router.register_regex(re.compile(r"^audio/cfg/seteq/\d+/.+$"), zone.set_eq)
        self.router.register_regex(re.compile(r"^audio/cfg/equalizer/\d+"), zone.equalizer)
        self.router.register_regex(re.compile(r"^audio/cfg/dgroup/update/"), groups.dynamic_group_update)

        # Per-zone info & EQ
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/status/?$"), zone.get_status)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/recent"), zone.get_recent)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/geteq"), zone.get_eq)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/equalizer"), zone.equalizer)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/loudness"), zone.loudness)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/mastervolume/"), groups.master_volume)

        # Queue management (MUST be registered before generic dynamic_command!)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/getqueue"), queue.get_queue)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/clear/?$"), queue.queue_clear)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/play/.+$"), queue.queue_play)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/move/.+$"), queue.queue_move)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/remove/.+$"), queue.queue_remove)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueremove/.+$"), queue.queue_remove)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueandplay/.+$"), queue.queue_and_play)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueinsert/.+$"), queue.queue_insert)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueadd/.+$"), queue.queue_add)

        # Media playback: native library, native playlists, radio/services, playurl, favorites
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/library/play/.+$"), favs.library_play)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/playlist/play/.+$"), favs.playlist_play)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/serviceplay/.+$"), favs.service_play)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/playurl/.+$"), favs.play_url)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/roomfav/play/"), favs.room_fav_play)
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/roomfav/plus/?$"), favs.room_fav_plus)

        # Grouped playback & volume MUST come BEFORE grouped alerts!
        self.router.register_regex(re.compile(r"^audio/grouped/(?:play|pause|resume|stop)/"), groups.grouped_playback)
        self.router.register_regex(re.compile(r"^audio/grouped/volume/"), groups.grouped_volume)

        # Alerts & TTS
        self.router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/tts/"), alerts.zone_tts)
        self.router.register_regex(
            re.compile(r"^audio/(?:cfg/)?\d+/(?:bell|alarm|firealarm|clock|buzzer|wecker|alarmclock)"),
            alerts.zone_alert,
        )
        self.router.register_regex(re.compile(r"^audio/grouped/"), alerts.grouped_alert)

        # Generic per-zone transport controls (last)
        self.router.register_regex(
            re.compile(
                r"^audio/(?:cfg/)?\d+/(?:on|off|play|pause|resume|stop|position|volume|queueplus|queueminus|repeat|shuffle)(?:/.*)?$"
            ),
            zone.dynamic_command,
        )

    # ------------------------------------------------------------------
    # Metadata Formatting Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_artist_name(item: Any) -> str:
        if item is None:
            return ""
        artists = getattr(item, "artists", None)
        if artists and isinstance(artists, (list, tuple)):
            names = [getattr(a, "name", "") for a in artists if getattr(a, "name", "")]
            if names:
                return ", ".join(names)
        artist = getattr(item, "artist", None)
        if artist is not None:
            return str(getattr(artist, "name", None) or artist)
        return ""

    @staticmethod
    def _extract_album_name(item: Any) -> str:
        if item is None:
            return ""
        album = getattr(item, "album", None)
        if album is not None:
            return str(getattr(album, "name", None) or album)
        return ""

    def _format_track_item(self, t: Any, fallback_id: Any = "1") -> Dict[str, Any]:
        tid = str(getattr(t, "item_id", None) or fallback_id)
        name = getattr(t, "name", None) or getattr(t, "title", "Track")
        cover = self._get_item_cover_url(t)
        uri = getattr(t, "uri", None) or f"library://track/{tid}"
        return {
            "id": tid,
            "name": name,
            "title": name,
            "artist": self._extract_artist_name(t),
            "album": self._extract_album_name(t),
            "duration": int(getattr(t, "duration", 0) or 0),
            "audiopath": uri,
            "cover": cover,
            "coverurl": cover,
            "thumbnail": cover,
            "type": 2,
        }

    def _apply_loxone_config(self, raw_cfg: Any) -> None:
        """Parses deployed Loxone config to extract master pairing, UUID, and zone names."""
        mac_needle = self.server_config.clean_mac
        entries = raw_cfg if isinstance(raw_cfg, list) else ([raw_cfg] if isinstance(raw_cfg, dict) else [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for k, v in entry.items():
                if k.replace(":", "").replace("-", "").upper() != mac_needle or not isinstance(v, dict):
                    continue
                if master := v.get("master"):
                    clean_m = str(master).replace(":", "").replace("-", "").upper()
                    self.server_config.master_serial = clean_m
                    if hasattr(self, "secure"):
                        self.secure.set_master(clean_m)
                if uuid_val := v.get("uuid"):
                    self.server_config.uuid = str(uuid_val).strip()
                if ip_val := (v.get("ip") or v.get("host_ip")):
                    if "." in str(ip_val):
                        self.server_config.miniserver_ip = str(ip_val).strip()
                if name_val := v.get("name"):
                    self.server_config.server_name = str(name_val).strip()
                LOGGER.info(
                    "Applied Loxone config: uuid=%s, ms_ip=%s, master=%s, name=%s, slot_map=%s",
                    self.server_config.uuid,
                    self.server_config.miniserver_ip,
                    self.server_config.master_serial,
                    self.server_config.server_name,
                    self.server_config.slot_to_loxone_id,
                )
                # Re-sync zone mapping so Loxone Player-IDs (e.g. 3 & 4) immediately match configured slots!
                self._sync_zones_from_mass()
