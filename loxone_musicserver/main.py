"""CLI Entrypoint and standalone daemon for Loxone Music Server emulator."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
from pathlib import Path
from typing import Any

from .config import ServerConfig
from .loxone.crypto import LoxoneCrypto
from .loxone.discovery import LoxoneDiscoveryService
from .loxone.handlers.alert_handlers import AlertHandlers
from .loxone.handlers.config_handlers import ConfigHandlers
from .loxone.handlers.favorite_handlers import FavoriteHandlers, RoomFavoritesStore
from .loxone.handlers.group_handlers import GroupHandlers
from .loxone.handlers.queue_handlers import QueueHandlers
from .loxone.handlers.secure_handlers import SecureHandlers
from .loxone.handlers.zone_handlers import ZoneHandlers
from .loxone.router import LoxoneRouter
from .loxone.server import LoxoneServer
from .loxone.websocket import LoxoneWebSocketNotifier
from .music_assistant.client import MusicAssistantClient
from .music_assistant.sync import MusicAssistantZoneSync

logger = logging.getLogger("loxone_musicserver")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Loxone Music Server / Audioserver Emulation for Music Assistant"
    )
    parser.add_argument("--ma-url", default=os.environ.get("MA_URL", "http://localhost:8095"))
    parser.add_argument("--username", default=os.environ.get("MA_USERNAME", "admin"))
    parser.add_argument("--password", default=os.environ.get("MA_PASSWORD", ""))
    parser.add_argument("--token", default=os.environ.get("MA_TOKEN", ""))
    parser.add_argument("--host", default=os.environ.get("LOXONE_HOST", "0.0.0.0"))
    parser.add_argument("--app-port", type=int, default=int(os.environ.get("LOXONE_APP_PORT", "7091")))
    parser.add_argument("--ms-port", type=int, default=int(os.environ.get("LOXONE_MS_PORT", "7095")))
    parser.add_argument("--discovery-port", type=int, default=int(os.environ.get("LOXONE_DISCOVERY_PORT", "7070")))
    parser.add_argument("--mac", default=os.environ.get("LOXONE_MAC", ""))
    parser.add_argument("--data-dir", default=os.environ.get("LOXONE_DATA_DIR", "./data"))
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args()


def wire_standalone_router(
    config: ServerConfig,
    crypto: LoxoneCrypto,
    router: LoxoneRouter,
    notifier: LoxoneWebSocketNotifier,
    sync: MusicAssistantZoneSync,
) -> None:
    """Registers all Loxone AudioServer v17 routes for the standalone bridge."""
    secure_handlers = SecureHandlers(config.clean_master_serial, config=config)
    config_handlers = ConfigHandlers(config, crypto, on_config_updated=sync.apply_loxone_config, notifier=notifier)
    zone_handlers = ZoneHandlers(sync.get_zone_state, sync.handle_player_command)
    group_handlers = GroupHandlers(sync.get_zone_state, sync.handle_player_command)
    queue_handlers = QueueHandlers(sync.get_queue_data, sync.handle_queue_control)
    fav_store = RoomFavoritesStore(config.data_dir)
    favorite_handlers = FavoriteHandlers(
        get_radios=sync.get_radios,
        get_playlists=sync.get_playlists,
        play_media=sync.handle_play_media,
        get_albums=sync.get_albums,
        get_artists=sync.get_artists,
        get_tracks=sync.get_tracks,
        get_playlist_tracks=sync.get_playlist_tracks,
        get_album_tracks=sync.get_album_tracks,
        get_artist_tracks=sync.get_artist_tracks,
        get_artist_albums=sync.get_artist_albums,
        search_library=sync.search_library,
        favorites_store=fav_store,
        notifier=notifier,
    )
    alert_handlers = AlertHandlers(sync.play_tts, sync.play_alert)

    # Prefix routes
    router.register_prefix("secure/hello", secure_handlers.hello)
    router.register_prefix("secure/info/pairing", secure_handlers.info_pairing)
    router.register_prefix("secure/infopairing", secure_handlers.info_pairing)
    router.register_prefix("secure/authenticate", secure_handlers.authenticate)
    router.register_prefix("secure/init", secure_handlers.init)
    router.register_prefix("secure/forget", secure_handlers.forget)

    router.register_prefix("audio/cfg/getkey/full", config_handlers.get_key_full)
    router.register_prefix("audio/cfg/getkey", config_handlers.get_key)
    router.register_prefix("audio/cfg/getconfig", config_handlers.get_config)
    router.register_prefix("audio/cfg/setconfigtimestamp", config_handlers.set_config_timestamp)
    router.register_prefix("audio/cfg/setconfig", config_handlers.set_config)
    router.register_prefix("audio/cfg/ready", config_handlers.ready)
    router.register_prefix("audio/cfg/miniservertime", config_handlers.miniserver_time)
    router.register_prefix("audio/cfg/identify", config_handlers.identify)
    router.register_prefix("audio/cfg/diagnosis", config_handlers.diagnosis)
    router.register_prefix("audio/cfg/restart", config_handlers.restart)
    router.register_prefix("audio/cfg/devicestartup", config_handlers.trigger_startup)
    router.register_prefix("audio/cfg/playername", config_handlers.player_name)
    router.register_prefix("audio/cfg/volumes", config_handlers.volumes)
    router.register_prefix("audio/cfg/getinputs", config_handlers.get_inputs)
    router.register_prefix("audio/cfg/mac", config_handlers.mac)
    router.register_prefix("audio/cfg/healthcheck", config_handlers.healthcheck)
    router.register_prefix("audio/cfg/all", config_handlers.get_all)

    # Native Mediathek, Playlists, Radios, Favorites, Search
    router.register_prefix("audio/cfg/getmediafolder", favorite_handlers.get_media_folder)
    router.register_prefix("audio/cfg/scanstatus", favorite_handlers.scan_status)
    router.register_prefix("audio/cfg/rescan", favorite_handlers.rescan)
    router.register_prefix("audio/cfg/storage/list", favorite_handlers.storage_list)
    router.register_prefix("audio/cfg/getservices", favorite_handlers.get_services)
    router.register_prefix("audio/cfg/getavailableservices", favorite_handlers.get_available_services)
    router.register_prefix("audio/cfg/getradios", favorite_handlers.get_radios)
    router.register_prefix("audio/cfg/radios/add", favorite_handlers.radios_add)
    router.register_prefix("audio/cfg/radios/del", favorite_handlers.radios_del)
    router.register_prefix("audio/cfg/radios/delete", favorite_handlers.radios_del)
    router.register_prefix("audio/cfg/getservicefolder", favorite_handlers.get_service_folder)
    router.register_prefix("audio/cfg/getplaylists2", favorite_handlers.get_playlists)
    router.register_prefix("audio/cfg/globalsearch/describe", favorite_handlers.global_search_describe)
    router.register_prefix("audio/cfg/globalsearch", favorite_handlers.global_search)
    router.register_prefix("audio/cfg/search", favorite_handlers.search_category)
    router.register_prefix("audio/cfg/getroomfavs", favorite_handlers.get_room_favs)
    router.register_prefix("audio/cfg/roomfavs", favorite_handlers.room_favs_action)

    # Regex routes
    router.register_regex(re.compile(r"^audio/cfg/geteq/\d+/?$"), zone_handlers.get_eq)
    router.register_regex(re.compile(r"^audio/cfg/seteq/\d+/.+$"), zone_handlers.set_eq)
    router.register_regex(re.compile(r"^audio/cfg/equalizer/\d+"), zone_handlers.equalizer)
    router.register_regex(re.compile(r"^audio/cfg/dgroup/update/"), group_handlers.dynamic_group_update)

    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/status/?$"), zone_handlers.get_status)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/recent"), zone_handlers.get_recent)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/geteq"), zone_handlers.get_eq)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/equalizer"), zone_handlers.equalizer)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/loudness"), zone_handlers.loudness)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/mastervolume/"), group_handlers.master_volume)

    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/getqueue"), queue_handlers.get_queue)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/clear/?$"), queue_handlers.queue_clear)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/play/.+$"), queue_handlers.queue_play)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/move/.+$"), queue_handlers.queue_move)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queue/remove/.+$"), queue_handlers.queue_remove)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueremove/.+$"), queue_handlers.queue_remove)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueandplay/.+$"), queue_handlers.queue_and_play)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueinsert/.+$"), queue_handlers.queue_insert)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/queueadd/.+$"), queue_handlers.queue_add)

    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/library/play/.+$"), favorite_handlers.library_play)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/playlist/play/.+$"), favorite_handlers.playlist_play)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/serviceplay/.+$"), favorite_handlers.service_play)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/playurl/.+$"), favorite_handlers.play_url)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/roomfav/play/"), favorite_handlers.room_fav_play)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/roomfav/plus/?$"), favorite_handlers.room_fav_plus)

    router.register_regex(re.compile(r"^audio/grouped/(?:play|pause|resume|stop)/"), group_handlers.grouped_playback)
    router.register_regex(re.compile(r"^audio/grouped/volume/"), group_handlers.grouped_volume)
    router.register_regex(re.compile(r"^audio/(?:cfg/)?\d+/tts/"), alert_handlers.zone_tts)
    router.register_regex(
        re.compile(r"^audio/(?:cfg/)?\d+/(?:bell|alarm|firealarm|clock|buzzer|wecker|alarmclock)"),
        alert_handlers.zone_alert,
    )
    router.register_regex(re.compile(r"^audio/grouped/"), alert_handlers.grouped_alert)
    router.register_regex(
        re.compile(
            r"^audio/(?:cfg/)?\d+/(?:on|off|play|pause|resume|stop|position|volume|queueplus|queueminus|repeat|shuffle)(?:/.*)?$"
        ),
        zone_handlers.dynamic_command,
    )


async def run_daemon(args: argparse.Namespace) -> None:
    config = ServerConfig(
        host=args.host,
        app_port=args.app_port,
        ms_port=args.ms_port,
        discovery_port=args.discovery_port,
        ma_url=args.ma_url,
        ma_username=args.username,
        ma_password=args.password,
        ma_token=args.token,
        data_dir=Path(args.data_dir),
    )
    if args.mac:
        config.mac_address = args.mac

    crypto = LoxoneCrypto()
    router = LoxoneRouter()
    ma_client = MusicAssistantClient(
        base_url=config.ma_url,
        username=config.ma_username,
        password=config.ma_password,
        token=config.ma_token,
    )

    zone_sync_holder: list[MusicAssistantZoneSync] = []
    notifier = LoxoneWebSocketNotifier(
        config,
        get_all_states=lambda: zone_sync_holder[0].get_all_states() if zone_sync_holder else [],
        router=router,
    )
    sync = MusicAssistantZoneSync(config, ma_client, notifier)
    zone_sync_holder.append(sync)

    wire_standalone_router(config, crypto, router, notifier, sync)

    discovery = LoxoneDiscoveryService(config)
    server = LoxoneServer(config, router, notifier)

    connected = await ma_client.connect()
    if connected:
        await sync.initialize()
    else:
        logger.warning("Could not connect to Music Assistant initially; running in standby mode")

    await discovery.start()
    await server.start()

    logger.info(
        "Loxone Music Server running (MAC: %s, App: %d, Miniserver: %d, UDP: %d)",
        config.formatted_mac,
        config.app_port,
        config.ms_port,
        config.discovery_port,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("Shutting down Loxone Music Server...")
        await server.stop()
        await discovery.stop()
        await ma_client.close()


def main() -> None:
    args = parse_arguments()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(run_daemon(args))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
