"""
test_github_source.py - Comprehensive Tests for GitHub Repo Song Source,
Local Output Scanning/Diffing, In-Memory Download, Batch Conversion & Worker Integration.
"""

from __future__ import annotations

import io
import json
import queue
import threading
import time
from pathlib import Path
from typing import Dict, List
from unittest.mock import patch

import pytest

from fnf_fast_converter.src.github_source import (
    DEFAULT_GITHUB_REPO_URL,
    DownloadCancelledError,
    GitHubBatchConverter,
    GitHubRepoRef,
    GitHubSongEntry,
    convert_github_song_entry,
    download_github_con_bytes,
    fetch_github_repo_songs,
    is_candidate_repo_song,
    normalize_song_key,
    parse_github_repo_url,
    parse_song_artist_title,
    plan_github_sync,
    scan_existing_output_songs,
    strip_known_con_extension,
)
from fnf_fast_converter.src.gui_config import AppConfig, ConfigManager
from fnf_fast_converter.src.gui_queue import QueueItem, QueueItemState, QueueModel
from fnf_fast_converter.src.gui_worker import (
    ConversionWorkerPool,
    WorkerEvent,
    WorkerEventType,
)
from fnf_fast_converter.src.pipeline import is_valid_converted_song
from fnf_fast_converter.tests.e2e.harness_helpers import (
    build_complete_test_con,
    build_synthetic_midi,
)


def _make_valid_song_folder(
    base_dir: Path,
    folder_name: str,
    artist: str = "",
    title: str = "",
    icon: str = "fnf",
) -> Path:
    song_dir = base_dir / folder_name
    song_dir.mkdir(parents=True, exist_ok=True)
    lines = ["[song]", f"icon = {icon}"]
    if title:
        lines.append(f"name = {title}")
    if artist:
        lines.append(f"artist = {artist}")
    (song_dir / "song.ini").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (song_dir / "notes.mid").write_bytes(build_synthetic_midi())
    (song_dir / "song.ogg").write_bytes(b"OggS" + b"\x00" * 64)
    return song_dir


class _FakeHTTPResponse(io.BytesIO):
    def __init__(self, payload: bytes, status: int = 200) -> None:
        super().__init__(payload)
        self.status = status
        self.headers = {}

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False


class TestGitHubUrlAndFiltering:
    """Tests for URL parsing, normalization, and candidate blob filtering."""

    def test_parse_github_repo_url_variants(self):
        ref1 = parse_github_repo_url(DEFAULT_GITHUB_REPO_URL)
        assert ref1.owner == "FEStoRB"
        assert ref1.repo == "FNFestivaltoRB"
        assert ref1.branch == "main"
        assert ref1.subpath == ""
        assert ref1.tree_api_url == (
            "https://api.github.com/repos/FEStoRB/FNFestivaltoRB/git/trees/main?recursive=1"
        )

        ref2 = parse_github_repo_url("https://github.com/FEStoRB/FNFestivaltoRB")
        assert ref2 == GitHubRepoRef("FEStoRB", "FNFestivaltoRB", "main", "")

        ref3 = parse_github_repo_url("https://www.github.com/owner/my-repo.git/")
        assert ref3 == GitHubRepoRef("owner", "my-repo", "main", "")

        ref4 = parse_github_repo_url(
            "https://github.com/FEStoRB/FNFestivaltoRB/tree/main/fest_full_conversions/rb3"
        )
        assert ref4 == GitHubRepoRef(
            "FEStoRB", "FNFestivaltoRB", "main", "fest_full_conversions/rb3"
        )

        ref5 = parse_github_repo_url("FEStoRB/FNFestivaltoRB")
        assert ref5 == GitHubRepoRef("FEStoRB", "FNFestivaltoRB", "main", "")

        url_enc = ref1.raw_file_url(
            "fest_returning_songs/4 Non Blondes - What's Up_"
        )
        assert (
            url_enc
            == "https://raw.githubusercontent.com/FEStoRB/FNFestivaltoRB/main/"
            "fest_returning_songs/4%20Non%20Blondes%20-%20What%27s%20Up_"
        )

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "https://gitlab.com/owner/repo",
            "https://github.com/onlyowner",
            "https://github.com/owner/repo/tree/",
            "not-a-repo",
            "https://github.com/owner/repo/blob/main/README.md",
        ],
    )
    def test_parse_github_repo_url_invalid(self, bad_url):
        with pytest.raises(ValueError):
            parse_github_repo_url(bad_url)

    def test_strip_known_con_extension_preserves_dots(self):
        assert strip_known_con_extension("Epic Games - S.O.M.P") == "Epic Games - S.O.M.P"
        assert (
            strip_known_con_extension("Pitbull - Fireball (ft. John Ryan)")
            == "Pitbull - Fireball (ft. John Ryan)"
        )
        assert strip_known_con_extension("Aqua - Barbie Girl.con") == "Aqua - Barbie Girl"
        assert strip_known_con_extension("Song.RB3CON") == "Song"

    def test_parse_song_artist_title(self):
        assert parse_song_artist_title("Aqua - Barbie Girl") == (
            "Aqua",
            "Barbie Girl",
        )
        assert parse_song_artist_title("Epic Games - S.O.M.P") == (
            "Epic Games",
            "S.O.M.P",
        )
        assert parse_song_artist_title("NoDashSong.con") == (
            "Unknown Artist",
            "NoDashSong",
        )

    def test_is_candidate_repo_song_filters_metadata_keeps_songs(self):
        assert is_candidate_repo_song("README.md", 8570) is False
        assert is_candidate_repo_song("FNF.png", 39262) is False
        assert is_candidate_repo_song("FortniteIDs.txt", 19551) is False
        assert is_candidate_repo_song("onyx.txt", 50000) is False
        assert is_candidate_repo_song(".gitattributes", 6000) is False
        assert is_candidate_repo_song(".github/workflows/ci.yml", 10000) is False
        assert is_candidate_repo_song("fest_basic_conversions/Tiny", 1024) is False

        assert is_candidate_repo_song("fest_returning_songs/Epic Games - S.O.M.P", 26624000) is True
        assert is_candidate_repo_song("fest_basic_conversions/Epic Games - For O.X.R.!", 10969088) is True
        assert (
            is_candidate_repo_song(
                "fest_basic_conversions/Lou Bega - Mambo No. 5 (A Little Bit of...)",
                16592896,
            )
            is True
        )
        assert is_candidate_repo_song("songs/Track.con", 8192) is True


