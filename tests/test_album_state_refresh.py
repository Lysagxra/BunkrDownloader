"""Regression coverage for album-listing refresh and filename aliases."""

from __future__ import annotations

import tempfile
import unittest
from argparse import Namespace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import downloader as downloader_module
from src.crawlers.crawler_utils import build_filename_candidates
from src.downloaders.album_downloader import AlbumDownloader
from src.misc.file_utils import choose_existing_filename
from src.models import AlbumInfo, SessionInfo, UrlInfo
from src.enums import UrlType


class AlbumListingRefreshTests(unittest.IsolatedAsyncioTestCase):
    """Every run must discover new pages while retaining cached download records."""

    async def test_cached_listing_is_refreshed_and_records_are_kept(self) -> None:
        """New listing pages are returned without dropping cached items or dates."""
        old_date = datetime(2026, 1, 1)
        new_date = datetime(2026, 1, 2)
        cached_state = {
            "album_id": "ABC",
            "item_pages": ["old-1", "old-2"],
            "items": {"old-1": {"filename": "one.mp4", "status": "completed"}},
            "item_dates": {"old-1": old_date, "old-2": old_date},
        }
        url_info = UrlInfo(
            "https://bunkr.cr/a/ABC",
            UrlType.ALBUM,
            soup=SimpleNamespace(),
        )
        extract = AsyncMock(
            return_value=(
                ["old-1", "old-2", "new-3"],
                {"old-1": None, "old-2": old_date, "new-3": new_date},
            ),
        )

        with (
            patch.object(
                downloader_module,
                "load_album_state",
                return_value=cached_state,
            ),
            patch.object(
                downloader_module,
                "get_host_page",
                return_value="https://bunkr.cr",
            ),
            patch.object(
                downloader_module,
                "extract_all_album_item_pages",
                new=extract,
            ),
        ):
            pages, items, dates = await downloader_module.resolve_album_items(
                url_info,
                "unused",
                "ABC",
            )

        self.assertEqual(pages, ["old-1", "old-2", "new-3"])
        self.assertEqual(items, cached_state["items"])
        self.assertEqual(dates["old-1"], old_date)
        self.assertEqual(dates["new-3"], new_date)
        extract.assert_awaited_once()

    async def test_failed_listing_refresh_falls_back_to_cache(self) -> None:
        """A transient crawl failure must not discard the pages already saved."""
        cached_state = {
            "album_id": "ABC",
            "item_pages": ["old-1"],
            "items": {"old-1": {"filename": "one.mp4", "status": "failed"}},
            "item_dates": {},
        }
        url_info = UrlInfo(
            "https://bunkr.cr/a/ABC",
            UrlType.ALBUM,
            soup=SimpleNamespace(),
        )

        with (
            patch.object(
                downloader_module,
                "load_album_state",
                return_value=cached_state,
            ),
            patch.object(
                downloader_module,
                "get_host_page",
                return_value="https://bunkr.cr",
            ),
            patch.object(
                downloader_module,
                "extract_all_album_item_pages",
                new=AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            pages, items, dates = await downloader_module.resolve_album_items(
                url_info,
                "unused",
                "ABC",
            )

        self.assertEqual(pages, ["old-1"])
        self.assertEqual(items, cached_state["items"])
        self.assertEqual(dates, {})

    async def test_refreshed_listing_is_saved_even_with_cached_items(self) -> None:
        """The state file must receive new pages, not only the old cached records."""
        pages = ["old-1", "new-2"]
        cached_items = {"old-1": {"filename": "one.mp4", "status": "completed"}}
        dates = {"new-2": datetime(2026, 1, 2)}
        url_info = UrlInfo(
            "https://bunkr.cr/a/ABC",
            UrlType.ALBUM,
            soup=SimpleNamespace(),
        )
        session_info = SessionInfo(
            args=Namespace(clean_name=False),
            bunkr_status={},
            download_path="unused",
        )
        live_manager = Mock()

        with (
            patch.object(
                downloader_module,
                "resolve_album_items",
                new=AsyncMock(return_value=(pages, cached_items, dates)),
            ),
            patch.object(downloader_module, "save_album_state") as save,
        ):
            result = await downloader_module.get_item_pages_with_cache(
                url_info,
                "ABC",
                session_info,
                live_manager,
            )

        self.assertEqual(result, (pages, cached_items, dates))
        save.assert_called_once_with("unused", "ABC", pages, cached_items, dates)


class FilenameAliasTests(unittest.TestCase):
    """Existing downloads must be found even when the CDN filename now has a UUID."""

    def test_original_name_is_a_candidate_for_uuid_url_name(self) -> None:
        """A UUID-suffixed URL filename does not hide the older original filename."""
        candidates = build_filename_candidates(
            "Lunary AI 5.5 Winter.mp4",
            "Lunary AI 5.5 Winter-13062b92-00e8-4dba-8bcc-937fa36d6f9e.mp4",
            clean_name=False,
        )
        self.assertEqual(
            candidates,
            [
                "Lunary AI 5.5 Winter-13062b92-00e8-4dba-8bcc-937fa36d6f9e.mp4",
                "Lunary AI 5.5 Winter.mp4",
            ],
        )

    def test_clean_name_uses_only_original_name(self) -> None:
        """--clean-name keeps its existing single-name behavior."""
        self.assertEqual(
            build_filename_candidates(
                "clip.mp4",
                "clip-1234.mp4",
                clean_name=True,
            ),
            ["clip.mp4"],
        )

    def test_existing_old_name_wins_over_missing_new_name(self) -> None:
        """The file already on disk is selected instead of a new UUID name."""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "clip.mp4").write_bytes(b"already downloaded")
            chosen = choose_existing_filename(
                directory,
                ["clip-1234.mp4", "clip.mp4"],
            )
        self.assertEqual(chosen, "clip.mp4")

    def test_saved_filename_is_kept_when_no_final_file_exists(self) -> None:
        """A prior state name is retained so partial downloads keep resuming."""
        with tempfile.TemporaryDirectory() as directory:
            chosen = choose_existing_filename(
                directory,
                ["clip-1234.mp4", "clip.mp4"],
                fallback="clip-saved.mp4",
            )
        self.assertEqual(chosen, "clip-saved.mp4")

    def test_new_item_uses_preferred_new_name(self) -> None:
        """When nothing exists yet, the current preferred filename is returned."""
        with tempfile.TemporaryDirectory() as directory:
            chosen = choose_existing_filename(
                directory,
                ["clip-1234.mp4", "clip.mp4"],
            )
        self.assertEqual(chosen, "clip-1234.mp4")

    def test_album_resolution_chooses_existing_original_file(self) -> None:
        """Album resolution reuses the old on-disk name when the state is gone."""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "clip.mp4").write_bytes(b"already downloaded")
            album = AlbumInfo(album_id="ABC", item_pages=["https://bunkr.cr/f/item"])
            downloader = AlbumDownloader(
                session_info=SessionInfo(
                    args=Namespace(clean_name=False),
                    bunkr_status={},
                    download_path=directory,
                ),
                album_info=album,
                live_manager=Mock(),
            )
            with (
                patch.object(
                    downloader,
                    "_fetch_page_with_retries",
                    new=AsyncMock(return_value=object()),
                ),
                patch(
                    "src.downloaders.album_downloader."
                    "get_download_info_with_candidates",
                    new=AsyncMock(
                        return_value=(
                            "https://cdn.example/clip-1234.mp4",
                            "clip-1234.mp4",
                            None,
                            ["clip-1234.mp4", "clip.mp4"],
                        ),
                    ),
                ),
            ):
                info = asyncio_run(
                    downloader._resolve_item_download("https://bunkr.cr/f/item"),
                )

        self.assertEqual(info.filename, "clip.mp4")


def asyncio_run(coroutine: object) -> object:
    """Run one coroutine without leaking an event loop into other tests."""
    import asyncio

    return asyncio.run(coroutine)


if __name__ == "__main__":
    unittest.main()
