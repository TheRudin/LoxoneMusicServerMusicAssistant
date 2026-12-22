"""Unit tests for native Music Assistant provider package (Speaker Groups, Mediathek, Radios, Diagnostics)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent / "providers"))

import loxone
from loxone import LoxonePlugin, get_config_entries, setup
from loxone.responses import serialize_result


def _make_mock_player(
    player_id: str,
    name: str,
    player_type: str = "player",
    volume_level=40,
    group_volume=None,
    group_members=None,
    hide_in_ui: bool = False,
    enabled: bool = True,
    available: bool = True,
    powered: bool = True,
    playback_state: str = "idle",
):
    p = MagicMock()
    p.player_id = player_id
    p.display_name = name
    p.name = name
    p.type = player_type
    p.volume_level = volume_level
    p.group_volume = group_volume
    p.group_members = group_members or []
    p.static_group_members = group_members or []
    p.synced_to = None
    p.hide_in_ui = hide_in_ui
    p.enabled = enabled
    p.available = available
    p.powered = powered
    p.playback_state = playback_state
    p.provider = MagicMock(instance_id="sonos_1")
    return p


class TestNativeLoxoneProvider(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.mock_mass = MagicMock()
        self.mock_mass.storage_path = self.tmpdir.name
        self.mock_mass.subscribe = MagicMock(return_value=lambda: None)

        # Metadata image proxy mock
        self.mock_mass.metadata = MagicMock()
        self.mock_mass.metadata.get_image_url = MagicMock(
            side_effect=lambda img, size=500, prefer_proxy=True: (
                f"http://192.168.1.10:8095/imageproxy/{getattr(img, 'path', 'cover')}?size={size}&fmt=jpeg"
            )
        )

        # Players: 1 Speaker Group, 2 normal Players, 1 Protocol Player (must be excluded!), 1 Hidden player (excluded!)
        self.p_group = _make_mock_player(
            "syncgroup_eg",
            "Erdgeschoss",
            player_type="group",
            volume_level=None,
            group_volume=35,
            group_members=["sonos_wz", "sonos_kueche"],
        )
        self.p_wz = _make_mock_player("sonos_wz", "Wohnzimmer", player_type="player", volume_level=40)
        self.p_kueche = _make_mock_player("sonos_kueche", "Küche", player_type="player", volume_level=25)
        self.p_proto = _make_mock_player("airplay_wz", "Wohnzimmer (AirPlay)", player_type="protocol", volume_level=20)
        self.p_hidden = _make_mock_player("hidden_dev", "Hidden Mac", player_type="player", hide_in_ui=True)

        self.all_players = [self.p_group, self.p_wz, self.p_kueche, self.p_proto, self.p_hidden]
        self.mock_mass.players = MagicMock()
        self.mock_mass.players.all_players = MagicMock(return_value=self.all_players)
        self.mock_mass.players.get_player = MagicMock(
            side_effect=lambda pid: next((p for p in self.all_players if p.player_id == pid), None)
        )
        self.mock_mass.players.cmd_power = AsyncMock()
        self.mock_mass.players.cmd_play = AsyncMock()
        self.mock_mass.players.cmd_pause = AsyncMock()
        self.mock_mass.players.cmd_stop = AsyncMock()
        self.mock_mass.players.cmd_volume_set = AsyncMock()
        self.mock_mass.players.cmd_group_volume = AsyncMock()
        self.mock_mass.players.cmd_volume_mute = AsyncMock()
        self.mock_mass.players.cmd_group_volume_mute = AsyncMock()
        self.mock_mass.players.cmd_group_many = AsyncMock()

        self.mock_mass.player_queues = MagicMock()
        self.mock_mass.player_queues.get_active_queue = MagicMock(return_value=None)
        self.mock_mass.player_queues.get_player_active_queue = MagicMock(return_value=None)
        self.mock_mass.player_queues.get_queue = MagicMock(return_value=None)
        self.mock_mass.player_queues.get = MagicMock(return_value=None)
        self.mock_mass.player_queues.play_media = AsyncMock()
        self.mock_mass.player_queues.next = AsyncMock()
        self.mock_mass.player_queues.previous = AsyncMock()
        self.mock_mass.player_queues.seek = AsyncMock()
        self.mock_mass.player_queues.set_repeat = AsyncMock()
        self.mock_mass.player_queues.set_shuffle = AsyncMock()
        self.mock_mass.player_queues.play_index = AsyncMock()
        self.mock_mass.player_queues.clear = MagicMock()  # Synchronous in MA 2.10!
        self.mock_mass.player_queues.delete_item = MagicMock()  # Synchronous in MA 2.10!
        self.mock_mass.player_queues.get_queue_items = MagicMock(return_value=[])  # Synchronous in MA 2.10!
        self.mock_mass.player_queues.__iter__ = MagicMock(return_value=iter([]))

        self.mock_manifest = MagicMock()
        self.mock_config = MagicMock()
        self.mock_config.get_value.return_value = None

    async def asyncTearDown(self):
        self.tmpdir.cleanup()

    async def test_config_entries_include_speaker_groups_and_exclude_protocols(self):
        # Module-level hook (used by MA 2.10 config flow)
        entries = await get_config_entries(self.mock_mass)
        zone1 = next(e for e in entries if getattr(e, "key", "") == "zone_1_player")
        option_vals = [opt.value for opt in zone1.options]
        option_titles = [opt.title for opt in zone1.options]

        # Speaker Group is present and clearly labeled FIRST after disabled/auto
        self.assertIn("syncgroup_eg", option_vals)
        self.assertIn("sonos_wz", option_vals)
        self.assertIn("sonos_kueche", option_vals)
        self.assertTrue(any("[Speaker Group] Erdgeschoss" in t for t in option_titles))

        # Protocol & hidden players are excluded!
        self.assertNotIn("airplay_wz", option_vals)
        self.assertNotIn("hidden_dev", option_vals)

        # Zones 1..4 default auto, Zones 5..12 default disabled
        zone5 = next(e for e in entries if getattr(e, "key", "") == "zone_5_player")
        self.assertEqual(zone1.default_value, "auto")
        self.assertEqual(zone5.default_value, "disabled")

    async def test_deployed_stereo_extensions_are_reported_and_persisted(self):
        from loxone.config import ServerConfig
        from loxone.handlers.config_handlers import ConfigHandlers
        from loxone.websocket import LoxoneWebSocketNotifier
        from loxone_musicserver.config import ServerConfig as StandaloneConfig
        from loxone_musicserver.loxone.handlers.config_handlers import ConfigHandlers as StandaloneHandlers
        from loxone_musicserver.loxone.websocket import LoxoneWebSocketNotifier as StandaloneNotifier

        base_mac = "AABBCCDDEEFF"
        first = "AABBCCDDEF00"
        second = "AABBCCDDEF01"
        entries = [
            {"serial": "aa:bb:cc:dd:ef:00", "name": "First"},
            {"serial": second},
            {"serial": base_mac},
            {"serial": "invalid"},
        ]
        implementations = (
            (ServerConfig, ConfigHandlers, LoxoneWebSocketNotifier),
            (StandaloneConfig, StandaloneHandlers, StandaloneNotifier),
        )
        for config_type, handlers_type, notifier_type in implementations:
            with self.subTest(implementation=config_type.__module__):
                data_dir = Path(self.tmpdir.name) / config_type.__module__
                data_dir.mkdir()
                state = {"crc32": "old-crc", "slot_to_loxone_id": {"1": 30}}
                (data_dir / "loxone_state.json").write_text(json.dumps(state), encoding="utf-8")
                config = config_type(mac_address=base_mac, data_dir=data_dir)
                handlers = handlers_type(config, MagicMock())
                reply = await handlers.get_config("audio/cfg/getconfig")
                self.assertIsNone(reply.payload["crc32"])

                project = {base_mac: {"extensions": entries}}
                reply = await handlers.set_config("audio/cfg/setconfig", payload=json.dumps(project).encode())
                expected = [
                    {"type": 3, "subtype": 0, "id": 1, "mac": first, "version": config.firmware_version_number, "name": "First"},
                    {"type": 3, "subtype": 0, "id": 2, "mac": second, "version": config.firmware_version_number},
                ]
                self.assertEqual(reply.payload["extensions"], expected)

                restarted = config_type(mac_address=base_mac, data_dir=data_dir)
                handlers = handlers_type(restarted, MagicMock())
                reply = await handlers.get_config("audio/cfg/getconfig")
                self.assertEqual(reply.payload["extensions"], expected)
                self.assertIsNotNone(reply.payload["crc32"])
                notifier = notifier_type(restarted, lambda: [])
                online_channels = {
                    event["client_id"]
                    for event in notifier._build_hw_events()
                    if event["event_id"] == 2104 and event["value"] == 1
                }
                self.assertEqual(online_channels, {f"{mac}#{channel}" for mac in (first, second) for channel in (1, 2)})

                project[base_mac]["extensions"] = []
                await handlers.set_config("audio/cfg/setconfig", payload=json.dumps(project).encode())
                self.assertEqual((await handlers.get_config("audio/cfg/getconfig")).payload["extensions"], [])
                self.assertEqual({event["client_id"] for event in notifier._build_hw_events()}, {f"{base_mac}#1"})

    async def test_speaker_group_mapping_and_group_volume_control(self):
        cfg_vals = {
            "zone_1_player": "syncgroup_eg",
            "zone_2_player": "sonos_wz",
            "zone_3_player": "disabled",
            "zone_4_player": "disabled",
        }
        self.mock_config.get_value.side_effect = lambda k: cfg_vals.get(k)

        plugin = await setup(self.mock_mass, self.mock_manifest, self.mock_config)
        plugin.server.start = AsyncMock()
        plugin.server.stop = AsyncMock()
        plugin.discovery.start = AsyncMock()
        plugin.discovery.stop = AsyncMock()

        await plugin.loaded_in_mass()

        # Exactly 2 mapped zones (Speaker Group + Wohnzimmer); protocol/disabled excluded
        self.assertEqual(plugin.zone_to_player, {1: "syncgroup_eg", 2: "sonos_wz"})
        # Group volume (35) was read from group_volume even though volume_level was None!
        self.assertEqual(plugin.zone_states[1].volume, 35)
        self.assertEqual(plugin.zone_states[2].volume, 40)

        # Setting volume on Speaker Group zone calls cmd_group_volume
        res_gvol = await plugin.router.dispatch("audio/1/volume/55")
        self.assertEqual(res_gvol.name, "volume")
        self.assertIs(res_gvol.payload, True)
        self.mock_mass.players.cmd_group_volume.assert_awaited_once_with("syncgroup_eg", 55)

        # Setting volume to 0 on normal player works cleanly (not ignored!)
        res_pvol = await plugin.router.dispatch("audio/2/volume/0")
        self.assertIs(res_pvol.payload, True)
        self.mock_mass.players.cmd_volume_set.assert_awaited_once_with("sonos_wz", 0)
        self.assertEqual(plugin.zone_states[2].volume, 0)

        # Repeat / shuffle / seek / next / previous all call real MA 2.10 player_queues methods
        await plugin.router.dispatch("audio/1/queueplus")
        self.mock_mass.player_queues.next.assert_awaited_once_with("syncgroup_eg")
        await plugin.router.dispatch("audio/1/queueminus")
        self.mock_mass.player_queues.previous.assert_awaited_once_with("syncgroup_eg")
        await plugin.router.dispatch("audio/1/position/90")
        self.mock_mass.player_queues.seek.assert_awaited_once_with("syncgroup_eg", 90)
        await plugin.router.dispatch("audio/1/shuffle/enable")
        self.mock_mass.player_queues.set_shuffle.assert_awaited_once()
        await plugin.router.dispatch("audio/1/repeat/1")
        self.mock_mass.player_queues.set_repeat.assert_awaited_once()

        await plugin.unload()

    async def test_music_assistant_radio_singular_controller_no_hardcoded_stations(self):
        # Empty MA radio library -> MUST return empty list (NO hardcoded Swiss/German stations!)
        self.mock_mass.music = MagicMock()
        self.mock_mass.music.radio = MagicMock()
        self.mock_mass.music.radio.library_items = AsyncMock(return_value=[])
        del self.mock_mass.music.radios  # Ensure singular `radio` is used!

        plugin = LoxonePlugin(self.mock_mass, self.mock_manifest, self.mock_config)
        plugin._register_routes()

        res_empty = await plugin.router.dispatch("audio/cfg/getservicefolder/custom/nouser/custom/0/50")
        self.assertEqual(res_empty.payload[0]["items"], [])

        # Now add real MA radio stations
        r1 = MagicMock(item_id="101", uri="library://radio/101", favorite=False, image=MagicMock(path="r24"))
        r1.name = "Radio 24"
        r2 = MagicMock(item_id="102", uri="library://radio/102", favorite=True, image=MagicMock(path="srf3"))
        r2.name = "SRF 3"
        self.mock_mass.music.radio.library_items = AsyncMock(return_value=[r1, r2])

        res_all = await plugin.router.dispatch("audio/cfg/getservicefolder/custom/nouser/custom/0/50")
        items = res_all.payload[0]["items"]
        self.assertEqual(len(items), 2)
        # Favorites sorted first, real MA imageproxy URL!
        self.assertEqual(items[0]["name"], "SRF 3")
        self.assertIn("imageproxy/srf3", items[0]["coverurl"])
        self.assertNotIn("github", items[0]["coverurl"])

        # Radio-Favoriten (local) returns only favorites
        res_favs = await plugin.router.dispatch("audio/cfg/getservicefolder/local/nouser/local/0/50")
        self.assertEqual(len(res_favs.payload[0]["items"]), 1)
        self.assertEqual(res_favs.payload[0]["items"][0]["name"], "SRF 3")

    async def test_sync_queue_items_and_diagnosis_never_crash_500(self):
        qi = MagicMock()
        qi.queue_item_id = "q_001"
        qi.uri = "library://track/77"
        qi.name = "Bohemian Rhapsody"
        qi.duration = 354
        qi.image = MagicMock(path="queen_img")
        qi.media_item = MagicMock(
            media_type="track",
            uri="library://track/77",
            artists=[MagicMock()],
            album=MagicMock(),
            image=None,
        )
        qi.media_item.name = "Bohemian Rhapsody"
        qi.media_item.artists[0].name = "Queen"
        qi.media_item.album.name = "A Night at the Opera"

        self.mock_mass.player_queues.get_queue_items = MagicMock(return_value=[qi])

        plugin = LoxonePlugin(self.mock_mass, self.mock_manifest, self.mock_config)
        plugin.server.start = AsyncMock()
        plugin.discovery.start = AsyncMock()
        await plugin.loaded_in_mass()

        # Sync get_queue_items works without TypeError!
        res_q = await plugin.router.dispatch("audio/1/getqueue/0/50")
        q_item = res_q.payload[0]["items"][0]
        self.assertEqual(q_item["unique_id"], "q_001")
        self.assertEqual(q_item["audiopath"], "library:local:track:77")
        self.assertEqual(q_item["artist"], "Queen")
        self.assertEqual(q_item["album"], "A Night at the Opera")

        # Sync clear & delete_item work without TypeError!
        res_clr = await plugin.router.dispatch("audio/1/queue/clear")
        self.assertEqual(res_clr.payload, "ok")
        self.mock_mass.player_queues.clear.assert_called_once()

        # Grouped playback does NOT get hijacked by alert handler!
        res_gp = await plugin.router.dispatch("audio/grouped/play/1,2")
        self.assertEqual(res_gp.name, "grouped_play")
        self.assertEqual(len(res_gp.payload["players"]), 2)

        # Diagnosis serializes cleanly to JSON even when player.provider is a Provider object!
        res_diag = await plugin.router.dispatch("audio/cfg/diagnosis")
        serialized = serialize_result(res_diag)
        parsed = json.loads(serialized)
        self.assertIn("diagnosis_result", parsed)
        self.assertEqual(parsed["diagnosis_result"]["ma_players"][0]["provider"], "sonos_1")

    async def test_no_fake_spotify_and_native_mediathek_works(self):
        alb = MagicMock(item_id="10", uri="library://album/10", image=MagicMock(path="alb10"))
        alb.name = "Dark Side of the Moon"
        art_obj = MagicMock()
        art_obj.name = "Pink Floyd"
        alb.artists = [art_obj]

        self.mock_mass.music = MagicMock()
        self.mock_mass.music.albums.library_items = AsyncMock(return_value=[alb])
        self.mock_mass.music.albums.library_count = AsyncMock(return_value=1)
        self.mock_mass.music.artists.library_count = AsyncMock(return_value=1)
        self.mock_mass.music.tracks.library_count = AsyncMock(return_value=10)
        self.mock_mass.music.playlists.library_count = AsyncMock(return_value=2)
        self.mock_mass.music.audiobooks.library_count = AsyncMock(return_value=0)
        self.mock_mass.music.podcasts.library_count = AsyncMock(return_value=0)

        plugin = LoxonePlugin(self.mock_mass, self.mock_manifest, self.mock_config)
        plugin._register_routes()

        # No fake Spotify!
        self.assertEqual((await plugin.router.dispatch("audio/cfg/getservices")).payload, [])
        self.assertEqual((await plugin.router.dispatch("audio/cfg/getavailableservices")).payload, [])

        # Native Mediathek
        res_root = await plugin.router.dispatch("audio/cfg/getmediafolder/root/0/50")
        self.assertEqual(res_root.payload[0]["name"], "Music Assistant")

        res_albs = await plugin.router.dispatch("audio/cfg/getmediafolder/ma:albums/0/50")
        self.assertEqual(res_albs.payload[0]["items"][0]["name"], "Dark Side of the Moon")
        self.assertEqual(res_albs.payload[0]["items"][0]["artist"], "Pink Floyd")
        self.assertIn("imageproxy/alb10", res_albs.payload[0]["items"][0]["coverurl"])

    async def test_setconfig_rebinds_non_sequential_loxone_player_ids(self):
        import base64

        cfg_vals = {
            "zone_1_player": "syncgroup_eg",
            "zone_2_player": "sonos_wz",
            "zone_3_player": "disabled",
            "zone_4_player": "disabled",
        }
        self.mock_config.get_value.side_effect = lambda k: cfg_vals.get(k)

        plugin = await setup(self.mock_mass, self.mock_manifest, self.mock_config)
        plugin.server.start = AsyncMock()
        plugin.server.stop = AsyncMock()
        plugin.discovery.start = AsyncMock()
        plugin.discovery.stop = AsyncMock()
        await plugin.loaded_in_mass()

        # Before setconfig: default slot IDs 1 & 2
        self.assertEqual(plugin.zone_to_player, {1: "syncgroup_eg", 2: "sonos_wz"})

        # Loxone Miniserver deploys setconfig where Stereo Output 1 is Player-ID 3 and Output 2 is Player-ID 4!
        mac = plugin.server_config.clean_mac
        setcfg_payload = [
            {
                mac: {
                    "uuid": "217e0459-0236-9547-ffffed57184a04d2",
                    "name": "Audioserver 4132",
                    "ip": "192.168.1.107",
                    "master": "504F94D01A6D",
                    "players": [
                        {
                            "playerid": 3,
                            "name": "Audio Wohnzimmer",
                            "outputs": [{"channels": [{"id": f"{mac}#1"}, {"id": f"{mac}#2"}]}],
                        },
                        {
                            "playerid": 4,
                            "name": "Audio Flur OG",
                            "outputs": [{"channels": [{"id": f"{mac}#3"}, {"id": f"{mac}#4"}]}],
                        },
                    ],
                }
            }
        ]
        b64 = base64.b64encode(json.dumps(setcfg_payload).encode("utf-8")).decode("utf-8")
        await plugin.router.dispatch(f"audio/cfg/setconfig/{b64}")

        # Now Zone 1 (syncgroup_eg) is bound to Loxone Player-ID 3 and Zone 2 (sonos_wz) to Player-ID 4!
        self.assertEqual(plugin.zone_to_player, {3: "syncgroup_eg", 4: "sonos_wz"})
        self.assertEqual(plugin.zone_states[3].name, "Audio Wohnzimmer")
        self.assertEqual(plugin.zone_states[4].name, "Audio Flur OG")

        # Loxone App command for Player-ID 3 controls syncgroup_eg!
        res = await plugin.router.dispatch("audio/3/volume/48")
        self.assertIs(res.payload, True)
        self.mock_mass.players.cmd_group_volume.assert_awaited_once_with("syncgroup_eg", 48)

        await plugin.unload()


if __name__ == "__main__":
    unittest.main()