class TestLocalScanAndDiffMatching:
    """Tests for scanning existing output folders and matching tricky song variants."""

    def test_tricky_real_world_name_matching(self, tmp_path):
        out_dir = tmp_path / "charts"
        out_dir.mkdir()

        # 1. Punctuation omitted in repo vs _ locally
        _make_valid_song_folder(out_dir, "4 Non Blondes - What's Up_", "4 Non Blondes", "What's Up?")
        _make_valid_song_folder(out_dir, "Alice in Chains - Would_", "Alice in Chains", "Would?")
        _make_valid_song_folder(
            out_dir, "Simple Plan - What's New Scooby-Doo_", "Simple Plan", "What's New Scooby-Doo?"
        )
        # 2. Ligatures & diacritics
        _make_valid_song_folder(out_dir, "Metallica - Lux Æterna", "Metallica", "Lux Æterna")
        _make_valid_song_folder(out_dir, "ROSÉ - APT. (ft. Bruno Mars)", "ROSÉ", "APT. (ft. Bruno Mars)")
        # 3. Trailing period in artist
        _make_valid_song_folder(out_dir, "The Notorious B.I.G. - Big Poppa", "The Notorious B.I.G.", "Big Poppa")
        # 4. Case differences
        _make_valid_song_folder(out_dir, "Epic Games - Dreamer (RB3 version)", "Epic Games", "Dreamer (RB3 version)")
        # 5. Colon-truncated repo filename vs full song.ini title
        _make_valid_song_folder(
            out_dir,
            "Post Malone - Sunflower - Spider-Man_ Into the Spider-Verse",
            "Post Malone",
            "Sunflower - Spider-Man: Into the Spider-Verse",
        )
        # 6. Non-Latin Unicode
        _make_valid_song_folder(out_dir, "YOASOBI - 夜に駆ける", "YOASOBI", "夜に駆ける")

        # 7. Corrupted/incomplete song folders MUST NOT be treated as existing!
        broken_no_mid = out_dir / "Aqua - Barbie Girl"
        broken_no_mid.mkdir()
        (broken_no_mid / "song.ini").write_text("[song]\nicon = fnf\n", encoding="utf-8")
        (broken_no_mid / "song.ogg").write_bytes(b"OggS" + b"\x00" * 64)

        broken_no_icon = out_dir / "Darude - Sandstorm"
        broken_no_icon.mkdir()
        (broken_no_icon / "song.ini").write_text("[song]\nname = Sandstorm\n", encoding="utf-8")
        (broken_no_icon / "notes.mid").write_bytes(build_synthetic_midi())
        (broken_no_icon / "song.ogg").write_bytes(b"OggS" + b"\x00" * 64)

        # 8. Hidden .tmp staging folder MUST be ignored!
        _make_valid_song_folder(out_dir, ".tmp_Green Day - Basket Case_1234", "Green Day", "Basket Case")

        index = scan_existing_output_songs(out_dir)
        assert len(index.song_folders) == 9

        # Existing tricky matches
        assert index.has_song("fest_returning_songs/4 Non Blondes - What's Up_")
        assert index.has_song("fest_returning_songs/Alice in Chains - Would")
        assert index.has_song("fest_full_conversions/Simple Plan - What's New Scooby-Doo")
        assert index.has_song("fest_full_conversions/Metallica - Lux Aeterna")
        assert index.has_song("fest_full_conversions/ROSE - APT. (ft. Bruno Mars)")
        assert index.has_song("fest_full_conversions/The Notorious B.I.G - Big Poppa")
        assert index.has_song("fest_full_conversions/rb3/Epic Games - Dreamer (RB3 Version)")
        assert index.has_song("fest_full_conversions/Post Malone - Sunflower - Spider-Man")
        assert index.has_song("fest_basic_conversions/YOASOBI - 夜に駆ける")

        # Missing / broken / staged songs MUST NOT match
        assert not index.has_song("fest_full_conversions/Aqua - Barbie Girl")
        assert not index.has_song("fest_full_conversions/Darude - Sandstorm")
        assert not index.has_song("fest_basic_conversions/Green Day - Basket Case")

    def test_plan_github_sync_overwrite_off_vs_on(self, tmp_path):
        out_dir = tmp_path / "charts"
        _make_valid_song_folder(out_dir, "Aqua - Barbie Girl", "Aqua", "Barbie Girl")

        tree_payload = json.dumps(
            {
                "truncated": False,
                "tree": [
                    {"path": "README.md", "type": "blob", "size": 8500, "sha": "s0"},
                    {"path": "FNF.png", "type": "blob", "size": 39000, "sha": "s1"},
                    {
                        "path": "fest_full_conversions/Aqua - Barbie Girl",
                        "type": "blob",
                        "size": 20590592,
                        "sha": "s2",
                    },
                    {
                        "path": "fest_full_conversions/Darude - Sandstorm",
                        "type": "blob",
                        "size": 18000000,
                        "sha": "s3",
                    },
                ],
            }
        ).encode("utf-8")

        def fake_urlopen(req, timeout=30.0):
            assert "api.github.com/repos/FEStoRB/FNFestivaltoRB/git/trees/main" in req.full_url
            return _FakeHTTPResponse(tree_payload)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            plan_skip = plan_github_sync(output_dir=out_dir, overwrite=False)
            assert plan_skip.total_repo_songs == 2
            assert plan_skip.local_existing_count == 1
            assert len(plan_skip.matched_existing) == 1
            assert len(plan_skip.missing_songs) == 1
            assert plan_skip.songs_to_convert[0].title == "Sandstorm"

            plan_force = plan_github_sync(output_dir=out_dir, overwrite=True)
            assert plan_force.total_repo_songs == 2
            assert len(plan_force.songs_to_convert) == 2


