"""Comprehensive End-to-End Endpoint Verification Suite for Loxone Music Server."""

import asyncio
import os
import socket
from pathlib import Path

import aiohttp

from loxone_musicserver.config import ServerConfig
from loxone_musicserver.loxone.crypto import LoxoneCrypto
from loxone_musicserver.loxone.discovery import LoxoneDiscoveryService
from loxone_musicserver.loxone.router import LoxoneRouter
from loxone_musicserver.loxone.server import LoxoneServer
from loxone_musicserver.loxone.websocket import LoxoneWebSocketNotifier
from loxone_musicserver.main import wire_standalone_router
from loxone_musicserver.music_assistant.client import MusicAssistantClient
from loxone_musicserver.music_assistant.sync import MusicAssistantZoneSync

# Load local .env if present
env_file = Path(__file__).parent / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

results = []


def record(name: str, passed: bool, details: str = ""):
    status = "PASS" if passed else "FAIL"
    results.append((name, status, details))
    print(f"[{status}] {name}: {details}")


async def run_verification():
    print("============================================================")
    print("STARTING LOXONE MUSIC SERVER ENDPOINT VERIFICATION SUITE")
    print("============================================================")

    cfg = ServerConfig(
        ma_url=os.environ.get("MA_URL", "http://localhost:8095"),
        ma_username=os.environ.get("MA_USERNAME", "admin"),
        ma_password=os.environ.get("MA_PASSWORD", ""),
        ma_token=os.environ.get("MA_TOKEN", ""),
        app_port=7091,
        ms_port=7095,
        discovery_port=7070,
    )

    # 1. Connect to live Music Assistant
    ma_client = MusicAssistantClient(cfg.ma_url, cfg.ma_username, cfg.ma_password, cfg.ma_token)
    connected = await ma_client.connect()
    record("Music Assistant Live Connection", connected, f"Server: {ma_client.server_info.get('name')}")
    if not connected:
        print("Aborting: Cannot connect to Music Assistant")
        return

    # 2. Wire router & services using the exact standalone wiring
    crypto = LoxoneCrypto()
    router = LoxoneRouter()
    sync_holder = []
    notifier = LoxoneWebSocketNotifier(
        cfg,
        get_all_states=lambda: sync_holder[0].get_all_states() if sync_holder else [],
        router=router,
    )
    sync = MusicAssistantZoneSync(cfg, ma_client, notifier)
    sync_holder.append(sync)
    wire_standalone_router(cfg, crypto, router, notifier, sync)

    server = LoxoneServer(cfg, router, notifier)
    discovery = LoxoneDiscoveryService(cfg)

    # 3. Start services
    await sync.initialize()
    record("Zone Mapping Discovery", len(sync.zone_to_player) > 0, f"{len(sync.zone_to_player)} zones discovered")
    for zid, pid in sync.zone_to_player.items():
        state = sync.get_zone_state(zid)
        print(f"   - Zone {zid}: {state.name if state else pid} ({pid})")

    await discovery.start()
    await server.start()
    record("Loxone Servers Started", True, "Discovery 7070, App 7091, MS 7095")

    # 4. Run HTTP endpoint tests
    async with aiohttp.ClientSession() as session:
        http_endpoints = [
            ("audio/cfg/ready", "GET /audio/cfg/ready"),
            ("audio/cfg/getkey/full", "GET /audio/cfg/getkey/full (RSA SPKI)"),
            ("audio/cfg/getkey", "GET /audio/cfg/getkey (Modulus/Exp)"),
            ("audio/cfg/getconfig", "GET /audio/cfg/getconfig"),
            ("audio/cfg/diagnosis", "GET /audio/cfg/diagnosis"),
            ("audio/cfg/scanstatus", "GET /audio/cfg/scanstatus"),
            ("audio/cfg/getmediafolder/root/0/50", "GET /audio/cfg/getmediafolder/root (Mediathek)"),
            ("audio/cfg/getmediafolder/ma:albums/0/20", "GET /audio/cfg/getmediafolder/ma:albums"),
            ("audio/cfg/getmediafolder/ma:artists/0/20", "GET /audio/cfg/getmediafolder/ma:artists"),
            ("audio/cfg/getservices", "GET /audio/cfg/getservices (empty, no fake Spotify)"),
            ("audio/cfg/getavailableservices", "GET /audio/cfg/getavailableservices"),
            ("audio/cfg/getradios", "GET /audio/cfg/getradios"),
            ("audio/cfg/getservicefolder/custom/nouser/custom/0/50", "GET /audio/cfg/getservicefolder/custom (MA Radios)"),
            ("audio/cfg/getplaylists2/lms/nouser/0/0/50", "GET /audio/cfg/getplaylists2/lms (MA Playlists)"),
            ("audio/cfg/globalsearch/describe", "GET /audio/cfg/globalsearch/describe"),
            ("audio/1/status", "GET /audio/1/status (Zone 1 Status)"),
            ("audio/1/recent", "GET /audio/1/recent"),
            ("audio/1/getqueue/0/50", "GET /audio/1/getqueue/0/50"),
            ("audio/cfg/getroomfavs/1/0/50", "GET /audio/cfg/getroomfavs/1/0/50"),
        ]

        for path, label in http_endpoints:
            url = f"http://127.0.0.1:7091/{path}"
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                    text = await resp.text()
                    is_ok = resp.status == 200 and len(text) > 0
                    record(label, is_ok, f"Status {resp.status}, Bytes: {len(text)}")
            except Exception as e:
                record(label, False, str(e))

        # 5. Test WebSocket port 7091 (App)
        try:
            async with session.ws_connect("ws://127.0.0.1:7091/", protocols=["remotecontrol"], timeout=4.0) as ws:
                msg = await ws.receive_str(timeout=4.0)
                record("WebSocket 7091 Greeting (App)", "LWSS V" in msg, f"Greeting: {msg.strip()}")
        except Exception as e:
            record("WebSocket 7091 Greeting (App)", False, str(e))

        # 6. Test WebSocket port 7095 (Miniserver)
        try:
            async with session.ws_connect("ws://127.0.0.1:7095/", protocols=["miniserver"], timeout=4.0) as ws:
                msg = await ws.receive_str(timeout=4.0)
                greeting_ok = "LWSS V" in msg and cfg.clean_mac in msg
                record("WebSocket 7095 Greeting (MS)", greeting_ok, f"Greeting: {msg.strip()}")
                hb_msg = await ws.receive_str(timeout=6.0)
                record("WebSocket 7095 Telemetry", "hw_event" in hb_msg, f"Hardware Event: {hb_msg[:80]}...")
        except Exception as e:
            record("WebSocket 7095 Communication", False, str(e))

    # 7. Test UDP Discovery 7070
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(3.0)
        sock.sendto(b"Loxone AudioServer Discover", ("127.0.0.1", 7070))
        loop = asyncio.get_running_loop()
        data, _ = await loop.run_in_executor(None, sock.recvfrom, 2048)
        response_text = data.decode("utf-8", errors="ignore")
        is_disc_ok = "Audioserver" in response_text or cfg.server_name in response_text
        record("UDP 7070 Discovery Probe", is_disc_ok, f"Reply: {response_text.strip()}")
        sock.close()
    except Exception as e:
        record("UDP 7070 Discovery Probe", False, str(e))

    # 8. Teardown
    await server.stop()
    await discovery.stop()
    await ma_client.close()

    print("")
    print("============================================================")
    print("VERIFICATION SUMMARY")
    print("============================================================")
    total = len(results)
    passed = sum(1 for _, s, _ in results if s == "PASS")
    print(f"Total Tests: {total} | Passed: {passed} | Failed: {total - passed}")


if __name__ == "__main__":
    asyncio.run(run_verification())
