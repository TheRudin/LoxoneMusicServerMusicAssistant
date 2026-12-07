"""Loxone native Media Library (Mediathek), Playlists, Radios, Room Favorites, and Search handlers.

Implements Loxone App 17.3.0 native schemas cleanly without faking Spotify or hardcoding radio stations:
- Native Media Library: audio/cfg/getmediafolder, audio/cfg/scanstatus, audio/cfg/rescan, audio/<pid>/library/play
- Native Playlists: audio/cfg/getplaylists2/lms/..., audio/<pid>/playlist/play
- Music Assistant Radios: audio/cfg/getradios, audio/cfg/getservicefolder/custom|local, audio/cfg/radios/add|del|modify
- Room Favorites: audio/cfg/getroomfavs, audio/cfg/roomfavs/*, audio/<pid>/roomfav/play|plus
- Global Search: audio/cfg/globalsearch/describe, audio/cfg/globalsearch, audio/cfg/search
- Streaming Services: returns [] cleanly (no fake Spotify service)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Match, Optional, Tuple
from urllib.parse import unquote

from ..codec import BASE_LIBRARY, BASE_PLAYLIST, decode_loxone_id, encode_loxone_id
from ..responses import CommandResult, build_empty_response, build_response

logger = logging.getLogger("loxone.handlers.media")

# Loxone FileType constants (Loxone App 17.3)
FILE_TYPE_FOLDER = 1
FILE_TYPE_FILE = 2
FILE_TYPE_PLAYLIST_EDITABLE = 11

# Loxone library media folder chunk ceiling to avoid Loxone App backlog reordering (#347)
MEDIA_FOLDER_ROWS_PER_ANSWER = 2000


def to_loxone_library_audiopath(ma_uri: str) -> str:
    """Converts a Music Assistant URI (e.g. library://track/42) into a Loxone native library audiopath.

    Loxone App 17.3 requires library tracks in queues and recents to start with `library:local:track:`
    and folders/albums/artists/playlists to start with `library:local:...`.
    """
    uri = (ma_uri or "").strip()
    if not uri:
        return ""
    if uri.startswith("library:local:"):
        return uri
    if uri.startswith("library://"):
        rest = uri[len("library://") :].lstrip("/")
        if "/" in rest:
            kind, item_id = rest.split("/", 1)
            return f"library:local:{kind}:{item_id}"
        return f"library:local:{rest}"
    return uri


def to_ma_uri(loxone_path: str) -> str:
    """Converts a Loxone audiopath or folder id back into a Music Assistant URI."""
    raw = unquote((loxone_path or "").strip())
    if not raw:
        return ""

    # Handle Loxone base64-encoded IDs (playlists / playlist tracks)
    decoded_id = decode_loxone_id(raw)
    if decoded_id is not None:
        data, offset = decoded_id
        if isinstance(data, int) or (isinstance(data, str) and data.isdigit()):
            if BASE_PLAYLIST <= offset < BASE_LIBRARY:
                return f"library://playlist/{data}"
        elif isinstance(data, str):
            raw = data

    # Strip any trailing /parentpath/... or /parentid/... if caller passed raw string
    if "/parentpath/" in raw:
        raw = raw.split("/parentpath/", 1)[0]
    if "/parentid/" in raw:
        raw = raw.split("/parentid/", 1)[0]

    # Direct HTTP(S) radio stream URL
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw

    # Normalize broken single-slash schemes (e.g. library:/radio/1 or http:/...)
    if ":/" in raw and "://" not in raw and not raw.startswith(("library:local:", "ma:", "radio:", "album:", "artist:", "playlist:", "track:")):
        proto, rest = raw.split(":/", 1)
        if proto in ("http", "https", "library"):
            raw = f"{proto}://{rest.lstrip('/')}"

    if raw.startswith("library://"):
        return raw

    # library:local:<kind>:<id> or library:<kind>:<id>
    m = re.match(r"^library:(?:local:)?(track|album|artist|playlist|radio|audiobook|podcast|podcast_episode):(.+)$", raw)
    if m:
        return f"library://{m.group(1)}/{m.group(2)}"

    # ma:<kind>:<id>
    m = re.match(r"^ma:(track|album|artist|playlist|radio|audiobook|podcast|podcast_episode):(.+)$", raw)
    if m:
        return f"library://{m.group(1)}/{m.group(2)}"

    # Short prefixes: radio:<id>, playlist:<id>, album:<id>, artist:<id>, track:<id>
    m = re.match(r"^(track|album|artist|playlist|radio|audiobook|podcast):(.+)$", raw)
    if m:
        return f"library://{m.group(1)}/{m.group(2)}"

    return raw


def parse_play_command(command: str, keyword: str) -> Tuple[int, str, Optional[str], Optional[bool]]:
    """Extracts (zone_id, media_uri, parent_uri, shuffle) from library/play, playlist/play, serviceplay, or playurl."""
    clean_cmd = command.split("?")[0].strip("/")
    kw_idx = clean_cmd.find(keyword)
    if kw_idx == -1:
        return 1, "", None, None

    # Extract zone_id from prefix before keyword
    prefix_parts = clean_cmd[:kw_idx].strip("/").split("/")
    zone_id = 1
    for p in reversed(prefix_parts):
        if p.isdigit():
            zone_id = int(p)
            break

    rest = clean_cmd[kw_idx + len(keyword) :].lstrip("/")

    # For serviceplay/<service>/<user>/<media...>, strip <service>/<user>/
    if keyword.startswith("serviceplay"):
        sp_parts = rest.split("/", 2)
        if len(sp_parts) >= 3:
            rest = sp_parts[2]
        elif len(sp_parts) == 2:
            rest = sp_parts[1]

    # Parse trailing shuffle/noshuffle flag
    shuffle: Optional[bool] = None
    if rest.endswith("/noshuffle"):
        shuffle = False
        rest = rest[: -len("/noshuffle")]
    elif rest.endswith("/shuffle"):
        shuffle = True
        rest = rest[: -len("/shuffle")]
    rest = rest.rstrip("/")

    # Parse /parentpath/<parent>/<index> or /parentid/<id>/<index>
    parent_raw: Optional[str] = None
    if "/parentpath/" in rest:
        rest, parent_part = rest.split("/parentpath/", 1)
        pparts = parent_part.split("/")
        if len(pparts) > 1 and pparts[-1].isdigit():
            parent_raw = "/".join(pparts[:-1])
        else:
            parent_raw = parent_part
    elif "/parentid/" in rest:
        rest, parent_part = rest.split("/parentid/", 1)
        pparts = parent_part.split("/")
        if len(pparts) > 1 and pparts[-1].isdigit():
            parent_raw = "/".join(pparts[:-1])
        else:
            parent_raw = parent_part

    # Handle encoded Loxone playlist/track ID that embeds /parentpath/... inside base64 payload
    decoded = decode_loxone_id(unquote(rest))
    if decoded is not None:
        data, offset = decoded
        if isinstance(data, str):
            if "/parentpath/" in data:
                item_part, p_part = data.split("/parentpath/", 1)
                rest = item_part
                pparts = p_part.split("/")
                parent_raw = "/".join(pparts[:-1]) if len(pparts) > 1 and pparts[-1].isdigit() else p_part
            else:
                rest = data
        elif isinstance(data, int) and BASE_PLAYLIST <= offset < BASE_LIBRARY:
            rest = f"library://playlist/{data}"

    media_uri = to_ma_uri(rest)
    parent_uri = to_ma_uri(parent_raw) if parent_raw else None

    # Never pass an artist or non-container root folder as start_item parent in Music Assistant
    if parent_uri and (
        parent_uri.startswith("library://artist/")
        or parent_uri.startswith("ma:")
        or parent_uri in ("root", "0", "library-local")
    ):
        parent_uri = None

    return zone_id, media_uri, parent_uri, shuffle


def extract_service_play_media(command: str) -> Tuple[int, str, Optional[str], Optional[bool]]:
    """Backward-compatible wrapper for parsing serviceplay commands."""
    return parse_play_command(command, "serviceplay/")


class RoomFavoritesStore:
    """Persistent per-zone room favorites store conforming to Loxone App 17.3 schemas."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self._data_dir = data_dir
        self._zones: Dict[int, List[Dict[str, Any]]] = {}
        self._cycle_index: Dict[int, int] = {}
        self._load()

    def _file_path(self) -> Optional[Path]:
        if not self._data_dir:
            return None
        return self._data_dir / "room_favorites.json"

    def _load(self) -> None:
        fp = self._file_path()
        if not fp or not fp.exists():
            return
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if str(k).isdigit() and isinstance(v, list):
                        self._zones[int(k)] = v
        except Exception as exc:
            logger.debug("Failed to load room_favorites.json: %s", exc)

    def _save(self) -> None:
        fp = self._file_path()
        if not fp:
            return
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            serializable = {str(k): v for k, v in self._zones.items()}
            fp.write_text(json.dumps(serializable, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug("Failed to save room_favorites.json: %s", exc)

    def get(self, zone_id: int, start: int = 0, limit: int = 50) -> Dict[str, Any]:
        items = list(self._zones.get(zone_id, []))
        # Ensure sequential slots and strict Loxone 17.3 schema fields
        normalized = []
        for idx, it in enumerate(items):
            entry = dict(it)
            entry["id"] = int(entry.get("id", idx + 1))
            entry["slot"] = int(entry.get("slot", idx + 1))
            entry["plus"] = bool(entry.get("plus", True))
            entry["name"] = str(entry.get("name") or entry.get("title") or f"Favorit {entry['id']}")
            entry["title"] = str(entry.get("title") or entry["name"])
            entry["audiopath"] = str(entry.get("audiopath") or "")
            entry["coverurl"] = str(entry.get("coverurl") or "")
            entry["type"] = str(entry.get("type") or self._infer_fav_type(entry["audiopath"]))
            normalized.append(entry)
        paged = normalized[start : start + limit] if limit > 0 else normalized[start:]
        return {
            "id": str(zone_id),
            "start": start,
            "totalitems": len(normalized),
            "items": paged,
        }

    def add(
        self,
        zone_id: int,
        name: str,
        audiopath: str,
        coverurl: str = "",
        fav_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        items = self._zones.setdefault(zone_id, [])
        next_id = max((int(it.get("id", 0)) for it in items), default=0) + 1
        inferred = fav_type or self._infer_fav_type(audiopath)
        entry = {
            "id": next_id,
            "slot": len(items) + 1,
            "name": name or f"Favorit {next_id}",
            "title": name or f"Favorit {next_id}",
            "audiopath": audiopath,
            "coverurl": coverurl,
            "plus": True,
            "type": inferred,
        }
        items.append(entry)
        self._save()
        return entry

    def delete(self, zone_id: int, fav_id: int) -> bool:
        items = self._zones.get(zone_id, [])
        before = len(items)
        items = [it for it in items if int(it.get("id", 0)) != fav_id]
        for idx, it in enumerate(items):
            it["slot"] = idx + 1
        self._zones[zone_id] = items
        self._save()
        return len(items) < before

    def set_name(self, zone_id: int, fav_id: int, name: str) -> bool:
        for it in self._zones.get(zone_id, []):
            if int(it.get("id", 0)) == fav_id:
                it["name"] = name
                it["title"] = name
                self._save()
                return True
        return False

    def set_id(self, zone_id: int, old_id: int, new_id: int) -> bool:
        for it in self._zones.get(zone_id, []):
            if int(it.get("id", 0)) == old_id:
                it["id"] = new_id
                self._save()
                return True
        return False

    def set_plus(self, zone_id: int, fav_id: int, plus: bool) -> bool:
        for it in self._zones.get(zone_id, []):
            if int(it.get("id", 0)) == fav_id:
                it["plus"] = bool(plus)
                self._save()
                return True
        return False

    def reorder(self, zone_id: int, order: List[int]) -> None:
        items = self._zones.get(zone_id, [])
        by_id = {int(it.get("id", 0)): it for it in items}
        reordered: List[Dict[str, Any]] = []
        seen = set()
        for fid in order:
            if fid in by_id and fid not in seen:
                reordered.append(by_id[fid])
                seen.add(fid)
        for it in items:
            fid = int(it.get("id", 0))
            if fid not in seen:
                reordered.append(it)
        for idx, it in enumerate(reordered):
            it["slot"] = idx + 1
        self._zones[zone_id] = reordered
        self._save()

    def copy(self, src_zone_id: int, dest_zone_ids: List[int]) -> None:
        src_items = self._zones.get(src_zone_id, [])
        for dz in dest_zone_ids:
            if dz != src_zone_id:
                self._zones[dz] = [dict(it) for it in src_items]
        self._save()

    def find(self, zone_id: int, fav_id: int) -> Optional[Dict[str, Any]]:
        for it in self._zones.get(zone_id, []):
            if int(it.get("id", 0)) == fav_id or int(it.get("slot", 0)) == fav_id:
                return it
        return None

    def next_plus_favorite(self, zone_id: int) -> Optional[Dict[str, Any]]:
        eligible = [it for it in self._zones.get(zone_id, []) if it.get("plus", True)]
        if not eligible:
            return None
        cur = self._cycle_index.get(zone_id, -1)
        nxt = (cur + 1) % len(eligible)
        self._cycle_index[zone_id] = nxt
        return eligible[nxt]

    def count(self, zone_id: int) -> int:
        return len(self._zones.get(zone_id, []))

    @staticmethod
    def _infer_fav_type(audiopath: str) -> str:
        low = (audiopath or "").lower()
        if "radio" in low or low.startswith("http://") or low.startswith("https://"):
            return "custom_stream"
        if "playlist" in low:
            return "playlist"
        if ":track:" in low or "/track/" in low:
            return "library_track"
        return "library_folder"


class FavoriteHandlers:
    """Handles native Mediathek, Playlists, Music Assistant Radios, Room Favorites, and Global Search."""

    def __init__(
        self,
        get_favorites: Optional[Callable[[int, int, int], Awaitable[Dict[str, Any]]]] = None,
        play_favorite: Optional[Callable[[int, str], Awaitable[None]]] = None,
        cycle_favorite: Optional[Callable[[int], Awaitable[None]]] = None,
        get_radios: Optional[Callable[[], Awaitable[List[Dict[str, Any]]]]] = None,
        get_playlists: Optional[Callable[[int, int], Awaitable[List[Dict[str, Any]]]]] = None,
        play_media: Optional[Callable[..., Awaitable[None]]] = None,
        get_albums: Optional[Callable[[int, int], Awaitable[List[Dict[str, Any]]]]] = None,
        get_artists: Optional[Callable[[int, int], Awaitable[List[Dict[str, Any]]]]] = None,
        get_tracks: Optional[Callable[[int, int], Awaitable[List[Dict[str, Any]]]]] = None,
        get_playlist_tracks: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
        get_album_tracks: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
        get_artist_tracks: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
        get_artist_albums: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
        get_audiobooks: Optional[Callable[[int, int], Awaitable[List[Dict[str, Any]]]]] = None,
        get_podcasts: Optional[Callable[[int, int], Awaitable[List[Dict[str, Any]]]]] = None,
        get_podcast_episodes: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
        get_library_counts: Optional[Callable[[], Awaitable[Dict[str, int]]]] = None,
        search_library: Optional[Callable[[str, int], Awaitable[Dict[str, List[Dict[str, Any]]]]]] = None,
        add_radio: Optional[Callable[[str, str], Awaitable[Optional[Dict[str, Any]]]]] = None,
        delete_radio: Optional[Callable[[str], Awaitable[bool]]] = None,
        favorites_store: Optional[RoomFavoritesStore] = None,
        notifier: Optional[Any] = None,
    ) -> None:
        self._get_favorites_cb = get_favorites
        self._play_favorite_cb = play_favorite
        self._cycle_favorite_cb = cycle_favorite
        self._get_radios = get_radios
        self._get_playlists = get_playlists
        self.play_media = play_media
        self._get_albums = get_albums
        self._get_artists = get_artists
        self._get_tracks = get_tracks
        self._get_playlist_tracks = get_playlist_tracks
        self._get_album_tracks = get_album_tracks
        self._get_artist_tracks = get_artist_tracks
        self._get_artist_albums = get_artist_albums
        self._get_audiobooks = get_audiobooks
        self._get_podcasts = get_podcasts
        self._get_podcast_episodes = get_podcast_episodes
        self._get_library_counts = get_library_counts
        self._search_library = search_library
        self._add_radio = add_radio
        self._delete_radio = delete_radio
        self.favorites_store = favorites_store or RoomFavoritesStore()
        self.notifier = notifier

    # ------------------------------------------------------------------
    # Streaming Services — intentionally clean (NO fake Spotify hack!)
    # ------------------------------------------------------------------

    async def get_services(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns configured streaming services (empty: MA library lives in native Mediathek & Radio)."""
        return build_response(command, "getservices", [])

    async def get_available_services(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns available streaming services (empty: no faked Spotify account)."""
        return build_response(command, "getavailableservices", [])

    # ------------------------------------------------------------------
    # Native Loxone Mediathek (Local Media Library -> Music Assistant)
    # ------------------------------------------------------------------

    async def scan_status(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns scan status conforming to Loxone App 17.3 (`[{scanning: 0}]`)."""
        return build_response(command, "scanstatus", [{"scanning": 0}])

    async def rescan(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Acknowledges library rescan request (`rescan_result: true`)."""
        return build_response(command, "rescan", True)

    async def storage_list(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns storage list (empty, managed directly by Music Assistant)."""
        return build_response(command, "storage", [])

    async def get_media_folder(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles native Mediathek browsing: audio/cfg/getmediafolder/<folderId>/<start>/<count>.

        Loxone App 17.3 strict contract:
        - Returns `getmediafolder_result: [{id, name, start, totalitems, items}]`
        - Every item MUST have `type` == 1 (Folder) or 2 (File), `id`, and `name`.
        """
        cmd_clean = command.split("?")[0].strip("/")
        parts = cmd_clean.split("/")
        # audio/cfg/getmediafolder/<folderId>/<start>/<count>
        folder_id = unquote(parts[3]) if len(parts) > 3 else "root"
        start = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        requested = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 50
        limit = max(requested, MEDIA_FOLDER_ROWS_PER_ANSWER)

        norm_id = "root" if folder_id in ("", "0", "root") else folder_id.strip("/")
        folder = await self._resolve_media_folder(norm_id, start, limit)
        return build_response(command, "getmediafolder", [folder] if folder else [])

    async def _resolve_media_folder(
        self,
        folder_id: str,
        start: int,
        limit: int,
    ) -> Dict[str, Any]:
        """Builds a Loxone GetLocalLibraryScheme-compliant folder from Music Assistant's library."""
        # Root -> Music Assistant Library categories directly browsable!
        if folder_id in ("root", "library-local", "ma:root"):
            counts = await self._get_library_counts() if self._get_library_counts else {}
            items: List[Dict[str, Any]] = [
                self._folder_item("ma:artists", "Künstler", counts.get("artists")),
                self._folder_item("ma:albums", "Alben", counts.get("albums")),
                self._folder_item("ma:playlists", "Playlists", counts.get("playlists")),
                self._folder_item("ma:tracks", "Titel", counts.get("tracks")),
                self._folder_item("ma:favorites", "Favoriten", counts.get("favorites")),
            ]
            if self._get_audiobooks and counts.get("audiobooks", 0) > 0:
                items.append(self._folder_item("ma:audiobooks", "Hörbücher", counts.get("audiobooks")))
            if self._get_podcasts and counts.get("podcasts", 0) > 0:
                items.append(self._folder_item("ma:podcasts", "Podcasts", counts.get("podcasts")))
            return self._build_folder("root", "Music Assistant", items, start, limit)

        if folder_id in ("ma:albums", "library-local-albums"):
            raw = await self._get_albums(limit, start) if self._get_albums else []
            items = [self._album_folder_item(a) for a in raw]
            counts = await self._get_library_counts() if self._get_library_counts else {}
            total = max(counts.get("albums", len(items) + start), start + len(items))
            return self._build_folder(folder_id, "Alben", items, start, limit, total=total, pre_paged=True)

        if folder_id in ("ma:artists", "library-local-artists"):
            raw = await self._get_artists(limit, start) if self._get_artists else []
            items = [self._artist_folder_item(ar) for ar in raw]
            counts = await self._get_library_counts() if self._get_library_counts else {}
            total = max(counts.get("artists", len(items) + start), start + len(items))
            return self._build_folder(folder_id, "Künstler", items, start, limit, total=total, pre_paged=True)

        if folder_id in ("ma:tracks", "library-local-tracks"):
            raw = await self._get_tracks(limit, start) if self._get_tracks else []
            items = [self._library_track_item(t) for t in raw]
            counts = await self._get_library_counts() if self._get_library_counts else {}
            total = max(counts.get("tracks", len(items) + start), start + len(items))
            return self._build_folder(folder_id, "Titel", items, start, limit, total=total, pre_paged=True)

        if folder_id in ("ma:playlists", "library-local-playlists"):
            raw = await self._get_playlists(limit, start) if self._get_playlists else []
            items = [self._playlist_folder_item(p) for p in raw]
            counts = await self._get_library_counts() if self._get_library_counts else {}
            total = max(counts.get("playlists", len(items) + start), start + len(items))
            return self._build_folder(folder_id, "Playlists", items, start, limit, total=total, pre_paged=True)

        if folder_id == "ma:favorites":
            raw = await self._get_playlist_tracks("favorites") if self._get_playlist_tracks else []
            items = [self._library_track_item(t) for t in raw]
            return self._build_folder(folder_id, "Favoriten", items, start, limit)

        if folder_id == "ma:audiobooks":
            raw = await self._get_audiobooks(limit, start) if self._get_audiobooks else []
            items = [self._audiobook_item(ab) for ab in raw]
            return self._build_folder(folder_id, "Hörbücher", items, start, limit)

        if folder_id == "ma:podcasts":
            raw = await self._get_podcasts(limit, start) if self._get_podcasts else []
            items = [self._podcast_folder_item(pc) for pc in raw]
            return self._build_folder(folder_id, "Podcasts", items, start, limit)

        # Drill-down: Album tracks
        album_id = self._extract_prefixed_id(folder_id, ("ma:album:", "library:local:album:", "library:album:", "library://album/"))
        if album_id:
            raw_tracks = await self._get_album_tracks(album_id) if self._get_album_tracks else []
            items = [self._library_track_item(t) for t in raw_tracks]
            folder_name = raw_tracks[0].get("album") if raw_tracks and raw_tracks[0].get("album") else f"Album {album_id}"
            cover = next((it.get("coverurl") for it in items if it.get("coverurl")), "")
            folder = self._build_folder(folder_id, folder_name, items, start, limit)
            if cover:
                folder["coverurl"] = cover
            if raw_tracks and raw_tracks[0].get("artist"):
                folder["artist"] = raw_tracks[0]["artist"]
            return folder

        # Drill-down: Artist -> Artist's Albums + Top/Library Tracks
        artist_id = self._extract_prefixed_id(folder_id, ("ma:artist:", "library:local:artist:", "library:artist:", "library://artist/"))
        if artist_id:
            items = []
            artist_name = f"Künstler {artist_id}"
            if self._get_artist_albums:
                albums = await self._get_artist_albums(artist_id)
                for a in albums:
                    if a.get("artist"):
                        artist_name = a["artist"]
                    items.append(self._album_folder_item(a))
            if self._get_artist_tracks:
                tracks = await self._get_artist_tracks(artist_id)
                for t in tracks:
                    if t.get("artist") and artist_name.startswith("Künstler "):
                        artist_name = t["artist"]
                    items.append(self._library_track_item(t))
            return self._build_folder(folder_id, artist_name, items, start, limit)

        # Drill-down: Playlist tracks
        playlist_id = self._extract_prefixed_id(folder_id, ("ma:playlist:", "library:local:playlist:", "library:playlist:", "library://playlist/"))
        if playlist_id:
            raw_tracks = await self._get_playlist_tracks(playlist_id) if self._get_playlist_tracks else []
            items = [self._library_track_item(t) for t in raw_tracks]
            return self._build_folder(folder_id, f"Playlist {playlist_id}", items, start, limit)

        # Drill-down: Podcast episodes
        podcast_id = self._extract_prefixed_id(folder_id, ("ma:podcast:", "library:local:podcast:", "library://podcast/"))
        if podcast_id and self._get_podcast_episodes:
            raw_eps = await self._get_podcast_episodes(podcast_id)
            items = [self._library_track_item(ep) for ep in raw_eps]
            return self._build_folder(folder_id, f"Podcast {podcast_id}", items, start, limit)

        return self._build_folder(folder_id, folder_id, [], start, limit)

    # ------------------------------------------------------------------
    # Native Loxone Playlists (audio/cfg/getplaylists2/lms/nouser/...)
    # ------------------------------------------------------------------

    async def get_playlists(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/getplaylists2[/lms/<user>/<rootId>/<start>/<count>].

        Matches Loxone App 17.3 `GetLocalPlaylistScheme`:
        - rootId == '0' -> list of playlists with `type: 11` and Loxone-encoded id
        - rootId encoded -> list of tracks inside that playlist with `type: 2`, `title`, `uniqueId`
        """
        parts = command.split("?")[0].strip("/").split("/")
        service = parts[3].lower() if len(parts) > 3 else "lms"

        if service == "lms" or len(parts) <= 3:
            root_id = parts[5] if len(parts) > 5 else "0"
            start = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
            limit = int(parts[7]) if len(parts) > 7 and parts[7].isdigit() else 50

            # Browsing tracks inside a specific playlist
            if root_id and root_id != "0":
                decoded = decode_loxone_id(unquote(root_id))
                playlist_id = str(decoded[0]) if decoded is not None else unquote(root_id)
                raw_tracks = await self._get_playlist_tracks(playlist_id) if self._get_playlist_tracks else []
                tracks = []
                for idx, t in enumerate(raw_tracks):
                    track_audiopath = to_loxone_library_audiopath(t.get("audiopath") or f"library://track/{t.get('id', idx)}")
                    ctx_data = f"{track_audiopath}/parentpath/library:local:playlist:{playlist_id}/{idx}"
                    enc_track_id = encode_loxone_id(ctx_data, BASE_PLAYLIST + idx)
                    name = t.get("title") or t.get("name") or "Track"
                    tracks.append({
                        "type": FILE_TYPE_FILE,
                        "id": enc_track_id,
                        "audiopath": enc_track_id,
                        "coverurl": t.get("coverurl") or t.get("cover") or "",
                        "name": name,
                        "title": name,
                        "artist": t.get("artist") or "",
                        "album": t.get("album") or "",
                        "duration": int(t.get("duration") or 0),
                        "tag": "lms",
                        "uniqueId": track_audiopath,
                    })
                paged = tracks[start : start + limit] if limit > 0 else tracks[start:]
                return build_response(
                    command,
                    "getplaylists2",
                    [
                        {
                            "id": root_id,
                            "name": f"Playlist {playlist_id}",
                            "totalitems": len(tracks),
                            "start": start,
                            "items": paged,
                        }
                    ],
                )

            # Listing all Music Assistant playlists
            raw_playlists = await self._get_playlists(limit, start) if self._get_playlists else []
            items = []
            for idx, p in enumerate(raw_playlists):
                pid = str(p.get("id") or p.get("item_id") or (idx + 1))
                numeric_or_str = int(pid) if pid.isdigit() else pid
                enc_id = encode_loxone_id(numeric_or_str, BASE_PLAYLIST)
                items.append({
                    "type": FILE_TYPE_PLAYLIST_EDITABLE,
                    "slot": start + idx + 1,
                    "id": enc_id,
                    "audiopath": enc_id,
                    "coverurl": p.get("coverurl") or p.get("cover") or "",
                    "name": p.get("name") or "Playlist",
                    "title": "",
                    "artist": "",
                    "album": "",
                    "station": "",
                    "unique_id": pid,
                    "audiotype": 0,
                    "contentType": "Playlists",
                    "mediaType": "playlist",
                    "plus": "",
                    "items": int(p.get("totalitems") or 0),
                })
            return build_response(
                command,
                "getplaylists2",
                [
                    {
                        "id": root_id,
                        "name": "Playlists",
                        "totalitems": len(items),
                        "start": start,
                        "items": items,
                    }
                ],
            )

        return build_response(command, "getplaylists2", [])

    # ------------------------------------------------------------------
    # Clean Music Assistant Radios (NO hardcoded stations, NO GitHub PNGs!)
    # ------------------------------------------------------------------

    async def get_radios(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns Music Assistant Radio menu entries conforming to GetRadioSchema."""
        entries = [
            {
                "name": "Music Assistant Radio",
                "icon": "MusicFolderSong",
                "cmd": "custom",
                "root": "custom",
                "id": "custom",
                "user": "nouser",
                "configerror": False,
            },
            {
                "name": "Radio-Favoriten",
                "icon": "LocationPin",
                "cmd": "local",
                "root": "local",
                "id": "local",
                "user": "nouser",
                "configerror": False,
            },
        ]
        return build_response(command, "getradios", entries)

    async def get_service_folder(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/getservicefolder/<service>/<user>/<folderId>/<offset>/<limit> for Radio."""
        cmd_clean = command.split("?")[0].strip("/")
        parts = cmd_clean.split("/")
        idx = 3 if len(parts) > 1 and parts[1] == "cfg" else 2
        service = parts[idx].lower() if len(parts) > idx else "custom"
        limit = int(parts[-1]) if len(parts) > 1 and parts[-1].isdigit() else 50
        offset = int(parts[-2]) if len(parts) > 2 and parts[-2].isdigit() else 0
        raw_path_parts = (
            parts[idx + 2 : -2]
            if len(parts) > idx + 4
            else (parts[idx + 2 : -1] if len(parts) > idx + 3 else ["root"])
        )
        folder_path = unquote("/".join(raw_path_parts) if raw_path_parts else "root").strip("/")

        items: List[Dict[str, Any]] = []
        folder_name = "Music Assistant Radio"

        if service in ("custom", "local", "radio", "loxoneradio", "tunein"):
            raw_radios = await self._get_radios() if self._get_radios else []
            if service == "local" or folder_path == "local":
                folder_name = "Radio-Favoriten"
                favs = [r for r in raw_radios if r.get("favorite")]
                station_list = favs if favs else raw_radios
            else:
                folder_name = "Music Assistant Radio"
                station_list = raw_radios

            for idx_r, r in enumerate(station_list):
                cov = r.get("coverurl") or r.get("cover") or ""
                name = r.get("name") or r.get("station") or "Radio"
                rid = str(r.get("id") or r.get("item_id") or (idx_r + 1))
                audiopath = r.get("audiopath") or f"library://radio/{rid}"
                items.append({
                    "id": rid,
                    "name": name,
                    "station": r.get("station") or name,
                    "audiopath": audiopath,
                    "coverurl": cov,
                    "thumbnail": cov,
                    "type": FILE_TYPE_FILE,
                })

        paged = items[offset : offset + limit] if (offset > 0 or limit < len(items)) else items
        folder_payload = {
            "id": folder_path or service,
            "name": folder_name,
            "start": offset,
            "totalitems": len(items),
            "service": service,
            "items": paged,
        }
        return build_response(command, "getservicefolder", [folder_payload])

    async def radios_add(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/radios/add/<name>/<url>."""
        parts = command.split("?")[0].strip("/").split("/")
        name = unquote(parts[4]).strip() if len(parts) > 4 else ""
        url = unquote("/".join(parts[5:])).strip() if len(parts) > 5 else ""
        if not name or not url:
            return build_response(command, "radios", {"action": "add", "name": name, "url": url, "error": -4})
        if not url.lower().startswith(("http://", "https://")):
            return build_response(command, "radios", {"action": "add", "name": name, "url": url, "error": -1})

        if self._add_radio:
            entry = await self._add_radio(name, url)
            if entry:
                if self.notifier and hasattr(self.notifier, "notify_custom_url_changed"):
                    self.notifier.notify_custom_url_changed("added", str(entry.get("id", "")))
                return build_response(
                    command,
                    "radios",
                    {
                        "action": "add",
                        "id": str(entry.get("id", "")),
                        "name": entry.get("name", name),
                        "url": url,
                        "error": 0,
                    },
                )
        return build_response(command, "radios", {"action": "add", "name": name, "url": url, "error": 1})

    async def radios_del(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/radios/del/<id> and audio/cfg/radios/delete/<id>."""
        parts = command.split("?")[0].strip("/").split("/")
        station_id = unquote(parts[4]).strip() if len(parts) > 4 else ""
        removed = await self._delete_radio(station_id) if (station_id and self._delete_radio) else False
        if removed and self.notifier and hasattr(self.notifier, "notify_custom_url_changed"):
            self.notifier.notify_custom_url_changed("delete", station_id)
        return build_response(command, "radios", {"action": "del", "id": station_id, "error": 0 if removed else -3})

    # ------------------------------------------------------------------
    # Playback Entrypoints: library/play, playlist/play, serviceplay, playurl
    # ------------------------------------------------------------------

    async def library_play(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles native library playback: audio/<pid>/library/play/<id>[/parentpath/...][/noshuffle]."""
        zone_id, media_uri, parent_uri, shuffle = parse_play_command(command, "library/play/")
        if media_uri and self.play_media:
            await self._invoke_play(zone_id, media_uri, parent_uri, shuffle)
        return build_response(command, "play", True)

    async def playlist_play(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles native playlist playback: audio/<pid>/playlist/play/<id>[/noshuffle].

        Loxone App 17.3 `PlaylistPlayScheme` expects `linein_result: {"action": "play"}` (sic).
        """
        zone_id, media_uri, parent_uri, shuffle = parse_play_command(command, "playlist/play/")
        if media_uri and self.play_media:
            await self._invoke_play(zone_id, media_uri, parent_uri, shuffle)
        return build_response(command, "linein", {"action": "play"})

    async def service_play(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles radio / service playback: audio/<pid>/serviceplay/<svc>/<user>/<audiopath>."""
        zone_id, media_uri, parent_uri, shuffle = parse_play_command(command, "serviceplay/")
        if media_uri and self.play_media:
            await self._invoke_play(zone_id, media_uri, parent_uri, shuffle)
        return build_response(command, "serviceplay", "ok")

    async def play_url(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles direct URL / encoded playlist track playback: audio/<pid>/playurl/<audiopath>."""
        zone_id, media_uri, parent_uri, shuffle = parse_play_command(command, "playurl/")
        if media_uri and self.play_media:
            await self._invoke_play(zone_id, media_uri, parent_uri, shuffle)
        return build_response(command, "playurl", {"uri": media_uri})

    async def _invoke_play(
        self,
        zone_id: int,
        media_uri: str,
        parent_uri: Optional[str],
        shuffle: Optional[bool],
    ) -> None:
        if not self.play_media:
            return
        try:
            await self.play_media(zone_id, media_uri, parent_uri, shuffle)
        except TypeError:
            await self.play_media(zone_id, media_uri)

    # ------------------------------------------------------------------
    # Room Favorites (Persistent + Loxone App 17.3 Schema Compliant)
    # ------------------------------------------------------------------

    async def get_room_favs(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/getroomfavs/<pid|all>/<start>/<limit>."""
        parts = command.split("?")[0].strip("/").split("/")
        target = parts[3].lower() if len(parts) > 3 else ""
        if target == "all":
            all_zones = sorted(self.favorites_store._zones.keys())
            results = [self.favorites_store.get(zid, 0, 50) for zid in all_zones]
            return build_response(command, "getroomfavs", results)

        zone_id = int(target) if target.isdigit() else 1
        start = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        limit = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 50

        if self._get_favorites_cb and self.favorites_store.count(zone_id) == 0:
            cb_favs = await self._get_favorites_cb(zone_id, start, limit)
            if cb_favs and cb_favs.get("items"):
                return build_response(command, "getroomfavs", [cb_favs])

        favs = self.favorites_store.get(zone_id, start, limit)
        return build_response(command, "getroomfavs", [favs])

    async def room_favs_action(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/cfg/roomfavs/<pid>/<add|delete|setname|setid|setplus|reorder|copy>/..."""
        parts = command.split("?")[0].strip("/").split("/")
        zone_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        action = parts[4].lower() if len(parts) > 4 else ""
        rest = parts[5:]

        if action == "add":
            title = unquote(rest[0]) if rest else ""
            source = unquote("/".join(rest[1:])) if len(rest) > 1 else ""
            fav = self.favorites_store.add(zone_id, title, source)
            if self.notifier and hasattr(self.notifier, "notify_room_favorites_changed"):
                self.notifier.notify_room_favorites_changed(zone_id, self.favorites_store.count(zone_id))
            return build_response(command, "roomfavs_add", {"id": fav["id"], "name": fav["name"]})

        if action == "delete":
            fav_id = int(rest[0]) if rest and rest[0].isdigit() else 0
            self.favorites_store.delete(zone_id, fav_id)
            if self.notifier and hasattr(self.notifier, "notify_room_favorites_changed"):
                self.notifier.notify_room_favorites_changed(zone_id, self.favorites_store.count(zone_id))
            return build_response(command, "roomfavs_delete", {"delete_id": fav_id})

        if action == "setname":
            fav_id = int(rest[0]) if rest and rest[0].isdigit() else 0
            new_name = unquote("/".join(rest[1:])) if len(rest) > 1 else ""
            self.favorites_store.set_name(zone_id, fav_id, new_name)
            if self.notifier and hasattr(self.notifier, "notify_room_favorites_changed"):
                self.notifier.notify_room_favorites_changed(zone_id, self.favorites_store.count(zone_id))
            return build_response(command, "roomfavs_setname", [{"rename_slot": fav_id, "rename_to": new_name}])

        if action == "setid":
            old_id = int(rest[0]) if rest and rest[0].isdigit() else 0
            new_id = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else old_id
            self.favorites_store.set_id(zone_id, old_id, new_id)
            return build_response(command, "roomfavs_setid", {"changed_from": old_id, "changed_to": new_id})

        if action == "setplus":
            fav_id = int(rest[0]) if rest and rest[0].isdigit() else 0
            plus_val = rest[1].lower() in ("1", "true") if len(rest) > 1 else True
            self.favorites_store.set_plus(zone_id, fav_id, plus_val)
            return build_response(command, "roomfavs_setplus", {"plus": plus_val, "id": fav_id})

        if action == "reorder":
            order = [int(x) for x in unquote(rest[0]).split(",") if x.strip().isdigit()] if rest else []
            self.favorites_store.reorder(zone_id, order)
            if self.notifier and hasattr(self.notifier, "notify_room_favorites_changed"):
                self.notifier.notify_room_favorites_changed(zone_id, self.favorites_store.count(zone_id))
            return build_response(command, "roomfavs_reorder", "ok")

        if action == "copy":
            dests = [int(x) for x in unquote(rest[0]).split(",") if x.strip().isdigit()] if rest else []
            self.favorites_store.copy(zone_id, dests)
            if self.notifier and hasattr(self.notifier, "notify_room_favorites_changed"):
                for dz in dests:
                    self.notifier.notify_room_favorites_changed(dz, self.favorites_store.count(dz))
            return build_response(command, "roomfavs_copy", "ok")

        if action == "play":
            fav_id_str = rest[0] if rest else "1"
            await self._play_stored_or_cb_favorite(zone_id, fav_id_str)
            return build_response(command, "roomfav", [{"playerid": zone_id, "playing_slot": int(fav_id_str) if fav_id_str.isdigit() else 1}])

        if action == "plus":
            slot = await self._cycle_stored_or_cb_favorite(zone_id)
            return build_response(command, "roomfav", [{"playerid": zone_id, "playing_slot": slot}] if slot else [])

        return build_empty_response(command)

    async def room_fav_play(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/<pid>/roomfav/play/<favId>."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        fav_id = parts[idx + 3] if len(parts) > idx + 3 else "1"
        await self._play_stored_or_cb_favorite(zone_id, fav_id)
        slot = int(fav_id) if fav_id.isdigit() else 1
        return build_response(command, "roomfav", [{"playerid": zone_id, "playing_slot": slot}])

    async def room_fav_plus(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles audio/<pid>/roomfav/plus (cycles room favorites via Loxone Touch '+')."""
        parts = command.split("?")[0].strip("/").split("/")
        idx = 2 if len(parts) > 1 and parts[1] == "cfg" else 1
        zone_id = int(parts[idx]) if len(parts) > idx and parts[idx].isdigit() else 1
        slot = await self._cycle_stored_or_cb_favorite(zone_id)
        return build_response(command, "roomfav", [{"playerid": zone_id, "playing_slot": slot}] if slot else [])

    async def _play_stored_or_cb_favorite(self, zone_id: int, fav_id: str) -> None:
        if fav_id.isdigit():
            fav = self.favorites_store.find(zone_id, int(fav_id))
            if fav and fav.get("audiopath") and self.play_media:
                await self._invoke_play(zone_id, to_ma_uri(fav["audiopath"]), None, None)
                return
        if self._play_favorite_cb:
            await self._play_favorite_cb(zone_id, fav_id)

    async def _cycle_stored_or_cb_favorite(self, zone_id: int) -> Optional[int]:
        fav = self.favorites_store.next_plus_favorite(zone_id)
        if fav and fav.get("audiopath") and self.play_media:
            await self._invoke_play(zone_id, to_ma_uri(fav["audiopath"]), None, None)
            return int(fav["id"])
        if self._cycle_favorite_cb:
            await self._cycle_favorite_cb(zone_id)
            return 1
        return None

    # ------------------------------------------------------------------
    # Global Search (Music Assistant Mediathek + Radios)
    # ------------------------------------------------------------------

    async def global_search_describe(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Returns global search capabilities (local Mediathek + tunein/radio, NO fake Spotify)."""
        desc = {
            "local": ["track", "album", "artist", "playlist"],
            "tunein": ["station"],
        }
        return build_response(command, "globalsearch", desc)

    async def global_search(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Starts an async Music Assistant search and pushes globalsearch_result WebSocket tickets."""
        parts = command.split("?")[0].strip("/").split("/")
        scope = unquote(parts[3]) if len(parts) > 3 else "local"
        query = unquote("/".join(parts[4:])).strip() if len(parts) > 4 else ""
        unique = f"gs-{int(time.time() * 1000)}"

        if query and self._search_library and self.notifier and hasattr(self.notifier, "notify_global_search_result"):
            asyncio.create_task(self._dispatch_global_search(scope, query, unique))

        return build_response(command, "globalsearch", {"unique": unique})

    async def _dispatch_global_search(self, scope: str, query: str, unique: str) -> None:
        try:
            results = await self._search_library(query, 20)
            want_local = "local" in scope.lower() or "library" in scope.lower() or not scope
            want_radio = "tunein" in scope.lower() or "radio" in scope.lower()

            if want_local:
                tracks = [self._library_track_item(t) for t in results.get("tracks", [])]
                albums = [self._album_folder_item(a) for a in results.get("albums", [])]
                artists = [self._artist_folder_item(ar) for ar in results.get("artists", [])]
                playlists = [self._playlist_folder_item(p) for p in results.get("playlists", [])]
                local_payload = {
                    "query": query,
                    "tracks": {"caption": "Titel", "totalitems": len(tracks), "items": tracks},
                    "albums": {"caption": "Alben", "totalitems": len(albums), "items": albums},
                    "artists": {"caption": "Künstler", "totalitems": len(artists), "items": artists},
                    "playlists": {"caption": "Playlists", "totalitems": len(playlists), "items": playlists},
                }
                self.notifier.notify_global_search_result(local_payload, "local", unique)

            if want_radio:
                radios = []
                for r in results.get("radios", []):
                    cov = r.get("coverurl") or r.get("cover") or ""
                    name = r.get("name") or "Radio"
                    radios.append({
                        "id": str(r.get("id", "")),
                        "name": name,
                        "station": name,
                        "audiopath": r.get("audiopath") or f"library://radio/{r.get('id', '')}",
                        "coverurl": cov,
                        "thumbnail": cov,
                        "type": FILE_TYPE_FILE,
                    })
                radio_payload = {
                    "query": query,
                    "station": {"caption": "Radiosender", "totalitems": len(radios), "items": radios},
                }
                self.notifier.notify_global_search_result(radio_payload, "tunein", unique)
        except Exception as exc:
            logger.debug("Global search failed for '%s': %s", query, exc)

    async def search_category(
        self,
        command: str,
        payload: Optional[bytes] = None,
        match: Optional[Match[str]] = None,
    ) -> CommandResult:
        """Handles paged category search: audio/cfg/search/<service>/<user>/<tag>/<query>/<start>/<count>."""
        parts = command.split("?")[0].strip("/").split("/")
        service = unquote(parts[3]).lower() if len(parts) > 3 else "local"
        user = unquote(parts[4]) if len(parts) > 4 else "local"
        tag = unquote(parts[5]).lower() if len(parts) > 5 else "track"
        start = int(parts[-2]) if len(parts) > 7 and parts[-2].isdigit() else 0
        count = int(parts[-1]) if len(parts) > 6 and parts[-1].isdigit() else 50
        query = unquote("/".join(parts[6:-2])) if len(parts) > 8 else ""

        where = "radio" if service in ("radio", "tunein") else "local"
        items: List[Dict[str, Any]] = []
        if query and self._search_library:
            res = await self._search_library(query, start + count)
            if tag in ("track", "tracks"):
                items = [self._library_track_item(t) for t in res.get("tracks", [])]
            elif tag in ("album", "albums"):
                items = [self._album_folder_item(a) for a in res.get("albums", [])]
            elif tag in ("artist", "artists"):
                items = [self._artist_folder_item(ar) for ar in res.get("artists", [])]
            elif tag in ("playlist", "playlists"):
                items = [self._playlist_folder_item(p) for p in res.get("playlists", [])]
            elif tag in ("station", "radio", "radios"):
                for r in res.get("radios", []):
                    cov = r.get("coverurl") or r.get("cover") or ""
                    items.append({
                        "id": str(r.get("id", "")),
                        "name": r.get("name", "Radio"),
                        "station": r.get("name", "Radio"),
                        "audiopath": r.get("audiopath") or f"library://radio/{r.get('id', '')}",
                        "coverurl": cov,
                        "thumbnail": cov,
                        "type": FILE_TYPE_FILE,
                    })

        paged = items[start : start + count]
        return build_response(
            command,
            "search",
            [
                {
                    "results": [
                        {
                            "where": where,
                            "user": user,
                            "tag": tag,
                            "offset": start,
                            "limit": count,
                            "totalitems": len(items),
                            "items": paged,
                        }
                    ]
                }
            ],
        )

    # ------------------------------------------------------------------
    # Item Formatting Helpers (strict Loxone App 17.3 local library schema)
    # ------------------------------------------------------------------

    @staticmethod
    def _folder_item(folder_id: str, name: str, count: Optional[int] = None) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "id": folder_id,
            "name": name,
            "title": name,
            "type": FILE_TYPE_FOLDER,
            "audiopath": folder_id,
            "origin": "local",
            "nas": True,
        }
        if count is not None:
            item["items"] = int(count)
        return item

    @staticmethod
    def _album_folder_item(album: Dict[str, Any]) -> Dict[str, Any]:
        aid = str(album.get("id") or album.get("item_id") or "")
        name = album.get("name") or "Album"
        cov = album.get("coverurl") or album.get("cover") or ""
        return {
            "id": f"ma:album:{aid}",
            "name": name,
            "title": name,
            "artist": album.get("artist") or "",
            "type": FILE_TYPE_FOLDER,
            "audiopath": f"library:local:album:{aid}",
            "coverurl": cov,
            "hasCover": bool(cov),
            "origin": "local",
            "nas": True,
        }

    @staticmethod
    def _artist_folder_item(artist: Dict[str, Any]) -> Dict[str, Any]:
        arid = str(artist.get("id") or artist.get("item_id") or "")
        name = artist.get("name") or "Künstler"
        cov = artist.get("coverurl") or artist.get("cover") or ""
        return {
            "id": f"ma:artist:{arid}",
            "name": name,
            "title": name,
            "type": FILE_TYPE_FOLDER,
            "audiopath": f"library:local:artist:{arid}",
            "coverurl": cov,
            "hasCover": bool(cov),
            "origin": "local",
            "nas": True,
        }

    @staticmethod
    def _playlist_folder_item(playlist: Dict[str, Any]) -> Dict[str, Any]:
        pid = str(playlist.get("id") or playlist.get("item_id") or "")
        name = playlist.get("name") or "Playlist"
        cov = playlist.get("coverurl") or playlist.get("cover") or ""
        return {
            "id": f"ma:playlist:{pid}",
            "name": name,
            "title": name,
            "type": FILE_TYPE_FOLDER,
            "audiopath": f"library:local:playlist:{pid}",
            "coverurl": cov,
            "hasCover": bool(cov),
            "items": int(playlist.get("totalitems") or 0),
            "origin": "local",
        }

    @staticmethod
    def _podcast_folder_item(podcast: Dict[str, Any]) -> Dict[str, Any]:
        pid = str(podcast.get("id") or podcast.get("item_id") or "")
        name = podcast.get("name") or "Podcast"
        cov = podcast.get("coverurl") or podcast.get("cover") or ""
        return {
            "id": f"ma:podcast:{pid}",
            "name": name,
            "title": name,
            "type": FILE_TYPE_FOLDER,
            "audiopath": f"library:local:podcast:{pid}",
            "coverurl": cov,
            "hasCover": bool(cov),
            "origin": "local",
        }

    @staticmethod
    def _audiobook_item(ab: Dict[str, Any]) -> Dict[str, Any]:
        abid = str(ab.get("id") or ab.get("item_id") or "")
        name = ab.get("name") or "Hörbuch"
        cov = ab.get("coverurl") or ab.get("cover") or ""
        ap = to_loxone_library_audiopath(ab.get("audiopath") or f"library://audiobook/{abid}")
        return {
            "id": ap,
            "name": name,
            "title": name,
            "artist": ab.get("artist") or "",
            "type": FILE_TYPE_FILE,
            "audiopath": ap,
            "coverurl": cov,
            "hasCover": bool(cov),
            "duration": int(ab.get("duration") or 0),
            "origin": "local",
        }

    @staticmethod
    def _library_track_item(track: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(track.get("id") or track.get("item_id") or "")
        name = track.get("title") or track.get("name") or "Track"
        cov = track.get("coverurl") or track.get("cover") or track.get("thumbnail") or ""
        ap = to_loxone_library_audiopath(track.get("audiopath") or f"library://track/{tid}")
        return {
            "id": ap,
            "name": name,
            "title": name,
            "artist": track.get("artist") or "",
            "album": track.get("album") or "",
            "duration": int(track.get("duration") or 0),
            "type": FILE_TYPE_FILE,
            "audiopath": ap,
            "coverurl": cov,
            "hasCover": bool(cov),
            "origin": "local",
        }

    @staticmethod
    def _build_folder(
        folder_id: str,
        name: str,
        items: List[Dict[str, Any]],
        start: int,
        limit: int,
        total: Optional[int] = None,
        pre_paged: bool = False,
    ) -> Dict[str, Any]:
        paged = items if pre_paged else (items[start : start + limit] if limit > 0 else items[start:])
        return {
            "id": folder_id,
            "name": name,
            "start": start,
            "totalitems": total if total is not None else len(items),
            "items": paged,
        }

    @staticmethod
    def _extract_prefixed_id(value: str, prefixes: Tuple[str, ...]) -> Optional[str]:
        for pref in prefixes:
            if value.startswith(pref):
                rest = value[len(pref) :].split("/")[0].strip()
                if rest:
                    return rest
        return None
