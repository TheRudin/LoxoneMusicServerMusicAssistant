"""End-to-end wire-protocol test simulating Loxone App 17.3.0 & Miniserver over live TCP/WS/HTTP."""

import asyncio
import json
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp

import sys

sys.path.insert(0, str(Path(__file__).parent.parent / "providers"))

from loxone import LoxonePlugin


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestLoxoneApp173EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.app_port = _free_port()
        self.ms_port = _free_port()

        # Build realistic MA 2.10 mock
        self.mass = MagicMock()
        self.mass.storage_path = self.tmpdir.name
        self.event_cb = None

        def _subscribe(cb):
            self.event_cb = cb
            return lambda: None

        self.mass.subscribe = _subscribe
        self.mass.metadata.get_image_url = MagicMock(
            side_effect=lambda img, size=500, prefer_proxy=True: (
                f"http://192.168.1.10:8095/imageproxy/{getattr(img, 'path', 'img')}?size={size}&fmt=jpeg"
            )
        )

        # Speaker Group + Individual Player
        self.grp = MagicMock(
            player_id="syncgroup_eg",
            type="group",
            volume_level=None,
            group_volume=35,
            group_members=["sonos_wz", "sonos_kueche"],
            static_group_members=["sonos_wz", "sonos_kueche"],
            synced_to=None,
            hide_in_ui=False,
            enabled=True,
            available=True,
            powered=True,
            playback_state="idle",
            provider=MagicMock(instance_id="sync_group"),
        )
        self.grp.name = "Erdgeschoss Gruppe"
        self.grp.display_name = "Erdgeschoss Gruppe"

        self.wz = MagicMock(
            player_id="sonos_wz",
            type="player",
            volume_level=25,
            group_volume=None,
            group_members=[],
            static_group_members=[],
            synced_to=None,
            hide_in_ui=False,
            enabled=True,
            available=True,
            powered=False,
            playback_state="idle",
            provider=MagicMock(instance_id="sonos"),
        )
        self.wz.name = "Wohnzimmer"
        self.wz.display_name = "Wohnzimmer"

        all_p = [self.grp, self.wz]
        self.mass.players.all_players = MagicMock(return_value=all_p)
        self.mass.players.get_player = MagicMock(side_effect=lambda pid: next((p for p in all_p if p.player_id == pid), None))
        self.mass.players.cmd_power = AsyncMock()
        self.mass.players.cmd_play = AsyncMock()
        self.mass.players.cmd_pause = AsyncMock()
        self.mass.players.cmd_stop = AsyncMock()
        self.mass.players.cmd_volume_set = AsyncMock()
        self.mass.players.cmd_group_volume = AsyncMock()
        self.mass.players.cmd_volume_mute = AsyncMock()
        self.mass.players.cmd_group_volume_mute = AsyncMock()

        self.mass.player_queues.get_active_queue = MagicMock(return_value=None)
        self.mass.player_queues.get_player_active_queue = MagicMock(return_value=None)
        self.mass.player_queues.get_queue = MagicMock(return_value=None)
        self.mass.player_queues.get = MagicMock(return_value=None)
        self.mass.player_queues.play_media = AsyncMock()
        self.mass.player_queues.get_queue_items = MagicMock(return_value=[])
        self.mass.player_queues.__iter__ = MagicMock(return_value=iter([]))

        # Library + Radios + Search
        art = MagicMock(item_id="1", uri="library://artist/1", image=MagicMock(path="art1"))
        art.name = "Queen"
        alb = MagicMock(item_id="10", uri="library://album/10", image=MagicMock(path="alb10"), artists=[art])
        alb.name = "Greatest Hits"
        trk = MagicMock(item_id="100", uri="library://track/100", duration=354, image=MagicMock(path="alb10"), artists=[art], album=alb)
        trk.name = "Bohemian Rhapsody"
        pl = MagicMock(item_id="5", uri="library://playlist/5", item_count=1, image=MagicMock(path="pl5"))
        pl.name = "Party Mix"
        rad = MagicMock(item_id="9", uri="library://radio/9", favorite=True, image=MagicMock(path="srf3"))
        rad.name = "Radio SRF 3"

        self.mass.music.artists.library_items = AsyncMock(return_value=[art])
        self.mass.music.artists.library_count = AsyncMock(return_value=1)
        self.mass.music.artists.albums = AsyncMock(return_value=[alb])
        self.mass.music.artists.tracks = AsyncMock(return_value=[trk])

        self.mass.music.albums.library_items = AsyncMock(return_value=[alb])
        self.mass.music.albums.library_count = AsyncMock(return_value=1)
        self.mass.music.albums.tracks = AsyncMock(return_value=[trk])

        self.mass.music.tracks.library_items = AsyncMock(return_value=[trk])
        self.mass.music.tracks.library_count = AsyncMock(return_value=1)

        self.mass.music.playlists.library_items = AsyncMock(return_value=[pl])
        self.mass.music.playlists.library_count = AsyncMock(return_value=1)
        self.mass.music.playlists.tracks = AsyncMock(return_value=[trk])

        self.mass.music.radio.library_items = AsyncMock(return_value=[rad])
        self.mass.music.audiobooks.library_count = AsyncMock(return_value=0)
        self.mass.music.podcasts.library_count = AsyncMock(return_value=0)

        search_res = MagicMock(tracks=[trk], albums=[alb], artists=[art], playlists=[pl], radio=[rad])
        self.mass.music.search = AsyncMock(return_value=search_res)

        cfg_vals = {
            "listen_ip": "127.0.0.1",
            "app_http_port": self.app_port,
            "ms_http_port": self.ms_port,
            "zone_1_player": "syncgroup_eg",
            "zone_2_player": "sonos_wz",
            "zone_3_player": "disabled",
            "zone_4_player": "disabled",
        }
        cfg = MagicMock()
        cfg.get_value.side_effect = lambda k: cfg_vals.get(k)

        self.plugin = LoxonePlugin(self.mass, MagicMock(), cfg)
        self.plugin.discovery.start = AsyncMock()
        self.plugin.discovery.stop = AsyncMock()
        await self.plugin.loaded_in_mass()

    async def asyncTearDown(self):
        await self.plugin.unload()
        self.tmpdir.cleanup()

    async def test_full_loxone_app_17_3_session_over_websocket_and_http(self):
        async with aiohttp.ClientSession() as session:
            # 1. HTTP Diagnosis works (no HTTP 500!)
            async with session.get(f"http://127.0.0.1:{self.app_port}/audio/cfg/diagnosis") as resp:
                self.assertEqual(resp.status, 200)
                diag = await resp.json()
                self.assertEqual(diag["diagnosis_result"]["zone_to_player"], {"1": "syncgroup_eg", "2": "sonos_wz"})

            # 2. Connect Loxone App WebSocket (remotecontrol protocol)
            async with session.ws_connect(f"ws://127.0.0.1:{self.app_port}/", protocols=("remotecontrol",)) as ws:
                greeting = await ws.receive_str(timeout=3)
                self.assertRegex(greeting, r"^LWSS V ([^ ]*) \| ~API:(.*)~ \| Session-Token: (.*)$")

                # Verify Loxone App 17.3 #469: NO audio_event before secure/authenticate/
                with self.assertRaises(asyncio.TimeoutError):
                    await ws.receive_str(timeout=0.25)

                async def ws_cmd(cmd: str) -> dict:
                    await ws.send_str(cmd)
                    for _ in range(10):
                        msg = json.loads(await ws.receive_str(timeout=3))
                        if msg.get("command") == cmd:
                            return msg
                    raise AssertionError(f"No response received for {cmd}")

                # 3. Auth handshake -> triggers initial audio_event zone snapshot right after authenticate!
                key_resp = await ws_cmd("audio/cfg/getkey/full")
                self.assertIn("BEGIN PUBLIC KEY", key_resp["getkey_result"][0]["pubkey"])
                auth_resp = await ws_cmd("secure/authenticate/admin/enc_key/enc_tok")
                self.assertEqual(auth_resp["authenticate_result"], "authentication successful")

                initial_zones = {}
                for _ in range(2):
                    raw = json.loads(await ws.receive_str(timeout=3))
                    self.assertIn("audio_event", raw)
                    ev = raw["audio_event"][0]
                    initial_zones[ev["playerid"]] = ev
                self.assertEqual(initial_zones[1]["name"], "Erdgeschoss Gruppe")
                self.assertEqual(initial_zones[1]["volume"], 35)
                self.assertEqual(initial_zones[1]["power"], "on")
                self.assertEqual(initial_zones[2]["name"], "Wohnzimmer")
                self.assertEqual(initial_zones[2]["power"], "on")
                self.assertEqual(initial_zones[2]["mode"], "stop")
                self.assertEqual(initial_zones[2]["clientState"], "on")

                # 4. Initial info fetch: NO fake Spotify!
                svcs = await ws_cmd("audio/cfg/getservices")
                self.assertEqual(svcs["getservices_result"], [])
                avail = await ws_cmd("audio/cfg/getavailableservices")
                self.assertEqual(avail["getavailableservices_result"], [])

                # 5. Native Mediathek browse -> play track from album on Speaker Group (Zone 1)
                scan = await ws_cmd("audio/cfg/scanstatus")
                self.assertEqual(scan["scanstatus_result"], [{"scanning": 0}])

                root = await ws_cmd("audio/cfg/getmediafolder/root/0/50")
                self.assertEqual(root["getmediafolder_result"][0]["name"], "Music Assistant")

                albums = await ws_cmd("audio/cfg/getmediafolder/ma:albums/0/50")
                alb_item = albums["getmediafolder_result"][0]["items"][0]
                self.assertEqual(alb_item["name"], "Greatest Hits")
                self.assertIn("size=512", alb_item["coverurl"])
                self.assertTrue(alb_item["hasCover"])

                tracks = await ws_cmd("audio/cfg/getmediafolder/ma:album:10/0/50")
                trk_ap = tracks["getmediafolder_result"][0]["items"][0]["audiopath"]
                self.assertEqual(trk_ap, "library:local:track:100")

                play_lib = await ws_cmd(f"audio/1/library/play/{trk_ap}/parentpath/library:local:album:10/0/noshuffle")
                self.assertIs(play_lib["play_result"], True)
                self.mass.player_queues.play_media.assert_awaited()

                # 6. Native Playlists browse & play
                pls = await ws_cmd("audio/cfg/getplaylists2/lms/nouser/0/0/50")
                pl_item = pls["getplaylists2_result"][0]["items"][0]
                self.assertEqual(pl_item["type"], 11)
                self.assertEqual(pl_item["name"], "Party Mix")
                pl_play = await ws_cmd(f"audio/1/playlist/play/{pl_item['id']}/noshuffle")
                self.assertEqual(pl_play["linein_result"], {"action": "play"})

                # 7. Music Assistant Radio browse & play
                radios_menu = await ws_cmd("audio/cfg/getradios")
                self.assertTrue(len(radios_menu["getradios_result"]) >= 1)
                rad_folder = await ws_cmd("audio/cfg/getservicefolder/custom/nouser/custom/0/50")
                rad_item = rad_folder["getservicefolder_result"][0]["items"][0]
                self.assertEqual(rad_item["name"], "Radio SRF 3")
                rad_play = await ws_cmd(f"audio/1/serviceplay/radio/nouser/{rad_item['audiopath']}/noshuffle")
                self.assertEqual(rad_play["serviceplay_result"], "ok")

                # 8. Grouped volume & playback
                gvol = await ws_cmd("audio/grouped/volume/45/1,2")
                self.assertEqual(
                    gvol["grouped_volume_result"]["players"],
                    [{"playerid": 1, "volume": 45}, {"playerid": 2, "volume": 45}],
                )
                self.mass.players.cmd_group_volume.assert_awaited_with("syncgroup_eg", 45)
                self.mass.players.cmd_volume_set.assert_awaited_with("sonos_wz", 45)

                # 9. Global search pushes real async tickets over WebSocket
                gs = await ws_cmd("audio/cfg/globalsearch/local:track#5|tunein:station#5/Queen")
                unique = gs["globalsearch_result"]["unique"]
                tickets = {}
                for _ in range(10):
                    raw = json.loads(await ws.receive_str(timeout=3))
                    if raw.get("unique") == unique and "globalsearch_result" in raw:
                        tickets[raw["type"]] = raw["globalsearch_result"]
                        if len(tickets) == 2:
                            break
                self.assertIn("local", tickets)
                self.assertIn("tunein", tickets)
                self.assertEqual(tickets["local"]["tracks"]["items"][0]["name"], "Bohemian Rhapsody")
                self.assertEqual(tickets["tunein"]["station"]["items"][0]["name"], "Radio SRF 3")

            # 10. Miniserver WebSocket on msHttp port receives MINISERVER greeting + hw_event + immediate zone snapshot
            async with session.ws_connect(f"ws://127.0.0.1:{self.ms_port}/", protocols=("miniserver",)) as ms_ws:
                ms_greeting = await ms_ws.receive_str(timeout=3)
                self.assertTrue(ms_greeting.startswith("MINISERVER V LWSS V "))
                hw = json.loads(await ms_ws.receive_str(timeout=3))
                self.assertIn("hw_event", hw)
                self.assertEqual(len(hw["hw_event"]), 7)
                ms_zones = {}
                for _ in range(2):
                    raw = json.loads(await ms_ws.receive_str(timeout=3))
                    self.assertIn("audio_event", raw)
                    ms_zones[raw["audio_event"][0]["playerid"]] = raw["audio_event"][0]
                self.assertEqual(set(ms_zones.keys()), {1, 2})

                # Miniserver pairing handshake: info/pairing (-81), wrapped secure/hello, wrapped secure/init
                await ms_ws.send_str("secure/info/pairing")
                p_resp = json.loads(await ms_ws.receive_str(timeout=3))
                self.assertEqual(p_resp["command"], "secure/infopairing")
                self.assertEqual(p_resp["error"], -81)

                await ms_ws.send_str("secure/hello/1792675208/CERTDATA")
                h_resp = json.loads(await ms_ws.receive_str(timeout=3))
                self.assertIn("secure_hello_result", h_resp)
                self.assertEqual(h_resp["secure_hello_result"]["public_key"], "CERTDATA")

                await ms_ws.send_str("secure/init/JWT_TOKEN")
                i_resp = json.loads(await ms_ws.receive_str(timeout=3))
                self.assertIn("secure_init_result", i_resp)
                self.assertIn("jwt", i_resp["secure_init_result"])

                # audio/cfg/ready must immediately re-push hw_event + full audio_event snapshot
                await ms_ws.send_str("audio/cfg/ready")
                r_resp = json.loads(await ms_ws.receive_str(timeout=3))
                self.assertIn("ready_result", r_resp)
                post_ready_hw = json.loads(await ms_ws.receive_str(timeout=3))
                self.assertIn("hw_event", post_ready_hw)
                post_ready_zones = {}
                for _ in range(2):
                    raw = json.loads(await ms_ws.receive_str(timeout=3))
                    self.assertIn("audio_event", raw)
                    post_ready_zones[raw["audio_event"][0]["playerid"]] = raw["audio_event"][0]
                self.assertEqual(set(post_ready_zones.keys()), {1, 2})


if __name__ == "__main__":
    unittest.main()