class TestGitHubBatchAndWorkerConversion:
    """End-to-end tests verifying zero-download skip and in-memory CON conversion."""

    def test_github_batch_converter_skips_existing_without_downloading(self, tmp_path):
        out_dir = tmp_path / "charts"
        _make_valid_song_folder(out_dir, "Aqua - Barbie Girl", "Aqua", "Barbie Girl")

        missing_con = build_complete_test_con(
            song_id="sandstorm",
            title="Sandstorm",
            artist="Darude",
            album="Before the Storm",
        )
        other_con = build_complete_test_con(
            song_id="barbiegirl",
            title="Barbie Girl",
            artist="Aqua",
            album="Aquarium",
        )

        tree_payload = json.dumps(
            {
                "truncated": False,
                "tree": [
                    {"path": "README.md", "type": "blob", "size": 8500, "sha": "r"},
                    {
                        "path": "fest_full_conversions/Aqua - Barbie Girl",
                        "type": "blob",
                        "size": len(other_con),
                        "sha": "a1",
                    },
                    {
                        "path": "fest_full_conversions/Darude - Sandstorm",
                        "type": "blob",
                        "size": len(missing_con),
                        "sha": "d1",
                    },
                ],
            }
        ).encode("utf-8")

        downloaded_urls: List[str] = []

        def fake_urlopen(req, timeout=30.0):
            url = req.full_url
            if "api.github.com/" in url:
                return _FakeHTTPResponse(tree_payload)
            downloaded_urls.append(url)
            if "Sandstorm" in url:
                return _FakeHTTPResponse(missing_con)
            if "Barbie%20Girl" in url:
                return _FakeHTTPResponse(other_con)
            raise AssertionError(f"Unexpected URL requested: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # 1. Dry run: ZERO downloads
            dry_stats = GitHubBatchConverter(
                output_dir=out_dir,
                overwrite=False,
                dry_run=True,
            ).run()
            assert downloaded_urls == []
            assert dry_stats.total_scanned == 2
            assert dry_stats.total_skipped == 1
            assert dry_stats.total_converted == 1

            # 2. Overwrite=False: ONLY missing song downloaded and converted
            stats = GitHubBatchConverter(
                output_dir=out_dir,
                overwrite=False,
                num_workers=2,
            ).run()
            assert len(downloaded_urls) == 1
            assert "Darude%20-%20Sandstorm" in downloaded_urls[0]
            assert stats.total_scanned == 2
            assert stats.total_skipped == 1
            assert stats.total_converted == 1
            assert stats.total_failed == 0
            assert is_valid_converted_song(out_dir / "Darude - Sandstorm")

            # 3. Overwrite=True: ALL repo songs downloaded and converted
            downloaded_urls.clear()
            stats_force = GitHubBatchConverter(
                output_dir=out_dir,
                overwrite=True,
                num_workers=2,
            ).run()
            assert len(downloaded_urls) == 2
            assert stats_force.total_scanned == 2
            assert stats_force.total_skipped == 0
            assert stats_force.total_converted == 2
            assert stats_force.total_failed == 0
            assert is_valid_converted_song(out_dir / "Aqua - Barbie Girl")

    def test_download_cancellation(self):
        cancel_event = threading.Event()
        valid_con = build_complete_test_con(title="Cancel Song", artist="Tester")
        # Make payload larger than a few chunks
        big_payload = valid_con + b"\x00" * 50000

        class SlowChunkResp:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self._pos = 0

            def read(self, n: int = -1) -> bytes:
                if self._pos >= len(self._data):
                    return b""
                end = min(len(self._data), self._pos + 1024)
                chunk = self._data[self._pos : end]
                self._pos = end
                cancel_event.set()
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("urllib.request.urlopen", return_value=SlowChunkResp(big_payload)):
            with pytest.raises(DownloadCancelledError):
                download_github_con_bytes(
                    "https://raw.githubusercontent.com/FEStoRB/FNFestivaltoRB/main/fest/Song",
                    cancel_event=cancel_event,
                    chunk_size=1024,
                )

    def test_worker_pool_github_convert_and_layer2_skip(self, tmp_path):
        out_dir = tmp_path / "charts"
        _make_valid_song_folder(out_dir, "Aqua - Barbie Girl", "Aqua", "Barbie Girl")

        missing_con = build_complete_test_con(
            song_id="sandstorm",
            title="Sandstorm",
            artist="Darude",
        )

        qm = QueueModel()
        entries = [
            GitHubSongEntry(
                repo_path="fest_full_conversions/Aqua - Barbie Girl",
                filename="Aqua - Barbie Girl",
                category="fest_full_conversions",
                artist="Aqua",
                title="Barbie Girl",
                size_bytes=len(missing_con),
                sha="a1",
                download_url="https://raw.githubusercontent.com/FEStoRB/FNFestivaltoRB/main/fest_full_conversions/Aqua%20-%20Barbie%20Girl",
            ),
            GitHubSongEntry(
                repo_path="fest_full_conversions/Darude - Sandstorm",
                filename="Darude - Sandstorm",
                category="fest_full_conversions",
                artist="Darude",
                title="Sandstorm",
                size_bytes=len(missing_con),
                sha="d1",
                download_url="https://raw.githubusercontent.com/FEStoRB/FNFestivaltoRB/main/fest_full_conversions/Darude%20-%20Sandstorm",
            ),
        ]
        items = qm.add_github_songs(entries)
        assert len(items) == 2
        assert items[0].source_type == "github"

        downloaded: List[str] = []

        def fake_download(entry_or_url, cancel_event=None, **kwargs):
            url = str(entry_or_url)
            downloaded.append(url)
            return missing_con

        ev_q: queue.Queue[WorkerEvent] = queue.Queue()
        pool = ConversionWorkerPool()
        cfg = AppConfig(
            output_dir=str(out_dir),
            overwrite=False,
            worker_threads=2,
            stem_threads=2,
            use_github_source=True,
        )

        with patch(
            "fnf_fast_converter.src.gui_worker.download_github_con_bytes",
            side_effect=fake_download,
        ):
            started = pool.start_conversion(items=items, config=cfg, event_queue=ev_q)
            assert started is True

            deadline = time.time() + 15.0
            events: List[WorkerEvent] = []
            while time.time() < deadline:
                try:
                    ev = ev_q.get(timeout=0.1)
                    events.append(ev)
                    if ev.event_type == WorkerEventType.BATCH_FINISHED:
                        break
                except queue.Empty:
                    pass

        assert len(downloaded) == 1
        assert "Sandstorm" in downloaded[0]
        event_types_by_id = {
            ev.item_id: ev.event_type
            for ev in events
            if ev.item_id and ev.event_type in (
                WorkerEventType.ITEM_COMPLETED,
                WorkerEventType.ITEM_SKIPPED,
                WorkerEventType.ITEM_ERROR,
            )
        }
        assert event_types_by_id[items[0].id] == WorkerEventType.ITEM_SKIPPED
        assert event_types_by_id[items[1].id] == WorkerEventType.ITEM_COMPLETED
        assert is_valid_converted_song(out_dir / "Darude - Sandstorm")


class TestGitHubConfigPersistence:
    """Tests for AppConfig persistence and legacy config migration."""

    def test_config_persists_github_fields_and_loads_legacy(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        # Legacy config without new keys
        cfg_file.write_text(
            json.dumps({"output_dir": str(tmp_path / "out"), "overwrite": False}),
            encoding="utf-8",
        )
        mgr = ConfigManager(custom_path=cfg_file)
        loaded_legacy = mgr.load()
        assert loaded_legacy.use_github_source is False
        assert loaded_legacy.github_repo_url == DEFAULT_GITHUB_REPO_URL

        # Save with GitHub source enabled
        loaded_legacy.use_github_source = True
        loaded_legacy.github_repo_url = "https://github.com/custom/repo/tree/dev"
        assert mgr.save(loaded_legacy) is True

        reloaded = ConfigManager(custom_path=cfg_file).load()
        assert reloaded.use_github_source is True
        assert reloaded.github_repo_url == "https://github.com/custom/repo/tree/dev"


class TestDesktopGUIGitHubSource:
    """Headless CustomTkinter tests verifying GitHub source controls and scan wiring."""

    def test_desktop_gui_github_controls_and_scan_flow(self, tmp_path):
        import os
        import sys

        if not (os.environ.get("DISPLAY") or sys.platform.startswith("win")):
            pytest.skip("No X11 DISPLAY available for headless CustomTkinter test")

        from fnf_fast_converter.src.gui_app import FastConverterApp

        out_dir = tmp_path / "charts"
        _make_valid_song_folder(out_dir, "Aqua - Barbie Girl", "Aqua", "Barbie Girl")

        missing_con = build_complete_test_con(
            song_id="sandstorm",
            title="Sandstorm",
            artist="Darude",
        )
        tree_payload = json.dumps(
            {
                "truncated": False,
                "tree": [
                    {"path": "README.md", "type": "blob", "size": 8500, "sha": "r"},
                    {
                        "path": "fest_full_conversions/Aqua - Barbie Girl",
                        "type": "blob",
                        "size": 20000000,
                        "sha": "a1",
                    },
                    {
                        "path": "fest_full_conversions/Darude - Sandstorm",
                        "type": "blob",
                        "size": len(missing_con),
                        "sha": "d1",
                    },
                ],
            }
        ).encode("utf-8")

        app = FastConverterApp(custom_config_path=tmp_path / "desktop_cfg.json")
        app.withdraw()
        try:
            app.settings_toolbar.set_output_dir(str(out_dir))
            assert app.settings_toolbar.var_use_github.get() is False
            assert app.settings_toolbar.btn_scan_github.cget("state") == "disabled"

            app.settings_toolbar.set_github_source(True, DEFAULT_GITHUB_REPO_URL)
            app.update()
            assert app.config.use_github_source is True
            assert app.settings_toolbar.btn_scan_github.cget("state") == "normal"

            with patch(
                "urllib.request.urlopen",
                return_value=_FakeHTTPResponse(tree_payload),
            ):
                plan = plan_github_sync(
                    output_dir=out_dir,
                    repo_url=DEFAULT_GITHUB_REPO_URL,
                    overwrite=False,
                )
            app._apply_github_scan_result(plan, auto_start=False)
            app.update()

            items = app.queue_model.get_items()
            assert len(items) == 1
            assert items[0].source_type == "github"
            assert items[0].title == "Sandstorm"
        finally:
            app.worker_pool.shutdown(wait=False)
            app.destroy()

