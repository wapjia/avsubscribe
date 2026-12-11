import base64
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from importlib.util import find_spec
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app.bin import app


POSTER = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAUAAAACCAIAAAAfCIEKAAAAFUlEQVR4nGP8zwACjAwQmoEJQsEBADZDAgM9HBeyAAAAAElFTkSuQmCC")


class LocalVideoLibraryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        for name, value in {
            "DATA_ROOT": self.root, "LOCAL_VIDEO_DATABASE": self.root / "library.sqlite3",
            "RECORDS_FILE": self.root / "records.json", "SETTINGS_FILE": self.root / "settings.json",
            "DISABLED_FILE": self.root / "disabled",
        }.items():
            self.enterContext(patch.object(app, name, value))
        self.subscriptions = [{"id": owner, "performer": owner.upper(), "download_dir": str(self.root / owner)}
                              for owner in ("a", "b")]
        self.enterContext(patch.object(app, "list_subscriptions", return_value=self.subscriptions))

    def file(self, owner, code, rank, *, folder="", title="", original="", date="", dmm="", added="2026-01-01",
             source=None):
        directory = self.root / owner / (folder or code)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{code}.mp4"
        if not path.exists():
            if source is None:
                path.write_bytes(b"video")
            else:
                os.link(source, path)
        stamp = path.stat()
        with closing(app.connect_video_database()) as db, db:
            db.execute(
                """INSERT OR IGNORE INTO local_videos
                   (subscription_id, code, rank_json, rank_source, rank_title, updated_at, added_at)
                   VALUES (?, ?, ?, 'M-Team', '', ?, ?)""", (owner, code, json.dumps(rank), added, added),
            )
            db.execute(
                """INSERT INTO local_video_files
                   (subscription_id, code, path, name, size, mtime_ns, rank_json, nfo_title, nfo_original_title, nfo_date, library_dmm_code)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (owner, code, str(path), path.name, stamp.st_size, stamp.st_mtime_ns, json.dumps(rank), title, original, date, dmm),
            )
        return path

    def test_collapses_hardlinks_and_versions_then_uses_the_matching_files_artwork(self):
        hd = self.file("a", "ABC-001", [1, 2, 2], folder="1080", title="ABC-001 共同影片", date="2025-05-01", added="2025-10-01")
        ultra = self.file("a", "ABC-001", [2, 1, 2], folder="4k")
        copy = self.file("b", "ABC-001", [2, 1, 2], source=ultra)
        self.file("b", "ABC-002", [1, 2, 2])
        self.file("deleted", "ABC-003", [2, 2, 2])
        with closing(app.connect_video_database()) as db, db:
            for file in (hd, ultra, copy):
                (file.parent / "poster.png").write_bytes(POSTER)
                (file.parent / "screenshot-1.png").write_bytes(POSTER)
                db.execute("""INSERT INTO local_video_covers(directory, code, source_id, source_url, filename, poster_filename)
                              VALUES (?, 'ABC-001', '', '', '', 'poster.png')""", (str(file.parent),))
                db.execute("""INSERT INTO local_video_screenshots(directory,code,position,source_url,filename)
                              VALUES (?, 'ABC-001',1,'','screenshot-1.png')""", (str(file.parent),))

        page = app.get_local_video_page()
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["videos"][0]["video_path"], str(hd))
        filtered = app.get_local_video_page(subscription_id="a", resolution="4k", year="2025", keyword="abc001 共同")
        self.assertEqual(filtered["total"], 1)
        item = filtered["videos"][0]
        self.assertEqual((item["video_path"], item["title"], item["added_at"]), (str(ultra), "ABC-001 共同影片", "2025-10-01"))
        self.assertEqual(parse_qs(urlsplit(item["poster_image"]).query)["file"], [str(ultra)])
        gallery = app.get_local_gallery("a", "ABC-001", video_path=str(ultra))
        self.assertEqual(gallery["poster_path"], str(ultra.parent / "poster.png"))
        self.assertEqual(gallery["screenshots"][0]["path"], str(ultra.parent / "screenshot-1.png"))
        self.assertEqual(parse_qs(urlsplit(item["screenshot_thumbnail"]).query)["file"], [str(ultra)])
        self.assertEqual(app.get_local_cover_image("a", "ABC-001", poster=True, video_path=str(ultra))[1], POSTER)
        self.assertIsNone(app.get_local_cover_image("a", "ABC-001", poster=True, video_path=str(copy)))
        self.assertEqual(app.get_local_video_page(subscription_id="b", resolution="4k")["videos"][0]["video_path"], str(copy))
        self.assertEqual(app.get_local_video_page(subscription_id="a", resolution="other")["total"], 0)

    def test_sort_orders_dates_titles_and_time_with_unknown_dates_last(self):
        self.file("a", "XYZ-001", [1, 0, 0], title="XYZ-001 Beta", date="2024-04-30", added="2026-03-01")
        self.file("a", "XYZ-002", [1, 0, 0], title="Alpha", original="原文タイトル", date="2025", added="2026-01-01")
        self.file("a", "XYZ-003", [0, 0, 0], title="Gamma", added="2026-02-01")
        self.file("b", "XYZ-004", [0, 0, 0], title="alpha", date="2024-04-30", added="2026-02-01")

        cases = {
            ("release", "asc"): [1, 4, 2, 3], ("release", "desc"): [2, 1, 4, 3],
            ("title", "asc"): [1, 2, 3, 4], ("title", "desc"): [4, 3, 2, 1],
            ("added", "asc"): [2, 3, 4, 1], ("added", "desc"): [1, 3, 4, 2],
        }
        for (sort, order), expected in cases.items():
            with self.subTest(sort=sort, order=order):
                videos = app.get_local_video_page(sort=sort, order=order)["videos"]
                self.assertEqual([item["code"] for item in videos], [f"XYZ-{index:03}" for index in expected])
        self.assertEqual(app.get_local_video_page(year="unknown")["videos"][0]["code"], "XYZ-003")
        self.assertEqual(app.get_local_video_page(keyword="ＸＹＺ-002 原文")["total"], 1)
        self.assertEqual(app.get_local_video_page()["filters"]["years"], ["2025", "2024", "unknown"])

    def test_keyset_paging_is_stable_and_searches_beyond_the_first_page(self):
        for index in range(1, 102):
            self.file("a", f"PAT-{index:03}", [1, 0, 0], title="Same", date="2024")
        codes = []
        cursor = ""
        with patch.object(app, "mteam_json", side_effect=AssertionError("network")), patch.object(
            app, "scan_local_releases", side_effect=AssertionError("scan")
        ):
            for size in (48, 48, 5):
                page = app.get_local_video_page(sort="title", order="desc", cursor=cursor)
                self.assertEqual((page["total"], len(page["videos"])), (101, size))
                self.assertEqual("filters" in page, not cursor)
                cursor = page["next_cursor"]
                codes.extend(item["code"] for item in page["videos"])
                if cursor:
                    with self.assertRaises(app.AppError):
                        app.get_local_video_page(sort="title", order="asc", cursor=cursor)
            self.assertIsNone(cursor)
            self.assertEqual(codes, [f"PAT-{index:03}" for index in range(101, 0, -1)])
            self.assertEqual(app.get_local_video_page(keyword="PAT101")["total"], 1)

    def test_release_cursor_crosses_into_unknown_dates_and_keeps_code_order(self):
        for index, date in enumerate(("2025", "2024", "", ""), 1):
            self.file("a", f"DEMO-{index:03}", [1, 0, 0], date=date)
        with patch.object(app.video_library, "PAGE_SIZE", 1):
            for order, expected in (("asc", [2, 1, 3, 4]), ("desc", [1, 2, 3, 4])):
                cursor = ""
                for index in expected:
                    page = app.get_local_video_page(order=order, cursor=cursor)
                    self.assertEqual(page["videos"][0]["code"], f"DEMO-{index:03}")
                    cursor = page["next_cursor"]
                self.assertIsNone(cursor)

    def test_followup_reuses_initial_count_and_accepts_a_legacy_cursor(self):
        self.file("a", "DEMO-001", [1, 0, 0], date="2025")
        self.file("a", "DEMO-002", [1, 0, 0], date="2024")
        with patch.object(app.video_library, "PAGE_SIZE", 1):
            first = app.get_local_video_page()
            cursor = first["next_cursor"]
            self.assertEqual(first["total"], 2)
            decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            old_cursor = base64.urlsafe_b64encode(json.dumps(decoded[:4]).encode()).decode().rstrip("=")
            self.file("a", "DEMO-003", [1, 0, 0], date="2023")
            followup = app.get_local_video_page(cursor=cursor)
            self.assertEqual(followup["videos"][0]["code"], "DEMO-002")
            self.assertEqual(followup["total"], 2)
            self.assertEqual(app.get_local_video_page(cursor=old_cursor)["total"], 3)
            self.assertEqual(app.get_local_video_page()["total"], 3)

    def test_title_sort_uses_code_prefix_and_numeric_serial_across_pages(self):
        self.file("a", "ABC-99", [1, 0, 0], title="【abc—99】ABC99: Zebra")
        self.file("a", "ABC-100", [1, 0, 0], title="Alpha")
        self.file("a", "FC2-PPV-12345", [1, 0, 0], title="[FC2 PPV12345] Beta")
        expected = ["ABC-99 Zebra", "ABC-100 Alpha", "FC2-PPV-12345 Beta"]
        with patch.object(app.video_library, "PAGE_SIZE", 1):
            for order, titles in (("asc", expected), ("desc", expected[::-1])):
                cursor = ""
                for title in titles:
                    page = app.get_local_video_page(sort="title", order=order, cursor=cursor)
                    self.assertEqual(page["videos"][0]["title"], title)
                    cursor = page["next_cursor"]
                self.assertIsNone(cursor)

    @unittest.skipUnless(find_spec("PIL"), "Pillow is required to check thumbnail output")
    def test_small_artwork_is_background_cached_and_original_stays_available(self):
        from PIL import Image

        video = self.file("a", "THM-001", [1, 0, 0])
        other = self.file("a", "THM-002", [1, 0, 0])
        poster = video.parent / "poster.png"
        image = Image.new("RGB", (1040, 1500), "#8f9471")
        image.save(poster)
        screenshot = other.parent / "screenshot-1.png"
        screenshot.write_bytes(POSTER)
        with closing(app.connect_video_database()) as db, db:
            db.execute("""INSERT INTO local_video_covers(directory,code,source_id,source_url,filename,poster_filename)
                          VALUES (?, 'THM-001','','','','poster.png')""", (str(video.parent),))
            db.execute("""INSERT INTO local_video_screenshots(directory,code,position,source_url,filename)
                          VALUES (?, 'THM-002',1,'','screenshot-1.png')""", (str(other.parent),))
        with patch.object(app.cover_images, "card_thumbnail", side_effect=AssertionError("request encoded an image")):
            first = app.get_local_video_page()["videos"][0]
            self.assertIn("poster_image", first)
            self.assertNotIn("thumbnail_image", first)

        cursor = app.backfill_library_thumbnails_batch(max_new=1)
        self.assertGreater(cursor, 0)
        page = app.get_local_video_page()["videos"]
        self.assertEqual(page[0]["thumbnail_source"], "poster")
        self.assertNotIn("thumbnail_image", page[1])
        with Image.open(app.library_thumbnail_path(poster, poster.stat())) as small:
            self.assertEqual(small.format, "JPEG")
            self.assertEqual(small.size[0], 480)
            self.assertLessEqual(small.size[1], 720)
        self.assertEqual(app.get_local_cover_image("a", "THM-001", poster=True, video_path=str(video))[1], poster.read_bytes())
        subscription = app.get_subscription_videos("a")["videos"][0]
        self.assertEqual(subscription["thumbnail_image"], page[0]["thumbnail_image"])
        self.assertEqual(subscription["thumbnail_source"], "poster")
        self.assertIn("/poster-image?v=", subscription["poster_image"])

        self.assertIsNone(app.backfill_library_thumbnails_batch(cursor, time_budget=10))
        page = app.get_local_video_page()["videos"]
        self.assertEqual(page[1]["thumbnail_source"], "screenshot")
        with Image.open(app.library_thumbnail_path(screenshot, screenshot.stat())) as small:
            self.assertEqual(small.size, (5, 2))
        with patch.object(app.cover_images, "card_thumbnail", wraps=app.cover_images.card_thumbnail) as encode:
            self.assertIsNone(app.backfill_library_thumbnails_batch(time_budget=10))
            encode.assert_not_called()
        previous = app.library_thumbnail_path(poster, poster.stat())
        Image.new("RGB", image.size, "#686d89").save(poster)
        self.assertNotIn("thumbnail_image", app.get_local_video_page()["videos"][0])
        self.assertIsNone(app.backfill_library_thumbnails_batch(time_budget=10))
        current = app.library_thumbnail_path(poster, poster.stat())
        self.assertNotEqual(previous, current)
        self.assertFalse(previous.exists())
        self.assertTrue(current.exists())

    def test_subscription_detail_reuses_the_directory_inventory_for_nfo_and_subtitles(self):
        video = self.file("a", "ABC-001", [0, 0, 0])
        video.with_suffix(".nfo").write_text("<movie><title>示例标题</title></movie>", encoding="utf-8")
        subtitle = video.with_suffix(".zh.srt")
        subtitle.write_text("字幕", encoding="utf-8")
        with patch.object(Path, "glob", side_effect=AssertionError("must reuse directory listing")), patch.object(
            Path, "iterdir", side_effect=AssertionError("must reuse directory listing")
        ), patch.object(app, "local_directory_inventory", wraps=app.local_directory_inventory) as inventory:
            result = app.get_subscription_videos("a")
        inventory.assert_called_once()
        row = result["videos"][0]
        self.assertEqual(row["title"], "示例标题")
        self.assertEqual(row["files"][0]["subtitle_paths"], [str(subtitle)])
        self.assertTrue(row["files"][0]["has_nfo"])

    def test_upgrade_recovers_dmm_and_nfo_metadata_and_preserves_first_index_time(self):
        video = self.file("a", "ABC-001", [2, 0, 0], date=None, dmm="example", added="2024-03-12")
        nfo = video.with_suffix(".nfo")
        nfo.write_text("<movie><title>本地标题</title><premiered>2022/2/3</premiered></movie>", encoding="utf-8")
        with closing(app.connect_video_database()) as db, db:
            db.execute("UPDATE local_videos SET added_at=''")
            db.execute("""INSERT INTO dmm_screenshot_catalog(dmm_code,urls_json,checked_at,title,title_zh,response_json)
                          VALUES ('example','[]',0,'Original','缓存标题',?)""",
                       (json.dumps({"data": {"releaseDate": "2025/4/9"}}),))
            db.execute("PRAGMA user_version=3")
        page = app.get_local_video_page()
        self.assertEqual(page["videos"][0]["release_date"], "2025-04-09")
        self.assertEqual(app.backfill_library_nfo_batch(limit=1), 1)
        self.assertEqual(app.backfill_library_nfo_batch(limit=1), 0)
        with closing(app.connect_video_database()) as db, db:
            db.execute("DELETE FROM dmm_screenshot_catalog")
        self.assertEqual(app.get_local_video_page()["videos"][0]["title"], "ABC-001 本地标题")
        self.assertEqual(app.get_local_video_page()["videos"][0]["release_date"], "2022-02-03")
        nfo.write_text("<movie><title>新标题</title><year>2026</year></movie>", encoding="utf-8")
        app.index_subscription_videos("a", app.scan_local_releases(str(self.root / "a")), {})
        item = app.get_local_video_page()["videos"][0]
        self.assertEqual((item["release_date"], item["title"], item["added_at"]), ("2026", "ABC-001 新标题", "2024-03-12"))

    def test_startup_setting_round_trips_and_keeps_legacy_default(self):
        with patch.object(app, "prune_activity_logs"):
            self.assertEqual(app.public_settings()["startup_page"], "dashboard")
            for page in ("actresses", "local_videos", "dashboard"):
                self.assertEqual(app.save_settings({"startup_page": page})["startup_page"], page)
                self.assertEqual(app.public_settings()["startup_page"], page)
            with self.assertRaises(app.AppError):
                app.save_settings({"startup_page": "settings"})
        app.write_json(app.SETTINGS_FILE, {"startup_page": "obsolete"})
        self.assertEqual(app.public_settings()["startup_page"], "dashboard")

    def test_library_endpoint_accepts_combined_filters_and_rejects_invalid_cursor(self):
        self.file("a", "DEMO-001", [1, 0, 0], date="2025")
        with patch.object(app, "request_path", return_value="/api/local-videos"), patch.object(app, "emit_json") as emit:
            with patch.dict(os.environ, {"REQUEST_METHOD": "GET", "QUERY_STRING": "year=2025&resolution=1080p&keyword=demo001"}):
                app.handle_request()
            self.assertEqual(emit.call_args.args[0], "200 OK")
            self.assertEqual(emit.call_args.args[1]["total"], 1)
            with patch.dict(os.environ, {"REQUEST_METHOD": "GET", "QUERY_STRING": "cursor=invalid"}):
                app.handle_request()
            self.assertEqual(emit.call_args.args[0], "400 Bad Request")
