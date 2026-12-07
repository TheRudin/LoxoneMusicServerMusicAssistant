"""Integration tests for Loxone protocol handlers (Loxone App 17.3.0 schema compliance)."""

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path

from loxone_musicserver.config import ServerConfig
from loxone_musicserver.loxone.codec import BASE_PLAYLIST, encode_loxone_id
from loxone_musicserver.loxone.crypto import LoxoneCrypto
from loxone_musicserver.loxone.handlers.config_handlers import ConfigHandlers
from loxone_musicserver.loxone.handlers.favorite_handlers import (
    FavoriteHandlers,
    RoomFavoritesStore,
    extract_service_play_media,
    to_loxone_library_audiopath,
    to_ma_uri,
)
from loxone_musicserver.loxone.handlers.group_handlers import GroupHandlers
from loxone_musicserver.loxone.handlers.queue_handlers import QueueHandlers
from loxone_musicserver.loxone.handlers.secure_handlers import SecureHandlers
from loxone_musicserver.loxone.handlers.zone_handlers import ZoneHandlers
from loxone_musicserver.loxone.responses import serialize_result
from loxone_musicserver.loxone.websocket import LoxoneZoneState


class TestHandlers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config = ServerConfig(data_dir=Path(self.tmpdir.name))
        self.crypto = LoxoneCrypto()
        self.secure = SecureHandlers("TEST_SERIAL_123")
        self.cfg = ConfigHandlers(self.config, self.crypto)

    def tearDown(self):
        self.tmpdir.cleanup()

    async def test_secure_endpoints(self):
        res_hello = await self.secure.hello("secure/hello/test_pub_key")
        self.assertEqual(res_hello.name, "secure_hello")
        self.assertEqual(res_hello.payload["public_key"], "test_pub_key")
        self.assertFalse(res_hello.raw)
        parsed_hello = json.loads(serialize_result(res_hello))
        self.assertIn("secure_hello_result", parsed_hello)
        self.assertEqual(parsed_hello["secure_hello_result"]["command"], "secure/hello")

        res_hello_ts = await self.secure.hello("secure/hello/1792675208/LS0tLS1CRUdJTi/BDRVJUSUZJQ0FURS...")
        self.assertEqual(res_hello_ts.payload["public_key"], "LS0tLS1CRUdJTi/BDRVJUSUZJQ0FURS...")
        self.assertEqual(res_hello_ts.payload["error"], 0)

        res_info = await self.secure.info_pairing("secure/info/pairing")
        self.assertEqual(res_info.payload["master"], "TEST_SERIAL_123")
        self.assertEqual(res_info.payload["error"], -81)
        self.assertTrue(res_info.raw)

        sec_unpaired = SecureHandlers("")
        res_unpaired = await sec_unpaired.info_pairing("secure/info/pairing")
        self.assertEqual(res_unpaired.payload["error"], -81)

        res_auth = await self.secure.authenticate("secure/authenticate/admin/token123")
        self.assertEqual(res_auth.payload, "authentication successful")
        self.assertIn('"authenticate_result": "authentication successful"', serialize_result(res_auth))

        res_init = await self.secure.init("secure/init")
        self.assertEqual(res_init.name, "secure_init")
        self.assertFalse(res_init.raw)
        parsed_init = json.loads(serialize_result(res_init))
        self.assertIn("secure_init_result", parsed_init)
        self.assertIn("jwt", parsed_init["secure_init_result"])

        res_forget = await self.secure.forget("secure/forget/tok123")
        self.assertEqual(res_forget.name, "secure_forget")
        parsed_forget = json.loads(serialize_result(res_forget))
        self.assertEqual(parsed_forget["secure_forget_result"]["error"], 0)

    def test_uri_conversions(self):
        self.assertEqual(to_loxone_library_audiopath("library://track/42"), "library:local:track:42")
        self.assertEqual(to_loxone_library_audiopath("library://album/7"), "library:local:album:7")
        self.assertEqual(to_ma_uri("library:local:track:42"), "library://track/42")
        self.assertEqual(to_ma_uri("ma:album:7"), "library://album/7")
        self.assertEqual(to_ma_uri("library://radio/3"), "library://radio/3")
        self.assertEqual(to_ma_uri("http://stream.example.com/live.mp3"), "http://stream.example.com/live.mp3")

    async def test_config_endpoints_and_setconfig(self):
        res_key = await self.cfg.get_key("audio/cfg/getkey")
        self.assertEqual(res_key.payload[0]["exp"], 65537)

        res_ready = await self.cfg.ready("audio/cfg/ready")
        self.assertIn("session", res_ready.payload)

        res_ident = await self.cfg.identify("audio/cfg/identify")
        self.assertEqual(res_ident.payload["mac"], self.config.clean_mac)

        sample_config = [
            {
                self.config.clean_mac: {
                    "uuid": "14f3b890-023a-11ee-be56-0242ac120002",
                    "name": "Audioserver 101",
                    "ip": "192.168.1.107",
                    "master": "504F94D01A6D",
                    "players": [],
                }
            }
        ]
        b64 = base64.b64encode(json.dumps(sample_config).encode("utf-8")).decode("utf-8")
        res = await self.cfg.set_config(f"audio/cfg/setconfig/{b64}")
        self.assertIsNotNone(res.payload["crc32"])
        self.assertEqual(self.config.uuid, "14f3b890-023a-11ee-be56-0242ac120002")
        self.assertEqual(self.config.master_serial, "504F94D01A6D")

        res_restart = await self.cfg.restart("audio/cfg/restart")
        self.assertEqual(res_restart.payload, "restart")

        # Miniserver 17.3 sends playername as {"players": [{"playerid": 3, "name": "..."}]}
        pn_b64 = base64.b64encode(
            json.dumps({"players": [{"playerid": 3, "name": "Audio Wohnzimmer"}, {"playerid": 4, "name": "Audio Flur OG"}]}).encode("utf-8")
        ).decode("utf-8")
        res_pn = await self.cfg.player_name(f"audio/cfg/playername/{pn_b64}")
        self.assertTrue(res_pn.payload["success"])
        self.assertEqual(self.config.loxone_player_names[3], "Audio Wohnzimmer")
        self.assertEqual(self.config.loxone_player_names[4], "Audio Flur OG")

        res_hc = await self.cfg.healthcheck("audio/cfg/healthcheck/123")
        self.assertIn("healthcheck_response", json.loads(serialize_result(res_hc)))
        res_mac = await self.cfg.mac("audio/cfg/mac")
        self.assertEqual(res_mac.payload, [self.config.clean_mac])

    async def test_zone_commands_loxone_17_3_schemas(self):
        calls = []

        async def send_cmd(zid, action, param):
            calls.append((zid, action, param))

        state = LoxoneZoneState(playerid=1, name="Wohnzimmer", volume=40, time=65, plshuffle=0)
        zh = ZoneHandlers(lambda zid: state if zid == 1 else None, send_cmd)

        res_play = await zh.dynamic_command("audio/1/play")
        self.assertEqual(res_play.name, "play")
        self.assertIs(res_play.payload, True)

        res_pause = await zh.dynamic_command("audio/1/pause")
        self.assertEqual(res_pause.name, "pause")
        self.assertIs(res_pause.payload, True)

        res_vol_rel = await zh.dynamic_command("audio/1/volume/+5")
        self.assertEqual(res_vol_rel.name, "volume")
        self.assertIs(res_vol_rel.payload, True)
        self.assertEqual(calls[-1], (1, "volume", 45))

        res_vol_zero = await zh.dynamic_command("audio/1/volume/0")
        self.assertIs(res_vol_zero.payload, True)
        self.assertEqual(calls[-1], (1, "volume", 0))

        res_seek = await zh.dynamic_command("audio/1/position/120")
        self.assertEqual(res_seek.name, "position")
        self.assertEqual(res_seek.payload, [{"position": 120}])
        self.assertEqual(calls[-1], (1, "seek", 120))

        res_pos_read = await zh.dynamic_command("audio/1/position")
        self.assertEqual(res_pos_read.payload, [{"position": 65}])

        res_rep = await zh.dynamic_command("audio/1/repeat/3")
        self.assertEqual(res_rep.name, "repeat")
        self.assertEqual(res_rep.payload, {"repeat": 3})

        res_shuf = await zh.dynamic_command("audio/1/shuffle/enable")
        self.assertEqual(res_shuf.name, "shuffle")
        self.assertEqual(res_shuf.payload, {"shuffle": True})

        res_next = await zh.dynamic_command("audio/1/queueplus")
        self.assertEqual(res_next.name, "queueplus")
        self.assertEqual(res_next.payload, {"action": "queueplus"})

        res_recent = await zh.get_recent("audio/1/recent")
        self.assertEqual(res_recent.name, "recent")
        self.assertIn("items", res_recent.payload)
        self.assertIn("ts", res_recent.payload)

        res_eq = await zh.get_eq("audio/cfg/geteq/1")
        self.assertEqual(len(res_eq.payload), 10)
        self.assertEqual(res_eq.payload[0]["low"], -10)

    async def test_group_handlers_schemas(self):
        calls = []

        async def send_cmd(zid, action, param):
            calls.append((zid, action, param))

        states = {
            1: LoxoneZoneState(playerid=1, name="Wohnzimmer", volume=30),
            2: LoxoneZoneState(playerid=2, name="Küche", volume=40),
        }
        gh = GroupHandlers(lambda zid: states.get(zid), send_cmd)

        res_play = await gh.grouped_playback("audio/grouped/play/1,2")
        self.assertEqual(res_play.name, "grouped_play")
        self.assertEqual(
            res_play.payload,
            {"players": [{"playerid": 1, "mode": "play"}, {"playerid": 2, "mode": "play"}]},
        )

        res_vol = await gh.grouped_volume("audio/grouped/volume/50/1,2")
        self.assertEqual(res_vol.name, "grouped_volume")
        self.assertEqual(
            res_vol.payload,
            {"players": [{"playerid": 1, "volume": 50}, {"playerid": 2, "volume": 50}]},
        )

        res_dg = await gh.dynamic_group_update("audio/cfg/dgroup/update/new/1,2")
        self.assertEqual(res_dg.name, "dgroup_update")
        self.assertIn("id", res_dg.payload)

    async def test_queue_handlers_schemas(self):
        actions = []

        async def get_q(zid, start, limit):
            return {
                "id": str(zid),
                "items": [
                    {
                        "unique_id": "qi_1",
                        "audiopath": "library:local:track:1",
                        "qindex": 0,
                        "audiotype": 0,
                        "title": "Song 1",
                        "artist": "Artist",
                        "album": "Album",
                        "duration": 200,
                        "coverurl": "http://192.168.1.10:8095/imageproxy/abc",
                    }
                ],
                "shuffle": False,
                "start": start,
                "totalitems": 1,
            }

        async def ctrl_q(zid, cmd, param):
            actions.append((zid, cmd, param))

        qh = QueueHandlers(get_q, ctrl_q)
        res_get = await qh.get_queue("audio/1/getqueue/0/50")
        self.assertEqual(res_get.name, "getqueue")
        self.assertEqual(res_get.payload[0]["items"][0]["unique_id"], "qi_1")
        self.assertIn("shuffle", res_get.payload[0])

        res_play = await qh.queue_play("audio/1/queue/play/qi_1")
        self.assertEqual(res_play.name, "queue")
        self.assertEqual(res_play.payload, {"play": "qi_1"})

        res_rem = await qh.queue_remove("audio/1/queue/remove/qi_1")
        self.assertEqual(res_rem.name, "remove")
        self.assertEqual(res_rem.payload, {"deleted": "qi_1"})

        res_clr = await qh.queue_clear("audio/1/queue/clear")
        self.assertEqual(res_clr.name, "clear")
        self.assertEqual(res_clr.payload, "ok")

    async def test_native_mediathek_playlists_radios_and_favorites(self):
        played = []

        async def get_radios():
            return [
                {
                    "id": "1",
                    "name": "SRF 3",
                    "station": "SRF 3",
                    "coverurl": "http://192.168.1.10:8095/imageproxy/srf3",
                    "audiopath": "library://radio/1",
                    "favorite": True,
                }
            ]

        async def get_playlists(limit=50, offset=0):
            return [
                {
                    "id": "10",
                    "name": "Chillout",
                    "totalitems": 12,
                    "coverurl": "http://192.168.1.10:8095/imageproxy/pl10",
                    "audiopath": "library://playlist/10",
                }
            ]

        async def get_albums(limit=50, offset=0):
            return [
                {
                    "id": "100",
                    "name": "Abbey Road",
                    "artist": "The Beatles",
                    "coverurl": "http://192.168.1.10:8095/imageproxy/alb100",
                    "audiopath": "library://album/100",
                }
            ]

        async def get_artists(limit=50, offset=0):
            return [
                {
                    "id": "200",
                    "name": "The Beatles",
                    "coverurl": "http://192.168.1.10:8095/imageproxy/art200",
                    "audiopath": "library://artist/200",
                }
            ]

        async def get_album_tracks(album_id):
            return [
                {
                    "id": "501",
                    "name": "Come Together",
                    "title": "Come Together",
                    "artist": "The Beatles",
                    "album": "Abbey Road",
                    "duration": 259,
                    "audiopath": "library://track/501",
                    "coverurl": "http://192.168.1.10:8095/imageproxy/alb100",
                }
            ]

        async def get_playlist_tracks(playlist_id):
            return [
                {
                    "id": "601",
                    "name": "Sunset",
                    "title": "Sunset",
                    "artist": "Artist",
                    "album": "Chill",
                    "duration": 180,
                    "audiopath": "library://track/601",
                    "coverurl": "http://192.168.1.10:8095/imageproxy/pl10",
                }
            ]

        async def play_media(zid, media, parent=None, shuffle=None):
            played.append((zid, media, parent, shuffle))

        fav_store = RoomFavoritesStore(Path(self.tmpdir.name))
        fh = FavoriteHandlers(
            get_radios=get_radios,
            get_playlists=get_playlists,
            play_media=play_media,
            get_albums=get_albums,
            get_artists=get_artists,
            get_album_tracks=get_album_tracks,
            get_playlist_tracks=get_playlist_tracks,
            favorites_store=fav_store,
        )

        # 1. NO fake Spotify service!
        res_svcs = await fh.get_services("audio/cfg/getservices")
        self.assertEqual(res_svcs.payload, [])
        res_avail = await fh.get_available_services("audio/cfg/getavailableservices")
        self.assertEqual(res_avail.payload, [])

        # 2. Scanstatus conforms to Loxone 17.3 ([{scanning: 0}])
        res_scan = await fh.scan_status("audio/cfg/scanstatus")
        self.assertEqual(res_scan.payload, [{"scanning": 0}])

        # 3. Native Mediathek root -> categories
        res_root = await fh.get_media_folder("audio/cfg/getmediafolder/root/0/50")
        self.assertEqual(res_root.name, "getmediafolder")
        root_items = res_root.payload[0]["items"]
        root_ids = [it["id"] for it in root_items]
        self.assertIn("ma:artists", root_ids)
        self.assertIn("ma:albums", root_ids)
        self.assertIn("ma:playlists", root_ids)
        self.assertIn("ma:tracks", root_ids)
        self.assertTrue(all(it["type"] in (1, 2) for it in root_items))

        # 4. Native Mediathek albums -> album tracks -> library/play
        res_albums = await fh.get_media_folder("audio/cfg/getmediafolder/ma:albums/0/50")
        self.assertEqual(res_albums.payload[0]["items"][0]["id"], "ma:album:100")

        res_tracks = await fh.get_media_folder("audio/cfg/getmediafolder/ma:album:100/0/50")
        track_item = res_tracks.payload[0]["items"][0]
        self.assertEqual(track_item["type"], 2)
        self.assertEqual(track_item["audiopath"], "library:local:track:501")

        res_lib_play = await fh.library_play(
            "audio/1/library/play/library:local:track:501/parentpath/library:local:album:100/0/noshuffle"
        )
        self.assertEqual(res_lib_play.name, "play")
        self.assertIs(res_lib_play.payload, True)
        self.assertEqual(played[-1], (1, "library://track/501", "library://album/100", False))

        # 5. Native Playlists (getplaylists2/lms/nouser/0/0/50 -> drill down -> playlist/play)
        res_pl = await fh.get_playlists("audio/cfg/getplaylists2/lms/nouser/0/0/50")
        self.assertEqual(res_pl.name, "getplaylists2")
        pl_entry = res_pl.payload[0]["items"][0]
        self.assertEqual(pl_entry["type"], 11)
        self.assertEqual(pl_entry["name"], "Chillout")

        res_pl_tracks = await fh.get_playlists(f"audio/cfg/getplaylists2/lms/nouser/{pl_entry['id']}/0/50")
        self.assertEqual(res_pl_tracks.payload[0]["items"][0]["type"], 2)
        self.assertEqual(res_pl_tracks.payload[0]["items"][0]["title"], "Sunset")

        res_pl_play = await fh.playlist_play(f"audio/1/playlist/play/{pl_entry['id']}/noshuffle")
        self.assertEqual(res_pl_play.name, "linein")
        self.assertEqual(res_pl_play.payload, {"action": "play"})
        self.assertEqual(played[-1], (1, "library://playlist/10", None, False))

        # 6. Clean Radios (from MA only)
        res_radios = await fh.get_radios("audio/cfg/getradios")
        self.assertTrue(all({"name", "icon", "cmd", "root"} <= set(r.keys()) for r in res_radios.payload))

        res_rad_folder = await fh.get_service_folder("audio/cfg/getservicefolder/custom/nouser/custom/0/50")
        self.assertEqual(len(res_rad_folder.payload[0]["items"]), 1)
        self.assertEqual(res_rad_folder.payload[0]["items"][0]["name"], "SRF 3")

        res_sp = await fh.service_play("audio/1/serviceplay/radio/nouser/library://radio/1/noshuffle")
        self.assertEqual(res_sp.name, "serviceplay")
        self.assertEqual(res_sp.payload, "ok")
        self.assertEqual(played[-1], (1, "library://radio/1", None, False))

        # 7. Persistent Room Favorites
        res_add = await fh.room_favs_action("audio/cfg/roomfavs/1/add/Mein%20Radio/library://radio/1")
        self.assertEqual(res_add.name, "roomfavs_add")
        fav_id = res_add.payload["id"]

        res_get_favs = await fh.get_room_favs("audio/cfg/getroomfavs/1/0/50")
        self.assertEqual(res_get_favs.payload[0]["totalitems"], 1)
        self.assertEqual(res_get_favs.payload[0]["items"][0]["name"], "Mein Radio")
        self.assertIs(res_get_favs.payload[0]["items"][0]["plus"], True)

        res_fav_play = await fh.room_fav_play(f"audio/1/roomfav/play/{fav_id}")
        self.assertEqual(res_fav_play.payload, [{"playerid": 1, "playing_slot": fav_id}])
        self.assertEqual(played[-1], (1, "library://radio/1", None, None))

        # 8. Global search describe has NO fake spotify
        res_desc = await fh.global_search_describe("audio/cfg/globalsearch/describe")
        self.assertNotIn("spotify", res_desc.payload)
        self.assertIn("local", res_desc.payload)
        self.assertIn("tunein", res_desc.payload)


if __name__ == "__main__":
    unittest.main()
