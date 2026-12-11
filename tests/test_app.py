import io
import json
import hashlib
import concurrent.futures
import os
import sqlite3
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from email.message import Message
from unittest.mock import patch

from app.bin import app


def torrent_bytes(name="demo"):
    return b"d4:infod4:name" + str(len(name.encode())).encode() + b":" + name.encode() + b"ee"


class FakeResponse(io.BytesIO):
    def __init__(self, body=b"", status=200, headers=None):
        super().__init__(body)
        self.status = status
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def geturl(self):
        return "https://api.m-team.cc/api/torrent/search"


class FakeDownloader:
    def __init__(self, hash_value="newhash", complete=False):
        self.hash_value = hash_value
        self.complete = complete
        self.added = []
        self.removed = []

    def add(self, data, title, download_dir):
        self.added.append((data, title, download_dir))
        return self.hash_value

    def list_tasks(self, hashes=None):
        return {self.hash_value: {"progress": 1.0 if self.complete else .42, "complete": self.complete}}

    def remove(self, info_hash, delete_data=True):
        self.removed.append((info_hash, delete_data))


class FileMetadataDownloader(FakeDownloader):
    def __init__(self, tasks, files, metadata):
        super().__init__()
        self.tasks, self.files, self.metadata = tasks, files, metadata
        self.list_calls = 0
        self.file_calls = []
        self.metadata_calls = []

    def list_tasks(self, hashes=None):
        self.list_calls += 1
        return self.tasks

    def list_task_files(self, info_hash):
        self.file_calls.append(info_hash)
        return self.files[info_hash]

    def task_mteam_metadata(self, info_hash):
        self.metadata_calls.append(info_hash)
        return self.metadata[info_hash]


class ReleaseLogicTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.enterContext(patch.object(app, "DATA_ROOT", root))
        self.enterContext(patch.object(app, "LOCAL_VIDEO_DATABASE", root / "local-videos.sqlite3"))

    def test_recent_videos_uses_indexed_file_time_and_local_poster(self):
        root = Path(app.DATA_ROOT)
        video_dir = root / "subscription" / "IPX-123"
        video_dir.mkdir(parents=True)
        video = video_dir / "IPX-123.mp4"
        video.write_bytes(b"video")
        poster = video_dir / "IPX-123-poster.jpg"
        poster.write_bytes(b"poster")
        cover = video_dir / "fansrt.jpg"
        screenshot = video_dir / "screenshot-1.jpg"
        jpeg = b"\xff\xd8\xff" + b"artwork-data" + b"\xff\xd9"
        cover.write_bytes(jpeg)
        screenshot.write_bytes(jpeg)
        mtime_ns = video.stat().st_mtime_ns
        with closing(app.connect_video_database()) as connection, connection:
            connection.execute(
                """INSERT INTO local_videos(subscription_id, code, rank_json, rank_source, rank_title, updated_at)
                   VALUES ('sub-1', 'IPX-123', '[]', 'NFO', 'Local title', 'now')"""
            )
            connection.execute(
                """INSERT INTO local_video_files(subscription_id, code, path, name, size, mtime_ns)
                   VALUES ('sub-1', 'IPX-123', ?, ?, ?, ?)""",
                (str(video), video.name, video.stat().st_size, mtime_ns),
            )
            connection.execute(
                """INSERT INTO local_video_covers(directory, code, source_id, source_url, filename, dmm_code, poster_filename)
                   VALUES (?, 'IPX-123', '', '', ?, 'dmm123', ?)""",
                (str(video_dir), cover.name, poster.name),
            )
            connection.execute(
                """INSERT INTO local_video_screenshots(directory, code, position, source_url, filename)
                   VALUES (?, 'IPX-123', 1, '', ?)""",
                (str(video_dir), screenshot.name),
            )
            connection.execute(
                """INSERT INTO dmm_screenshot_catalog(dmm_code, urls_json, checked_at, title, title_zh)
                   VALUES ('dmm123', '[]', 0, 'Original title', 'Translated title')"""
            )
        with patch.object(app, "list_subscriptions", return_value=[
            {"id": "sub-1", "performer": "Test Actress"},
        ]):
            result = app.get_recent_videos()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["code"], "IPX-123")
        self.assertEqual(result[0]["title"], "Translated title")
        self.assertEqual(result[0]["video_path"], str(video))
        self.assertIn("/poster-image?v=", result[0]["poster_image"])
        self.assertIn("/cover-image?v=", result[0]["cover_image"])
        self.assertIn("/screenshots/1?v=", result[0]["screenshot_thumbnail"])
        for key in ("poster_image", "cover_image", "screenshot_thumbnail"):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(result[0][key]).query)
            self.assertEqual(query["file"], [str(video)])
        self.assertIsNone(app.get_local_cover_image("sub-1", "IPX-123", poster=True, video_path=str(video)))
        self.assertEqual(app.get_local_cover_image("sub-1", "IPX-123", video_path=str(video)), ("image/jpeg", jpeg))
        self.assertEqual(app.get_local_screenshot_image("sub-1", "IPX-123", 1, video_path=str(video)), ("image/jpeg", jpeg))

    def test_es_module_assets_are_served_with_javascript_mime_types(self):
        self.assertEqual(app.WEB_MEDIA_TYPES[".js"], "application/javascript; charset=utf-8")
        self.assertEqual(app.WEB_MEDIA_TYPES[".mjs"], "application/javascript; charset=utf-8")

    def test_mteam_id_backfill_helpers_parse_comment_and_filter_trackers(self):
        self.assertEqual(app.mteam_id_from_torrent_comment("1294522"), "1294522")
        self.assertEqual(app.mteam_id_from_torrent_comment("https://kp.m-team.cc/detail/1289514"), "1289514")
        self.assertEqual(app.mteam_id_from_torrent_comment("M-Team ID: 1283063"), "1283063")
        self.assertEqual(app.mteam_id_from_torrent_comment("unrelated comment"), "")
        self.assertTrue(app.has_mteam_tracker([{"url": "https://tracker.M-Team.cc/announce"}]))
        self.assertTrue(app.has_mteam_tracker([{"url": "udp://bt1.manfuz.co:8080/announce"}]))
        self.assertFalse(app.has_mteam_tracker([{"url": "https://tracker.example.com/announce"}]))

    def test_normalizes_number_from_titles(self):
        self.assertEqual(app.normalize_code("三上悠亚 SSNI 618 4K"), "SSNI-618")
        self.assertEqual(app.normalize_code("IPX_811"), "IPX-811")
        self.assertEqual(app.normalize_code("SSIS–181"), "SSIS-181")
        self.assertEqual(app.normalize_code("SSIS.181"), "SSIS-181")
        self.assertEqual(app.normalize_code("FC2-PPV-1234567 1080p"), "FC2-PPV-1234567")
        self.assertEqual(app.normalize_code("1PONDO-010124"), "1PONDO-010124")
        self.assertEqual(app.normalize_code("White Cat Legend S03E11 1080p"), "")
        self.assertEqual(app.normalize_code("no release number"), "")

    def test_release_rank_is_lexicographic(self):
        self.assertGreater(app.release_rank("Title 4K x264"), app.release_rank("Title 1080p 中文 x265"))
        self.assertGreater(app.release_rank("Title 1080p 中文字幕 x264"), app.release_rank("Title 1080p x265"))
        self.assertGreater(app.release_rank("Title 1080p x265"), app.release_rank("Title 1080p x264"))

    def test_release_rank_recognizes_aliases_and_unmarked_tags_rank_lowest(self):
        self.assertEqual(app.release_rank("UHD H.265 中文字幕"), (2, 1, 2))
        self.assertEqual(app.release_rank("FHD H264"), (1, 0, 1))
        self.assertEqual(app.release_rank("release"), (0, 0, 0))

    def test_release_rank_reads_mteam_detail_resolution_and_video_codec_fields(self):
        self.assertEqual(app.release_rank("SNOS-047", {"resolution": "1080p", "videoCodec": "H.264(x264/AVC)"}), (1, 0, 1))
        self.assertEqual(app.release_rank("SNOS-047", {"standardTag": [{"name": "2160p"}], "video_codec": "H.265(x265/HEVC)"}), (2, 0, 2))

    def test_chinese_release_rank_prefers_embedded_over_subtitles_over_non_chinese(self):
        embedded = app.release_rank("SSNI-939", {"labelsNew": ["中字"], "hasChineseSubtitle": False})
        subtitles = app.release_rank("SSNI-618", {"labelsNew": [], "hasChineseSubtitle": True})
        non_chinese = app.release_rank("IPX-811", {"labelsNew": [], "hasChineseSubtitle": False})
        self.assertEqual((embedded[1], subtitles[1], non_chinese[1]), (2, 1, 0))
        self.assertGreater(embedded, subtitles)
        self.assertGreater(subtitles, non_chinese)

    def test_embedded_chinese_recognizes_traditional_mteam_metadata(self):
        embedded = app.release_rank("SSIS-181", {"subtitleType": "內嵌中字"})
        subtitles = app.release_rank("SSNI-618", {"subtitleType": "中文字幕"})
        self.assertEqual((embedded[1], subtitles[1]), (2, 1))
        self.assertGreater(embedded, subtitles)

    def test_mteam_chinese_rank_uses_labels_new_and_has_chinese_subtitle_fields(self):
        embedded = app.release_rank("SSIS-181", {"labelsNew": [{"name": "中字", "color": "green"}], "hasChineseSubtitle": True})
        subtitles = app.release_rank("SSNI-674", {"labelsNew": [], "hasChineseSubtitle": True})
        non_chinese = app.release_rank("IPX-811", {"labelsNew": [], "hasChineseSubtitle": False})
        self.assertEqual((embedded[1], subtitles[1], non_chinese[1]), (2, 1, 0))

    def test_embedded_zhongzi_recognizes_nested_mteam_color_fields(self):
        red_hex = app.release_rank("SSIS-181", {"labelsNew": {"data": [{"labelName": "中字", "labelColor": "#f44336"}], "hasChineseSubtitle": False}})
        plain_label = app.release_rank("SSIS-181", {"labelsNew": ["中字"], "hasChineseSubtitle": False})
        with_subtitles = app.release_rank("SSIS-181", {"labelsNew": [], "hasChineseSubtitle": True})
        self.assertEqual((red_hex[1], plain_label[1], with_subtitles[1]), (2, 2, 1))

    def test_actual_mteam_ids_follow_confirmed_chinese_metadata_rule(self):
        embedded_1287538 = app.release_rank("SSIS-241 4K x265", {
            "labelsNew": ["中字", "4k", "AI破解"], "hasChineseSubtitle": False,
        })
        subtitle_1294085 = app.release_rank("TOTTE-290 1080p H.264", {
            "labelsNew": [], "hasChineseSubtitle": True,
        })
        non_chinese = app.release_rank("IPX-811", {"labelsNew": [], "hasChineseSubtitle": False})
        self.assertEqual((embedded_1287538, subtitle_1294085, non_chinese), ((2, 2, 2), (1, 1, 1), (0, 0, 0)))

    def test_mteam_search_preserves_label_color_when_only_legacy_labels_field_exists(self):
        search = {"code": 0, "data": {"data": [
            {"id": 1281991, "name": "SSIS-181", "labels": [{"name": "中字", "color": "#f44336", "title": "內嵌中文"}]},
            {"id": 1287499, "name": "SSIS-419", "labelsNew": [], "hasChineseSubtitle": True},
        ]}}
        with patch.object(app, "mteam_json", return_value=search):
            rows = app.mteam_search("女优", "token")
        self.assertEqual({row["code"]: row["rank"][1] for row in rows}, {"SSIS-181": 2, "SSIS-419": 1})

    def test_nfo_resolution_and_codec_override_missing_or_wrong_title_tags(self):
        metadata = {"width": 3840, "height": 2160, "codec": "HEVC", "language": "chi"}
        self.assertEqual(app.release_rank("SSNI-618 1080p x264", metadata), (2, 1, 2))

    def test_actual_nfo_resolution_and_codec_override_wrong_higher_filename_tags(self):
        metadata = {"width": 1920, "height": 1080, "codec": "AVC"}
        self.assertEqual(app.release_rank("ABF-017 4K x265", metadata), (1, 0, 1))

    def test_local_scan_does_not_infer_rank_from_filename_without_media_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "ABF-017 4K 内嵌中文 x265.mp4"
            video.touch()
            scanned = app.scan_local_releases(str(root))
        self.assertEqual(scanned["ABF-017"][0]["rank"], [0, 0, 0])

    def test_mteam_detail_mediainfo_stream_overrides_release_title_and_summary(self):
        detail = {
            "performer": "Actress",
            "resolution": "2160p",
            "videoCodec": "H.265",
            "labelsNew": ["中字"],
            "hasChineseSubtitle": False,
            "mediainfo": """General
Complete name : ABF-017 4K x265.mkv
Video
Format : AVC
Width : 1 920 pixels
Height : 1 080 pixels
Audio
Format : AAC""",
        }
        with patch.object(app, "mteam_detail", return_value=detail):
            enriched = app.enrich_candidate_from_detail({
                "id": "1292971", "code": "ABF-017", "title": "ABF-017 4K x265",
                "rank": [2, 2, 2],
            }, "token")
        self.assertEqual(enriched["rank"], [1, 2, 1])
        self.assertEqual(enriched["resolution"], "1080p")
        self.assertEqual(enriched["video_codec"], "AVC")

    def test_cached_mediainfo_stream_overrides_stale_rank_fields(self):
        mediainfo = """Video
Format : HEVC
Width : 3 840 pixels
Height : 2 160 pixels"""
        self.assertEqual(app.apply_mediainfo_rank([1, 2, 1], mediainfo), [2, 2, 2])

    def test_reads_resolution_and_codec_from_xml_nfo(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SSNI-618.mkv"
            video.touch()
            video.with_suffix(".nfo").write_text("<movie><title>SSNI-618 示例标题</title><originaltitle>SSNI-618 Original</originaltitle><fileinfo><streamdetails><video><width>3840</width><height>2160</height><codec>hevc</codec></video></streamdetails></fileinfo></movie>", encoding="utf-8")
            metadata = app.read_video_metadata(video)
        self.assertEqual((metadata["width"], metadata["height"]), (3840, 2160))
        self.assertEqual(metadata["title"], "SSNI-618 示例标题")
        self.assertEqual(metadata["original_title"], "SSNI-618 Original")
        self.assertEqual(app.release_rank("SSNI-618", metadata), (2, 0, 2))

    def test_best_candidate_uses_rank_then_seeders_then_date(self):
        items = [
            {"code": "SSNI-618", "rank": [2, 0, 1], "seeders": 100, "created": "2025"},
            {"code": "SSNI-618", "rank": [2, 0, 1], "seeders": 110, "created": "2024"},
            {"code": "SSNI-618", "rank": [2, 0, 1], "seeders": 110, "created": "2026"},
        ]
        self.assertEqual(app.best_candidates(items)["SSNI-618"]["created"], "2026")

    def test_mteam_search_combines_query_and_parses_result(self):
        response = {"code": 0, "data": {"data": [{"id": 42, "name": "SSNI-618", "smallDescr": "LTX模型无码破解 三上悠亚", "labelsNew": [{"name": "中字", "color": "red"}], "hasChineseSubtitle": False, "resolution": "1080p", "videoCodec": "H.264(x264/AVC)", "seeders": "1,234", "createdDate": "2026-01-01"}]}}
        with patch.object(app, "mteam_json", return_value=response) as request:
            rows = app.mteam_search("三上悠亚 ltx", "token")
        self.assertEqual(request.call_args.args[:2], ("/torrent/search", "token"))
        self.assertEqual(request.call_args.args[2]["keyword"], "三上悠亚 ltx")
        self.assertEqual(request.call_args.args[2]["mode"], "adult")
        self.assertEqual(rows[0]["id"], "42")
        self.assertEqual(rows[0]["code"], "SSNI-618")
        self.assertEqual(rows[0]["rank"], [1, 2, 1])
        self.assertEqual((rows[0]["resolution"], rows[0]["video_codec"]), ("1080p", "H.264(x264/AVC)"))
        self.assertEqual(rows[0]["subtitle"], "LTX模型无码破解 三上悠亚")
        self.assertEqual(rows[0]["seeders"], 1234)
        request.assert_called_once()

    def test_mteam_search_marks_resolution_tag_conflict_for_detail_refresh(self):
        response = {"code": 0, "data": {"data": [{
            "id": 1292971, "name": "ABF-017 新人OL 涼森れむ",
            "labelsNew": ["中字", "4k", "AI破解"], "hasChineseSubtitle": False,
            "smallDescr": "LTX模型 4K高清画质破解 4k x264", "standard": "6", "videoCodec": "1",
        }]}}
        with patch.object(app, "mteam_json", return_value=response), patch.object(
            app, "mteam_option_map", side_effect=lambda endpoint, token, ids: {"6": "1080p"} if "standardList" in endpoint else {"1": "H.264"}
        ):
            rows = app.mteam_search("凉森玲梦", "token")
        self.assertEqual(rows[0]["rank"][0], 2)
        self.assertFalse(rows[0]["metadata_complete"])

    def test_mteam_subtitle_download_uses_most_downloaded_chinese_item_and_video_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SNOS-047-破解.mp4"
            video.touch()
            subtitle_list = {"code": 0, "data": {"data": [
                {"id": 11, "torrentId": 1289514, "name": "SNOS-047 zh-HK", "lang": "繁體中文", "hits": "1,200"},
                {"id": 12, "torrentId": 1289514, "name": "SNOS-047 zh-CN", "lang": "简体中文", "hits": 300},
                {"id": 13, "torrentId": 1289514, "name": "SNOS-047 Japanese", "lang": "Japanese", "hits": 9000},
                {"id": 14, "torrentId": 999, "name": "other release", "lang": "繁體中文", "hits": 9999},
            ]}}
            link = {"code": 0, "data": {"credential": "subtitle-token"}}
            metadata = {"content_type": "application/x-subrip", "content_disposition": 'attachment; filename="subtitle.srt"'}
            with patch.object(app, "mteam_json", side_effect=[subtitle_list, link]) as api, patch.object(
                app, "mteam_request", return_value=(b"1\\n00:00:01,000 --> 00:00:02,000\\nhello\\n", metadata),
            ) as download:
                result = app.mteam_subtitle_download("SNOS-047", "1289514", [video], "token")
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(result["id"], "11")
            self.assertEqual(result["language"], "zh-HK")
            self.assertEqual(Path(result["files"][0]).name, "SNOS-047-破解.MT.zh-HK.srt")
            self.assertEqual(Path(result["files"][0]).read_bytes(), b"1\\n00:00:01,000 --> 00:00:02,000\\nhello\\n")
            self.assertEqual(api.call_args_list[0].args, ("/subtitle/list?id=1289514", "token"))
            self.assertEqual(api.call_args_list[0].kwargs["method"], "POST")
            self.assertEqual(api.call_args_list[1].args[0], "/subtitle/genlink?id=11")
            self.assertEqual(api.call_args_list[1].kwargs["method"], "POST")
            self.assertIn("subtitle-token", download.call_args.args[0])

    def test_mteam_subtitle_download_reuses_persisted_language_dictionary_across_rounds(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SONE-948-破解-C.mp4"
            video.touch()
            subtitle_list = {"code": 0, "data": {"data": [{"id": 21, "langId": 3, "downloads": 8}]}}
            languages = {"code": 0, "data": [{"id": 3, "langName": "Chinese"}]}
            link = {"code": 0, "data": {"credential": "credential"}}
            metadata = {"content_type": "application/x-subrip", "content_disposition": 'attachment; filename="subtitle.srt"'}
            with patch.object(app.MTEAM_POLL_CACHE, "active", None, create=True), \
                 patch.object(app, "mteam_json", side_effect=[subtitle_list, languages, link, subtitle_list, link]) as api, patch.object(
                app, "mteam_request", return_value=(b"subtitle", metadata),
            ):
                result = app.mteam_subtitle_download("SONE-948", "123456", [video], "token")
                again = app.mteam_subtitle_download("SONE-948", "123456", [video], "token")
            self.assertEqual(Path(result["files"][0]).name, "SONE-948-破解-C.MT.zh-HK.srt")
            self.assertEqual(again["files"], result["files"])
            self.assertEqual([call.args[0] for call in api.call_args_list], [
                "/subtitle/list?id=123456", "/subtitle/langs", "/subtitle/genlink?id=21",
                "/subtitle/list?id=123456", "/subtitle/genlink?id=21",
            ])

    def test_mteam_subtitle_download_searches_by_video_id_without_requiring_response_link_field(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SSNI-802.mp4"
            video.touch()
            subtitle_list = {"code": 0, "data": {"data": [{"id": 91, "lang": "zh-HK", "hits": 7}]}}
            link = {"code": 0, "data": {"credential": "credential"}}
            metadata = {"content_type": "application/x-subrip", "content_disposition": 'attachment; filename="subtitle.srt"'}
            with patch.object(app, "mteam_json", side_effect=[subtitle_list, link]) as api, patch.object(
                app, "mteam_request", return_value=(b"subtitle", metadata),
            ):
                result = app.mteam_subtitle_download("SSNI-802", "1283063", [video], "token")
            self.assertEqual(result["id"], "91")
            self.assertEqual(Path(result["files"][0]).name, "SSNI-802.MT.zh-HK.srt")
            self.assertEqual(api.call_args_list[0].args, ("/subtitle/list?id=1283063", "token"))

    def test_mteam_subtitle_download_uses_bound_list_without_keyword_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SSNI-802.mp4"
            video.touch()
            empty_list = {"code": 0, "data": {"data": []}}
            with patch.object(app, "mteam_json", return_value=empty_list) as api:
                result = app.mteam_subtitle_download("SSNI-802", "1283063", [video], "token")
            self.assertEqual(result["status"], "not_found")
            api.assert_called_once_with("/subtitle/list?id=1283063", "token", method="POST")

    def test_completed_download_gets_subtitle_once_using_local_video_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "SNOS-047-破解.mp4"
            video.touch()
            records = {"SNOS-047": {"code": "SNOS-047", "current": {
                "id": "1289514", "rank": [1, 1, 1], "hash": "newhash", "state": "downloading", "owns_task": True,
                "download_dir": str(root), "title": "SNOS-047",
            }}}
            downloader = FakeDownloader(complete=True)

            def save_subtitle(code, torrent_id, videos, token,):
                target = videos[0].with_name(f"{videos[0].stem}.MT.zh-HK.srt")
                target.write_text("subtitle", encoding="utf-8")
                return {"status": "downloaded", "id": "22", "downloads": 42, "language": "zh-HK", "files": [str(target)]}

            with patch.object(app, "mteam_subtitle_download", side_effect=save_subtitle) as download:
                app.poll_downloader_records(downloader, records, [], performer="Actress", token="token")
                app.poll_downloader_records(downloader, records, [], performer="Actress", token="token")
            download.assert_called_once_with("SNOS-047", "1289514", [video], "token")
            self.assertTrue((root / "SNOS-047-破解.MT.zh-HK.srt").is_file())
            self.assertEqual(records["SNOS-047"]["current"]["subtitle_check"]["state"], "downloaded")

    def test_subtitle_checker_retries_not_found_results_from_old_matching_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "SSNI-802.mp4"
            video.touch()
            active = {
                "id": "1283063", "rank": [1, 1, 1], "state": "completed", "download_dir": directory,
                "subtitle_check": {"state": "not_found", "version": 1, "checked_epoch": time.time(), "video_paths": [str(video)]},
            }
            with patch.object(app, "find_local_releases", return_value=[{"path": str(video)}]), patch.object(
                app, "mteam_subtitle_download", return_value={"status": "not_found", "files": []},
            ) as download:
                app._download_release_subtitles(active, "SSNI-802", "token", "Actress")
            download.assert_called_once_with("SSNI-802", "1283063", [video], "token")
            self.assertEqual(active["subtitle_check"]["version"], app.SUBTITLE_CHECK_VERSION)

    def test_embedded_chinese_cached_mteam_rank_skips_subtitle_lookup(self):
        active = {"id": "1283063", "rank": [1, 1, 1], "state": "completed"}
        metadata = {"id": "1283063", "rank": [1, 2, 1]}
        with patch.object(app, "mteam_subtitle_download") as download:
            app._download_release_subtitles(active, "SSIS-181", "token", "Actress", metadata)
        download.assert_not_called()

    def test_embedded_chinese_active_rank_skips_subtitle_lookup(self):
        active = {"id": "1283063", "rank": [1, 2, 1], "state": "completed"}
        with patch.object(app, "mteam_subtitle_download") as download:
            app._download_release_subtitles(active, "SSIS-181", "token", "Actress")
        download.assert_not_called()

    def test_existing_external_chinese_local_video_gets_missing_subtitle(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SSNI-802.mp4"
            video.touch()
            record = {"local_files": {str(video): {"id": "1283063", "rank": [1, 1, 1]}}}
            result = {"status": "downloaded", "id": "91", "downloads": 4, "language": "zh-HK", "files": [str(video.with_suffix(".MT.zh-HK.srt"))]}
            with patch.object(app, "mteam_subtitle_download", return_value=result) as download:
                app._download_existing_local_subtitles("SSNI-802", [{"path": str(video), "rank": [1, 1, 1]}], record, "token", "Actress")
            download.assert_called_once_with("SSNI-802", "1283063", [video], "token")
            self.assertEqual(record["local_files"][str(video)]["subtitle_check"]["state"], "downloaded")

    def test_existing_embedded_chinese_local_video_does_not_search_subtitle(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "SSIS-181.mp4"
            video.touch()
            record = {"local_files": {str(video): {"id": "1283063", "rank": [1, 2, 1]}}}
            with patch.object(app, "mteam_subtitle_download") as download:
                app._download_existing_local_subtitles("SSIS-181", [{"path": str(video), "rank": [1, 2, 1]}], record, "token", "Actress")
            download.assert_not_called()

    def test_non_chinese_video_checks_subtitles_every_round_and_updates_after_download(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "IPX-536.mp4"
            video.touch()
            record = {"local_files": {str(video): {"id": "1278591", "rank": [2, 0, 2]}}}
            files = [{"path": str(video), "title": video.name, "rank": [2, 0, 2]}]
            subtitle = video.with_name("IPX-536.MT.zh-HK.srt")

            def download_subtitle(*args):
                subtitle.write_text("Chinese subtitle", encoding="utf-8")
                return {"status": "downloaded", "downloads": 10, "files": [str(subtitle)]}

            with patch.object(app, "mteam_subtitle_download", return_value={"status": "not_found", "files": []}) as download:
                app._download_existing_local_subtitles("IPX-536", files, record, "token", "Actress")
                app._download_existing_local_subtitles("IPX-536", files, record, "token", "Actress")
                self.assertEqual(download.call_count, 2)
            with patch.object(app, "mteam_subtitle_download", side_effect=download_subtitle) as download, patch.object(
                app, "mteam_detail", return_value={"resolution": "4K", "videoCodec": "x265", "labelsNew": [], "hasChineseSubtitle": True},
            ) as detail:
                app._download_existing_local_subtitles("IPX-536", files, record, "token", "Actress")
                app._download_existing_local_subtitles("IPX-536", files, record, "token", "Actress")
                download.assert_called_once()
                detail.assert_called_once_with("1278591", "token")
            self.assertEqual(record["local_files"][str(video)]["rank"], [2, 1, 2])
            self.assertTrue(subtitle.is_file())

    def test_mteam_search_stops_after_latest_page_when_it_is_full(self):
        items = [{"id": index, "name": f"SSNI-{index:03d} 1080p"} for index in range(100)]
        with patch.object(app, "mteam_json", return_value={"code": 0, "data": {"data": items}}) as request:
            rows = app.mteam_search("Actress", "token")
        self.assertEqual(len(rows), 100)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[2]["pageNumber"], 1)
        self.assertEqual(request.call_args.args[2]["pageSize"], 100)
        self.assertEqual(request.call_args.args[2]["sortDirection"], "DESC")

    def test_mteam_search_resolves_numeric_standard_and_codec_ids(self):
        search = {"code": 0, "data": {"data": [{"id": 42, "name": "SSIS-181", "standard": 5, "videoCodec": 3}]}}
        standards = {"code": 0, "data": [{"id": 5, "name": "2160p"}]}
        codecs = {"code": 0, "data": [{"id": 3, "name": "H.265(x265/HEVC)"}]}
        with patch.object(app, "mteam_json", side_effect=[search, standards, codecs]) as request:
            rows = app.mteam_search("三上悠亚", "token")
        self.assertEqual(rows[0]["rank"], [2, 0, 2])
        self.assertEqual((rows[0]["resolution"], rows[0]["video_codec"]), ("2160p", "H.265(x265/HEVC)"))
        self.assertEqual([call.args[0] for call in request.call_args_list], ["/torrent/search", "/torrent/standardList", "/torrent/videoCodecList"])

    def test_refresh_search_fills_missing_existing_metadata_from_detail(self):
        search = {"code": 0, "data": {"data": [{"id": 1289514, "name": "SSIS-181", "standard": 5, "videoCodec": 3}]}}
        standards = {"code": 0, "data": [{"id": 5, "name": "2160p"}]}
        codecs = {"code": 0, "data": [{"id": 3, "name": "H.264(x264/AVC)"}]}
        detail = {"code": 0, "data": {"labelsNew": [{"name": "中字", "color": "red"}], "hasChineseSubtitle": False, "standard": 5, "videoCodec": 3}}
        with patch.object(app, "mteam_json", side_effect=[search, standards, codecs, detail]) as request:
            rows = app.mteam_search("三上悠亚", "token", True, {"SSIS-181"})
        self.assertEqual(rows[0]["rank"], [2, 2, 1])
        self.assertEqual([call.args[0] for call in request.call_args_list], ["/torrent/search", "/torrent/standardList", "/torrent/videoCodecList", "/torrent/detail"])
        self.assertTrue(request.call_args.kwargs["multipart"])

    def test_incomplete_selected_candidate_is_enriched_from_detail_before_submission(self):
        subscription = {"id": "sub", "performer": "三上悠亚", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        candidate = {"id": "1289514", "code": "SSIS-181", "title": "SSIS-181", "rank": [0, 0, 0], "seeders": 10, "created": "2026", "metadata_complete": False}
        downloader = FakeDownloader()
        records = {}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "三上悠亚", "labelsNew": [{"name": "中字", "color": "red"}], "resolution": "2160p", "videoCodec": "H.265(x265/HEVC)"}) as detail, patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        detail.assert_called_once_with("1289514", "token")
        saved = records["sub"]["SSIS-181"]["mteam_metadata"]
        self.assertEqual(saved["rank"], [2, 2, 2])
        self.assertEqual(saved["resolution"], "2160p")
        self.assertEqual(saved["video_codec"], "H.265(x265/HEVC)")

    def test_explicit_mteam_detail_resolution_overrides_conflicting_title_resolution(self):
        candidate = {"id": "1283711", "code": "SSNI-618", "title": "SSNI-618 4K 中文字幕 x265", "rank": [2, 1, 2], "resolution": "4K", "video_codec": "x265"}
        detail = {"resolution": "1080p", "videoCodec": "x265", "labelsNew": [], "hasChineseSubtitle": True}
        with patch.object(app, "mteam_detail", return_value=detail):
            enriched = app.enrich_candidate_from_detail(candidate, "token")
        self.assertEqual(enriched["rank"], [1, 1, 2])
        self.assertEqual(enriched["resolution"], "1080p")

    def test_detail_lookup_failure_prevents_download(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True, "exclude_non_chinese": False}
        candidate = {"id": "1", "code": "SSNI-618", "title": "SSNI-618 1080p x265", "rank": [1, 0, 2], "seeders": 10, "created": "2026", "metadata_complete": False}
        downloader = FakeDownloader()
        records = {}
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", side_effect=app.AppError("detail unavailable")), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        self.assertEqual(downloader.added, [])
        self.assertEqual(results[0]["state"], "failed")

    def test_mteam_detail_uses_multipart_form_data(self):
        response = FakeResponse(b'{"code":0,"data":{}}')
        with patch.object(app.MTEAM_OPENER, "open", return_value=response) as opener:
            app.mteam_detail(1289514, "token")
        request = opener.call_args.args[0]
        content_type = request.get_header("Content-type")
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        boundary = content_type.split("boundary=", 1)[1]
        self.assertIn(f'--{boundary}\r\nContent-Disposition: form-data; name="id"\r\n\r\n1289514\r\n'.encode(), request.data)

    def test_mteam_poll_cache_reuses_detail_and_option_list_responses(self):
        app.MTEAM_POLL_CACHE.active = {"details": {}, "options": {}}
        detail = {"code": 0, "data": {"id": 1281991, "labelsNew": [{"name": "中字", "color": "#f44336"}]}}
        options = {"code": 0, "data": [{"id": 5, "name": "2160p"}]}
        try:
            with patch.object(app, "mteam_json", side_effect=[detail, options]) as request:
                first = app.mteam_detail("1281991", "token")
                second = app.mteam_detail("1281991", "token")
                first_options = app.mteam_option_map("/torrent/standardList", "token")
                second_options = app.mteam_option_map("/torrent/standardList", "token")
            self.assertEqual(first, second)
            self.assertEqual(first_options, second_options)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(app.release_rank("SSIS-181", first)[1], 2)
        finally:
            app.MTEAM_POLL_CACHE.active = None

    def test_mteam_detail_force_refresh_bypasses_poll_detail_cache(self):
        cached = {"mediainfo": "cached"}
        app.MTEAM_POLL_CACHE.active = {"details": {"1278591": (cached, {"data": cached})}, "options": {}}
        self.addCleanup(setattr, app.MTEAM_POLL_CACHE, "active", None)
        with patch.object(app, "mteam_json", return_value={"code": 0, "data": {"mediainfo": "fresh"}}) as request:
            self.assertEqual(app.mteam_detail("1278591", "token", force_refresh=True), {"mediainfo": "fresh"})
        request.assert_called_once()
        self.assertEqual(app.MTEAM_POLL_CACHE.active["details"]["1278591"], (
            {"mediainfo": "fresh"}, {"code": 0, "data": {"mediainfo": "fresh"}},
        ))

    def test_mteam_detail_persists_full_json_for_seven_days_and_force_refresh_replaces_it(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.enterContext(patch.object(app, "DATA_ROOT", root))
        self.enterContext(patch.object(app, "LOCAL_VIDEO_DATABASE", root / "local-videos.sqlite3"))
        app.MTEAM_POLL_CACHE.active = None
        self.addCleanup(setattr, app.MTEAM_POLL_CACHE, "active", None)
        original = {"id": "1278591", "name": "影片", "extraField": {"value": 1}}
        refreshed = {"id": "1278591", "name": "影片新资料", "extraField": {"value": 2}}
        expired = {"id": "1278591", "name": "影片过期更新", "extraField": {"value": 3}}
        with patch.object(app, "mteam_json", side_effect=[{"data": original}, {"data": refreshed}, {"data": expired}]) as request:
            self.assertEqual(app.mteam_detail("1278591", "token"), original)
            app.MTEAM_POLL_CACHE.active = None
            self.assertEqual(app.mteam_detail("1278591", "token"), original)
            self.assertEqual(request.call_count, 1)
            connection = app.connect_video_database()
            try:
                cached_response = connection.execute(
                    "SELECT response_json FROM mteam_detail_cache WHERE mteam_id=?", ("1278591",),
                ).fetchone()[0]
                self.assertEqual(json.loads(cached_response), {"data": original})
            finally:
                connection.close()
            self.assertEqual(app.mteam_detail("1278591", "token", force_refresh=True), refreshed)
            app.MTEAM_POLL_CACHE.active = None
            self.assertEqual(app.mteam_detail("1278591", "token"), refreshed)
            self.assertEqual(request.call_count, 2)
            connection = app.connect_video_database()
            try:
                checked_at = connection.execute(
                    "SELECT checked_at FROM mteam_detail_cache WHERE mteam_id=?", ("1278591",),
                ).fetchone()[0]
            finally:
                connection.close()
            with patch.object(app.time, "time", return_value=checked_at + app.MTEAM_DETAIL_CACHE_TTL_SECONDS + 1):
                app.MTEAM_POLL_CACHE.active = None
                self.assertEqual(app.mteam_detail("1278591", "token"), expired)
            self.assertEqual(request.call_count, 3)

    def test_mteam_form_request_urlencodes_payload(self):
        response = FakeResponse(b'{"code":0,"data":"token"}')
        with patch.object(app.MTEAM_OPENER, "open", return_value=response) as opener:
            app.mteam_json("/torrent/genDlToken", "private", {"id": "42"}, form=True)
        request = opener.call_args.args[0]
        self.assertEqual(request.get_header("Content-type"), "application/x-www-form-urlencoded")
        self.assertEqual(request.data, b"id=42")

    def test_mteam_request_sends_api_key_and_validates_host(self):
        response = FakeResponse(b'{"code":0,"data":[]}')
        with patch.object(app.MTEAM_OPENER, "open", return_value=response) as opener:
            app.mteam_json("/torrent/search", "private", {"searchText": "keyword"})
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.m-team.cc/api/torrent/search")
        self.assertEqual(request.get_header("X-api-key"), "private")
        self.assertEqual(json.loads(request.data), {"searchText": "keyword"})
        with self.assertRaises(app.AppError):
            app.mteam_request("https://attacker.example/collect", "private")

    def test_mteam_business_rate_limit_message_is_recognized(self):
        response = json.dumps({"code": 500, "message": "請求過於頻繁"}).encode()
        with patch.object(app, "mteam_request", return_value=(response, {})):
            with self.assertRaisesRegex(app.MTeamRateLimitError, "请求过于频繁") as error:
                app.mteam_json("/torrent/search", "token", {"keyword": "test"})
        self.assertGreaterEqual(error.exception.retry_after, 60)

    def test_mteam_business_rate_limit_reads_server_retry_after(self):
        response = json.dumps({"code": 429, "message": "請求過於頻繁", "data": {"retryAfter": 1200}}).encode()
        with patch.object(app, "mteam_request", return_value=(response, {})):
            with self.assertRaises(app.MTeamRateLimitError) as error:
                app.mteam_json("/torrent/search", "token", {"keyword": "test"})
        self.assertEqual(error.exception.retry_after, 1200)
        self.assertTrue(error.exception.retry_after_provided)

    def test_repeated_rate_limits_increase_cooldown_with_a_cap(self):
        error = app.MTeamRateLimitError("limited", 900)
        delays = [app.rate_limit_retry_delay(error, {"consecutive_rate_limits": count}) for count in range(7)]
        self.assertEqual([delay for _, delay in delays[:4]], [900, 1800, 3600, 7200])
        self.assertEqual(delays[-1][1], 21600)

    def test_mteam_rejects_untrusted_redirect_targets(self):
        handler = app.MTeamRedirectHandler()
        with self.assertRaises(app.AppError):
            handler.redirect_request(urllib.request.Request("https://api.m-team.cc/start"), None, 302, "Found", {}, "https://attacker.example/file")
        self.assertIsNotNone(handler.redirect_request(urllib.request.Request("https://api.m-team.cc/start"), None, 302, "Found", {}, "https://api.m-team.cc/api/file"))

    def test_fetch_torrent_generates_link_and_rejects_non_bencode_body(self):
        metadata = {"status": 200, "content_type": "application/x-bittorrent", "content_disposition": "", "url": "https://api.m-team.cc/api/torrent/download"}
        with patch.object(app, "mteam_json", return_value={"code": 0, "data": {"token": "abc%2Fdef"}}) as api_call, patch.object(app, "mteam_download_request", return_value=(torrent_bytes(), metadata)) as download:
            self.assertEqual(app.fetch_torrent(17, "token"), torrent_bytes())
        self.assertEqual(api_call.call_args.args[0], "/torrent/genDlToken")
        self.assertTrue(api_call.call_args.kwargs["form"])
        self.assertEqual(download.call_args.args[0], "https://api.m-team.cc/api/torrent/download?token=abc%2Fdef")
        with patch.object(app, "mteam_json", return_value={"code": 0, "data": {"url": "https://api.m-team.cc/api/torrent/download"}}), patch.object(app, "mteam_download_request", return_value=(b"<html>", {**metadata, "content_type": "text/html"})):
            with self.assertRaises(app.AppError):
                app.fetch_torrent(17, "token")

    def test_mteam_download_redirect_allows_official_cdn_without_forwarding_api_key(self):
        handler = app.MTeamDownloadRedirectHandler()
        request = urllib.request.Request("https://api.m-team.cc/api/rss/dlv2?token=private", headers={"x-api-key": "private-key", "Accept": "application/x-bittorrent"})
        redirected = handler.redirect_request(request, None, 302, "Found", {}, "https://fr1.halomt.com/file.torrent")
        self.assertEqual(redirected.full_url, "https://fr1.halomt.com/file.torrent")
        self.assertIsNone(redirected.get_header("X-api-key"))
        self.assertEqual(redirected.get_header("Accept"), "application/x-bittorrent")
        manfuz_redirect = handler.redirect_request(request, None, 302, "Found", {}, "https://bt1.manfuz.co/file.torrent")
        self.assertEqual(manfuz_redirect.full_url, "https://bt1.manfuz.co/file.torrent")
        nested_manfuz_redirect = handler.redirect_request(manfuz_redirect, None, 302, "Found", {}, "https://bt2.manfuz.co/file.torrent")
        self.assertEqual(nested_manfuz_redirect.full_url, "https://bt2.manfuz.co/file.torrent")
        kp_redirect = handler.redirect_request(request, None, 302, "Found", {}, "https://kp.m-team.cc/api/torrent/download")
        self.assertEqual(kp_redirect.full_url, "https://kp.m-team.cc/api/torrent/download")
        with self.assertRaises(app.AppError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://attacker.example/file.torrent")

    def test_mteam_download_url_accepts_official_site_hosts_and_rejects_lookalikes(self):
        self.assertEqual(app.mteam_download_url("https://kp.m-team.cc/api/rss/dlv2?token=abc"), "https://kp.m-team.cc/api/rss/dlv2?token=abc")
        self.assertEqual(app.mteam_download_url("https://api.m-team.io/api/rss/dlv2?token=abc"), "https://api.m-team.io/api/rss/dlv2?token=abc")
        self.assertEqual(app.mteam_download_url("https://bt1.manfuz.co/file.torrent"), "https://bt1.manfuz.co/file.torrent")
        with self.assertRaisesRegex(app.AppError, "attacker-m-team\\.cc"):
            app.mteam_download_url("https://attacker-m-team.cc/file.torrent")

    def test_bencode_info_hash_uses_exact_info_bytes(self):
        data = torrent_bytes("demo")
        self.assertEqual(app.torrent_info_hash(data), hashlib.sha1(b"d4:name4:demoe").hexdigest())
        with self.assertRaises(app.AppError):
            app.torrent_info_hash(b"invalid")


class SettingsAndSubscriptionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.test_root = root
        self.enterContext(patch.object(app, "DATA_ROOT", root))
        self.enterContext(patch.object(app, "LOCAL_VIDEO_DATABASE", root / "local-videos.sqlite3"))
        self.enterContext(patch.object(app, "LOG_DATABASE_FILE", root / "activity-log.sqlite3"))
        for name in ("SETTINGS_FILE", "SUBSCRIPTIONS_FILE", "RECORDS_FILE", "STATUS_FILE", "SCHEDULE_FILE", "BACKFILL_STATUS_FILE", "BACKFILL_STATUS_LOCK_FILE", "LOG_FILE", "LOG_LOCK_FILE", "REQUEST_FILE", "LOCK_FILE", "DISABLED_FILE", "MTEAM_LIMIT_FILE", "CHECK_STOP_FILE", "MTEAM_REQUEST_STATE_FILE", "MTEAM_REQUEST_LOCK_FILE"):
            self.enterContext(patch.object(app, name, root / (name.lower() + ".json")))
        self.enterContext(patch.object(app, "mteam_detail", return_value={"performer": "三上悠亚 Actress"}))
        self.ensure_subscription_dir_impl = app.ensure_subscription_download_dir
        self.ensure_subscription_dir = self.enterContext(patch.object(app, "ensure_subscription_download_dir"))

    def test_app_update_reuses_release_cache_and_keeps_known_version_offline(self):
        clock = 100
        latest_release = FakeResponse()
        latest_release.geturl = lambda: app.GITHUB_RELEASES_URL + "/tag/v1.3.100"
        rate_limited = urllib.error.HTTPError(app.GITHUB_RELEASE_API_URL, 403, "Forbidden", {}, io.BytesIO())
        with patch.object(app.time, "time", side_effect=lambda: clock), \
             patch.object(app.urllib.request, "urlopen", side_effect=[latest_release, TimeoutError(), rate_limited]) as request:
            self.assertEqual(app.get_app_update(), {"version": "1.3.100", "unavailable": False})
            self.assertEqual(app.get_app_update(), {"version": "1.3.100", "unavailable": False})
            request.assert_called_once()
            first_request = request.call_args.args[0]
            request_url = urllib.parse.urlsplit(first_request.full_url)
            self.assertEqual(request_url._replace(query="").geturl(), app.GITHUB_LATEST_RELEASE_URL)
            self.assertRegex(request_url.query, r"^check=\d+$")
            self.assertEqual(first_request.get_method(), "HEAD")
            self.assertEqual(first_request.get_header("Cache-control"), "no-cache")
            self.assertIsNone(first_request.get_header("Authorization"))
            clock += app.GITHUB_RELEASE_CACHE_SECONDS
            cached = {"version": "1.3.100", "unavailable": True,
                      "detail": "github.com 请求超时；api.github.com HTTP 403"}
            self.assertEqual(app.get_app_update(), cached)
            self.assertEqual(app.get_app_update(), cached)
            self.assertEqual(request.call_count, 3)
            self.assertNotEqual(request.call_args_list[1].args[0].full_url, first_request.full_url)

    def test_app_update_falls_back_to_github_api_when_head_fails(self):
        response = FakeResponse(b'{"tag_name":"v1.3.38","draft":false,"prerelease":false}')
        blocked = urllib.error.HTTPError(app.GITHUB_LATEST_RELEASE_URL, 405, "Method Not Allowed", {}, io.BytesIO())
        with patch.object(app.urllib.request, "urlopen", side_effect=[blocked, response]) as request:
            self.assertEqual(app.get_app_update(), {"version": "1.3.38", "unavailable": False})
            self.assertEqual([call.args[0].get_method() for call in request.call_args_list], ["HEAD", "GET"])
            self.assertTrue(request.call_args.args[0].full_url.startswith(app.GITHUB_RELEASE_API_URL + "?"))

    def test_app_update_replaces_legacy_cache_and_manual_check_bypasses_fresh_cache(self):
        cache_file = self.test_root / "app-update.json"
        app.write_json(cache_file, {"version": "1.3.30", "next_check": 100 + 6 * 60 * 60})
        current = FakeResponse()
        current.geturl = lambda: app.GITHUB_RELEASES_URL + "/tag/v1.3.36"
        newer = FakeResponse()
        newer.geturl = lambda: app.GITHUB_RELEASES_URL + "/tag/v1.3.37"
        with patch.object(app.time, "time", return_value=100), \
             patch.object(app.urllib.request, "urlopen", side_effect=[current, newer]) as request:
            self.assertEqual(app.get_app_update()["version"], "1.3.36")
            self.assertEqual(app.get_app_update()["version"], "1.3.36")
            with patch.dict(os.environ, {"PATH_INFO": "/api/app-update", "REQUEST_METHOD": "POST"}), \
                 patch.object(app, "emit_json") as emit:
                app.handle_request()
            emit.assert_called_once_with("200 OK", {"version": "1.3.37", "unavailable": False})
            self.assertEqual(request.call_count, 2)

    def test_app_update_ignores_invalid_and_prerelease_tags(self):
        for url in (app.GITHUB_RELEASES_URL + "/tag/v1.3.99-rc.1", app.GITHUB_RELEASES_URL):
            with self.subTest(url=url):
                (self.test_root / "app-update.json").unlink(missing_ok=True)
                reply = FakeResponse()
                reply.geturl = lambda: url
                api_reply = FakeResponse(b'{"tag_name":"v1.3.99","prerelease":true}')
                with patch.object(app.urllib.request, "urlopen", side_effect=[reply, api_reply]):
                    result = app.get_app_update()
                    self.assertEqual(result["version"], "")
                    self.assertTrue(result["unavailable"])

    def test_subscription_create_and_edit_ensure_download_directories_exist(self):
        actual_directory = self.test_root / "actual" / "subscription"
        self.ensure_subscription_dir_impl(str(actual_directory))
        self.assertTrue(actual_directory.is_dir())

        created_directory = self.test_root / "new" / "subscription"

        def create_directory(_configured_path):
            created_directory.mkdir(parents=True, exist_ok=True)
            return created_directory

        self.ensure_subscription_dir.side_effect = create_directory
        subscription = app.create_subscription({
            "performer": "演员甲", "download_dir": "/vol1/video/new",
        })
        self.assertTrue(created_directory.is_dir())
        self.ensure_subscription_dir.assert_called_once_with("/vol1/video/new")

        self.ensure_subscription_dir.reset_mock()
        edited_directory = self.test_root / "edited" / "subscription"

        def create_edited_directory(_configured_path):
            edited_directory.mkdir(parents=True, exist_ok=True)
            return edited_directory

        self.ensure_subscription_dir.side_effect = create_edited_directory
        app.update_subscription(subscription["id"], {"download_dir": "/vol1/video/edited"})
        self.assertTrue(edited_directory.is_dir())
        self.ensure_subscription_dir.assert_called_once_with("/vol1/video/edited")

    def test_subscription_is_not_saved_when_download_directory_cannot_be_created(self):
        self.ensure_subscription_dir.side_effect = app.AppError("无法创建订阅下载目录。")
        with self.assertRaisesRegex(app.AppError, "无法创建订阅下载目录"):
            app.create_subscription({"performer": "演员甲", "download_dir": "/vol1/video/fail"})
        self.assertEqual(app.list_subscriptions(), [])

    def test_uncensored_keyword_settings_default_validate_deduplicate_and_persist(self):
        self.assertEqual(app.get_settings()["uncensored_keywords"], ["LTX"])
        self.assertEqual(app.public_settings()["uncensored_keywords"], ["LTX"])
        saved = app.save_settings({"uncensored_keywords": [" Jasna   LTX ", "LTX", "jasna ltx"]})
        self.assertEqual(saved["uncensored_keywords"], ["Jasna LTX", "LTX"])
        self.assertEqual(app.get_settings()["uncensored_keywords"], ["Jasna LTX", "LTX"])
        for invalid in ([], ["", "  "], ["x" * 201], ["a"] * 31, "LTX"):
            with self.subTest(invalid=invalid), self.assertRaises(app.AppError):
                app.save_settings({"uncensored_keywords": invalid})

    def test_subscription_search_terms_remove_legacy_ltx_suffix_and_default_to_performer(self):
        created = app.validate_subscription({
            "performer": "演员甲", "search_keywords": ["演员甲 LTX", "艺名 ltx", "影视 4K"],
            "download_dir": "/vol1/video",
        })
        self.assertEqual(created["search_keywords"], ["演员甲", "艺名", "影视 4K"])
        self.assertTrue(created["uncensored_only"])
        defaulted = app.validate_subscription({"performer": "演员乙", "download_dir": "/vol1/video2"})
        self.assertEqual(defaulted["search_keywords"], ["演员乙"])
        self.assertTrue(defaulted["uncensored_only"])
        self.assertEqual(app.subscription_search_keywords({
            "performer": "演员丙", "search_keywords": ["演员丙 ltx", "艺名 LTX"],
        }), ["演员丙", "艺名"])
        disabled = app.validate_subscription({
            "performer": "演员丁", "download_dir": "/vol1/video3", "uncensored_only": False,
        })
        self.assertFalse(disabled["uncensored_only"])

    def test_settings_mask_token_and_preserve_secrets_when_saving_other_fields(self):
        app.save_settings({"mteam_token": "private", "downloader": {"type": "qbittorrent", "url": "http://nas:8080", "username": "admin", "password": "secret"}, "poll_interval_minutes": 60, "auto_scan": True})
        public = app.save_settings({"downloader": {"type": "qbittorrent", "url": "http://nas:8081", "username": "admin", "password": ""}, "poll_interval_minutes": 30, "auto_scan": False})
        self.assertTrue(public["mteam_token_configured"])
        self.assertTrue(public["downloader"]["password_configured"])
        self.assertEqual(app.get_settings()["mteam_token"], "private")
        self.assertEqual(app.get_settings()["downloader"]["password"], "secret")
        self.assertFalse(public["local_multi_disk_wash"])
        enabled = app.save_settings({"local_multi_disk_wash": True})
        self.assertTrue(enabled["local_multi_disk_wash"])
        self.assertTrue(app.get_settings()["local_multi_disk_wash"])

        self.assertFalse(public["cleanup_orphan_sidecars"])
        self.assertTrue(public["poster_language_watermark"])
        self.assertTrue(public["poster_resolution_watermark"])
        self.assertTrue(public["poster_year_watermark"])
        self.assertFalse(public["debug_mode"])
        self.assertEqual(public["log_retention_days"], 15)
        self.assertEqual(public["mteam_request_interval_seconds"], 5)
        enabled = app.save_settings({"cleanup_orphan_sidecars": True})
        self.assertTrue(enabled["cleanup_orphan_sidecars"])
        self.assertTrue(app.get_settings()["cleanup_orphan_sidecars"])
        enabled = app.save_settings({"debug_mode": True})
        self.assertTrue(enabled["debug_mode"])
        self.assertTrue(app.get_settings()["debug_mode"])
        app.save_settings({"clear_mteam_token": True})
        self.assertFalse(app.public_settings()["mteam_token_configured"])

    def test_actress_pages_find_unloaded_names_and_return_complete_alias_groups(self):
        with closing(app.connect_video_database()) as connection, connection:
            connection.executemany(
                "INSERT INTO actresses(source_name,chinese_name,canonical_name,first_seen,last_seen) VALUES (?,?,?,1,1)",
                [("梨花", "淡梨", ""), ("別名さくら", "旧译", "桜"), ("桜", "樱花", ""),
                 ("A_2", "", ""), ("Ａ_2", "", ""), ("北海道", "", "")],
            )
        with patch.dict(os.environ, {"PATH_INFO": "/api/actresses", "REQUEST_METHOD": "GET", "QUERY_STRING": "limit=2"}), \
             patch.object(app, "emit_json") as emit:
            app.handle_request()
        status, first = emit.call_args.args
        self.assertEqual(status, "200 OK")
        self.assertEqual(first["total"], 5)
        self.assertEqual(first["matched"], 5)
        self.assertEqual([group["name"] for group in first["items"]], ["A_2", "Ａ_2"])
        second = app.actress_page(limit=2, after=first["next_cursor"])
        self.assertEqual([group["name"] for group in second["items"]], ["北海道", "桜"])
        third = app.actress_page(limit=2, after=second["next_cursor"])
        self.assertEqual([group["name"] for group in third["items"]], ["梨花"])
        self.assertIsNone(third["next_cursor"])
        for keyword in ("さくら", "樱", "桜", "旧译 樱花"):
            with self.subTest(keyword=keyword):
                match = app.actress_page(keyword, limit=1)
                self.assertEqual(match["matched"], 1)
                self.assertEqual(match["total"], 5)
                self.assertIsNone(match["next_cursor"])
                self.assertEqual({row["source_name"] for row in match["items"][0]["members"]}, {"桜", "別名さくら"})
        self.assertEqual(app.actress_page("ａ_２")["matched"], 2)
        self.assertEqual(app.actress_page("%")["matched"], 0)
        self.assertEqual(len(app.actress_name_options()), 6)
        self.assertNotIn("profile", app.actress_name_options()[0])
        for params in ({"limit": "abc"}, {"limit": 101}, {"after": "[]"}):
            with self.subTest(params=params), self.assertRaisesRegex(app.AppError, "分页参数无效"):
                app.actress_page(**params)

    def test_poster_watermark_settings_default_on_and_can_be_toggled_independently(self):
        self.assertTrue(app.get_settings()["poster_language_watermark"])
        self.assertTrue(app.get_settings()["poster_resolution_watermark"])
        self.assertTrue(app.get_settings()["poster_year_watermark"])
        self.assertEqual(app.get_settings()["poster_watermark_position"], "top_left")
        self.assertEqual(app.get_settings()["poster_language_watermark_position"], "top_left")
        saved_positions = app.save_settings({
            "poster_language_watermark_position": "top_right",
            "poster_resolution_watermark_position": "bottom_left",
            "poster_year_watermark_position": "bottom_right",
        })
        self.assertEqual(saved_positions["poster_language_watermark_position"], "top_right")
        self.assertEqual(saved_positions["poster_resolution_watermark_position"], "bottom_left")
        self.assertEqual(saved_positions["poster_year_watermark_position"], "bottom_right")
        saved = app.save_settings({"poster_language_watermark": False})
        self.assertFalse(saved["poster_language_watermark"])
        self.assertTrue(saved["poster_resolution_watermark"])
        self.assertTrue(saved["poster_year_watermark"])
        self.assertFalse(app.get_settings()["poster_language_watermark"])
        saved = app.save_settings({"poster_resolution_watermark": False})
        self.assertFalse(saved["poster_resolution_watermark"])
        self.assertTrue(saved["poster_year_watermark"])
        saved = app.save_settings({"poster_year_watermark": False})
        self.assertFalse(saved["poster_year_watermark"])
        self.assertEqual(app.save_settings({"poster_watermark_position": "bottom_right"})["poster_watermark_position"], "bottom_right")
        with self.assertRaisesRegex(app.AppError, "水印位置无效"):
            app.save_settings({"poster_year_watermark_position": "center"})

    def test_legacy_watermark_position_migrates_to_all_categories(self):
        app.write_json(app.SETTINGS_FILE, {"poster_watermark_position": "bottom_right"})
        settings = app.get_settings()
        self.assertEqual(settings["poster_language_watermark_position"], "bottom_right")
        self.assertEqual(settings["poster_resolution_watermark_position"], "bottom_right")
        self.assertEqual(settings["poster_year_watermark_position"], "bottom_right")

    def test_changing_poster_watermark_settings_invalidates_cached_posters(self):
        app.save_settings({})
        with closing(app.connect_video_database()) as connection:
            with connection:
                connection.execute(
                    """INSERT INTO local_video_covers(
                           directory, code, source_id, source_url, filename, poster_filename, poster_crop_version
                       ) VALUES ('/media/ABC-123', 'ABC-123', '1', 'https://example.com/cover',
                                 'fanart.jpg', 'poster.jpg', 12)"""
                )
        app.save_settings({"poster_year_watermark": False})
        with closing(app.connect_video_database()) as connection:
            version = connection.execute(
                "SELECT poster_crop_version FROM local_video_covers WHERE code='ABC-123'"
            ).fetchone()[0]
        self.assertEqual(version, 0)

    def test_freeleech_setting_is_optional_and_survives_other_settings_updates(self):
        self.assertFalse(app.public_settings()["freeleech_only"])
        self.assertTrue(app.save_settings({"freeleech_only": True})["freeleech_only"])
        self.assertTrue(app.save_settings({"debug_mode": True})["freeleech_only"])
        self.assertFalse(app.save_settings({"freeleech_only": False})["freeleech_only"])

    def test_block_vr_videos_setting_defaults_off_and_persists(self):
        self.assertFalse(app.public_settings()["block_vr_videos"])
        self.assertTrue(app.save_settings({"block_vr_videos": True})["block_vr_videos"])
        self.assertTrue(app.get_settings()["block_vr_videos"])
        self.assertTrue(app.save_settings({"debug_mode": True})["block_vr_videos"])
        self.assertFalse(app.save_settings({"block_vr_videos": False})["block_vr_videos"])

    def test_log_retention_setting_is_validated_and_persisted(self):
        self.assertEqual(app.get_settings()["log_retention_days"], 15)
        self.assertEqual(app.save_settings({"log_retention_days": 30})["log_retention_days"], 30)
        self.assertEqual(app.get_settings()["log_retention_days"], 30)
        for invalid in (0, 366, True, "15"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(app.AppError, "1 到 365 天"):
                app.save_settings({"log_retention_days": invalid})

    def test_transmission_setting_is_rejected_and_legacy_setting_defaults_to_qbittorrent(self):
        with self.assertRaisesRegex(app.AppError, "仅支持 qBittorrent"):
            app.save_settings({"downloader": {"type": "transmission", "url": "http://nas:9091"}})
        app.write_json(app.SETTINGS_FILE, {"downloader": {"type": "transmission", "url": "http://nas:8080", "username": "u", "password": "p"}})
        self.assertEqual(app.get_settings()["downloader"]["type"], "qbittorrent")
        self.assertEqual(app.public_settings()["downloader"]["type"], "qbittorrent")

    def test_retired_subtitle_collection_setting_only_preserves_the_saved_directory(self):
        directory = str(Path(app.DATA_ROOT) / "subtitles")
        app.write_json(app.SETTINGS_FILE, {"subtitle_collection_dir": directory})
        self.assertNotIn("subtitle_collection_dir", app.public_settings())
        saved = app.save_settings({"debug_mode": True, "subtitle_collection_dir": "/ignored"})
        self.assertNotIn("subtitle_collection_dir", saved)
        self.assertEqual(app.get_settings()["subtitle_collection_dir"], directory)

    def test_subscription_counts_follow_indexed_video_files_and_removals(self):
        root = Path(app.DATA_ROOT) / "counts"
        root.mkdir()
        first = root / "IPX-536-A.mp4"
        second = root / "IPX-536-B.mp4"
        first.touch()
        second.touch()
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "one", "performer": "Actress", "download_dir": str(root)},
            {"id": "two", "performer": "Other", "download_dir": str(root / "other")},
        ])
        app.get_subscription_videos("one")
        self.assertEqual([item["video_count"] for item in app.subscriptions_with_video_counts()], [2, 0])
        second.unlink()
        app.get_subscription_videos("one")
        self.assertEqual(app.subscriptions_with_video_counts()[0]["video_count"], 1)

    def test_mteam_request_interval_can_be_configured_and_is_validated(self):
        saved = app.save_settings({"mteam_request_interval_seconds": 12})
        self.assertEqual(saved["mteam_request_interval_seconds"], 12)
        self.assertEqual(app.get_settings()["mteam_request_interval_seconds"], 12)
        for interval in (0, 61, True, 1.5):
            with self.subTest(interval=interval), self.assertRaisesRegex(app.AppError, "请求间隔须为 1 到 60 秒"):
                app.save_settings({"mteam_request_interval_seconds": interval})

    def test_mteam_id_backfill_is_queued_and_processed_by_background_worker(self):
        subscription = app.create_subscription({"performer": "Actress", "download_dir": "/media/async-backfill"})
        queued = app.queue_mteam_id_backfill(subscription["id"])
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(app.get_mteam_id_backfill_status(subscription["id"])["state"], "queued")
        request = app.pop_scan_request()
        self.assertEqual(request["action"], "mteam_id_backfill")
        class QueuedDownloader:
            config = {"type": "qbittorrent"}

        with patch.object(app, "scan_local_releases", return_value={}):
            with patch.object(app, "Downloader", return_value=QueuedDownloader()):
                app.run_mteam_id_backfill_request(request)
        status = app.get_mteam_id_backfill_status(subscription["id"])
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["summary"]["filled"], 0)

    def test_subscription_validation_and_separate_same_number_records(self):
        one = app.create_subscription({"performer": "三上悠亚", "keywords": "ltx", "blacklist": ["ssni 939", "FC2 PPV 1234567", "SSNI-939"], "download_dir": "/vol1/video/a"})
        two = app.create_subscription({"performer": "三上悠亚", "keywords": "1080p", "download_dir": "/vol1/video/b"})
        records = {one["id"]: {"SSNI-618": {"code": "SSNI-618"}}, two["id"]: {"SSNI-618": {"code": "SSNI-618"}}}
        self.assertNotEqual(one["id"], two["id"])
        self.assertEqual(one["search_keywords"], ["三上悠亚"])
        self.assertEqual(two["search_keywords"], ["三上悠亚 1080p"])
        self.assertEqual(one["blacklist"], ["SSNI-939", "FC2-PPV-1234567"])
        self.assertEqual(len(records), 2)
        with self.assertRaises(app.AppError):
            app.create_subscription({"performer": "Test", "download_dir": "relative"})
        with self.assertRaises(app.AppError):
            app.create_subscription({"performer": "Test", "download_dir": "/"})
        with self.assertRaisesRegex(app.AppError, "黑名单番号格式无效"):
            app.create_subscription({"performer": "Test", "blacklist": ["not-a-code"], "download_dir": "/video"})

    def test_subscription_accepts_multiple_exact_search_keywords_without_legacy_ltx_suffix(self):
        subscription = app.create_subscription({
            "performer": "新有菜", "search_keywords": ["新有菜 ltx", "桥本有菜 ltx", "新有菜 ltx"],
            "download_dir": "/vol1/video/aliases",
        })
        self.assertEqual(subscription["search_keywords"], ["新有菜", "桥本有菜"])
        defaulted = app.validate_subscription({"performer": "三上悠亚", "download_dir": "/vol1/video/default"})
        self.assertEqual(defaulted["search_keywords"], ["三上悠亚"])
        self.assertEqual(app.subscription_search_keywords({
            "performer": "新有菜", "search_keywords": ["新有菜 ltx", "桥本有菜 ltx"],
        }), ["新有菜", "桥本有菜"])

    def test_multiple_search_keywords_run_separately_and_deduplicate_mteam_ids(self):
        first = {"id": "100", "code": "ABC-001", "title": "ABC-001 A"}
        duplicate = {"id": "100", "code": "ABC-001", "title": "ABC-001 A"}
        second = {"id": "200", "code": "ABC-002", "title": "ABC-002 B"}
        with patch.object(app, "mteam_search", side_effect=[[first], [duplicate, second]]) as search:
            results = app.search_subscription_releases(["新有菜", "桥本有菜"], "token", "新有菜")
        self.assertEqual([call.args[0] for call in search.call_args_list], ["新有菜", "桥本有菜"])
        self.assertEqual([item["id"] for item in results], ["100", "200"])

    def test_subscription_edit_and_delete_preserve_other_subscription(self):
        one = app.create_subscription({"performer": "One", "download_dir": "/video/one"})
        two = app.create_subscription({"performer": "Two", "download_dir": "/video/two"})
        updated = app.update_subscription(one["id"], {"performer": "One Updated", "download_dir": "/video/one"})
        self.assertEqual(updated["performer"], "One Updated")
        app.delete_subscription(one["id"])
        self.assertEqual([item["id"] for item in app.list_subscriptions()], [two["id"]])

    def test_subscription_sidebar_order_is_persisted_without_reordering_check_order(self):
        one = app.create_subscription({"performer": "One", "download_dir": "/video/one"})
        two = app.create_subscription({"performer": "Two", "download_dir": "/video/two"})
        three = app.create_subscription({"performer": "Three", "download_dir": "/video/three"})
        saved = app.save_subscription_order({"order": [three["id"], one["id"], two["id"]]})
        self.assertEqual([item["id"] for item in saved], [three["id"], one["id"], two["id"]])
        self.assertEqual([item["id"] for item in app.subscriptions_with_video_counts()],
                         [three["id"], one["id"], two["id"]])
        self.assertEqual([item["id"] for item in app.list_subscriptions()],
                         [one["id"], two["id"], three["id"]])
        with self.assertRaisesRegex(app.AppError, "排序数据无效"):
            app.save_subscription_order({"order": [one["id"], one["id"], three["id"]]})

    def test_subscription_edit_preserves_blacklist_when_field_is_omitted(self):
        one = app.create_subscription({"performer": "One", "blacklist": ["IPX-811"], "download_dir": "/video/one"})
        updated = app.update_subscription(one["id"], {"performer": "One Updated", "download_dir": "/video/one"})
        self.assertEqual(updated["blacklist"], ["IPX-811"])

    def test_subscription_language_filter_defaults_on_and_preserves_explicit_off(self):
        subscription = app.create_subscription({"performer": "Actress", "download_dir": "/video/one"})
        self.assertTrue(subscription["exclude_non_chinese"])
        app.update_subscription(subscription["id"], {"exclude_non_chinese": False})
        updated = app.update_subscription(subscription["id"], {"performer": "Updated"})
        self.assertFalse(updated["exclude_non_chinese"])
        self.assertFalse(app.list_subscriptions()[0]["exclude_non_chinese"])

    def test_subscription_4k_filter_defaults_off_and_persists_per_subscription(self):
        subscription = app.create_subscription({"performer": "Actress", "download_dir": "/video/one"})
        self.assertFalse(subscription["only_4k"])
        app.update_subscription(subscription["id"], {"only_4k": True})
        app.update_subscription(subscription["id"], {"performer": "Updated"})
        self.assertTrue(app.list_subscriptions()[0]["only_4k"])
        self.assertFalse(app.update_subscription(subscription["id"], {"only_4k": False})["only_4k"])

    def test_subscription_scrape_only_defaults_off_and_is_saved_per_subscription(self):
        regular = app.create_subscription({"performer": "One", "download_dir": "/video/one"})
        scrape_only = app.create_subscription({
            "performer": "Two", "download_dir": "/video/two", "skip_new_downloads": True,
        })
        self.assertFalse(regular["skip_new_downloads"])
        updated = app.update_subscription(scrape_only["id"], {"performer": "Two Updated"})
        self.assertTrue(updated["skip_new_downloads"])
        listed = {item["id"]: item for item in app.subscriptions_with_video_counts()}
        self.assertTrue(listed[scrape_only["id"]]["skip_new_downloads"])
        updated = app.update_subscription(scrape_only["id"], {"skip_new_downloads": False})
        self.assertFalse(updated["skip_new_downloads"])

    def test_queue_scan_can_target_one_subscription(self):
        one = app.create_subscription({"performer": "One", "download_dir": "/video/one"})
        two = app.create_subscription({"performer": "Two", "download_dir": "/video/two"})
        queued = app.queue_scan("manual", one["id"], True)
        self.assertEqual(queued["state"], "queued")
        app.queue_scan("manual", two["id"])
        requests = app.read_scan_requests()
        self.assertEqual([item["subscription_id"] for item in requests], [one["id"], two["id"]])
        self.assertTrue(requests[0]["refresh_existing_info"])
        self.assertEqual(app.pop_scan_request()["subscription_id"], one["id"])
        self.assertEqual(app.pop_scan_request()["subscription_id"], two["id"])
        app.write_json(app.REQUEST_FILE, {"trigger": "manual", "subscription_id": one["id"]})
        self.assertEqual(app.pop_scan_request()["subscription_id"], one["id"])
        with self.assertRaisesRegex(app.AppError, "订阅不存在"):
            app.queue_scan("manual", "missing")

    def test_corrupt_state_is_backed_up_and_check_status_reports_failure(self):
        original = "{broken state"
        app.RECORDS_FILE.write_text(original, encoding="utf-8")
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token"})
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "sub", "performer": "Actress", "download_dir": "/video"}])
        status = app.run_poll("manual")
        self.assertEqual(status["state"], "failed")
        self.assertIn("已损坏", status["message"])
        self.assertEqual(app.RECORDS_FILE.read_text(encoding="utf-8"), original)
        backups = list(Path(app.DATA_ROOT).glob(f"{app.RECORDS_FILE.name}.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_mteam_request_spacing_is_persisted_between_calls(self):
        with patch.object(app.time, "time", side_effect=[100.0, 100.0, 100.2, 101.0]), patch.object(app.time, "sleep") as sleep:
            app.wait_for_mteam_request()
            first = app.read_json(app.MTEAM_REQUEST_STATE_FILE, {})
            app.wait_for_mteam_request()
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 4.8)
        self.assertEqual(first["next_request_at"], 105.0)
        self.assertEqual(app.read_json(app.MTEAM_REQUEST_STATE_FILE, {})["next_request_at"], 106.0)

    def test_configured_mteam_request_interval_controls_cross_process_spacing(self):
        app.save_settings({"mteam_request_interval_seconds": 12})
        write_json, filesystem_sleep = app.write_json, app.time.sleep

        def write_request_state(path, value):
            # Windows may briefly lock the state file during an atomic replacement.
            with patch.object(app.time, "sleep", filesystem_sleep):
                write_json(path, value)

        with patch.object(app.time, "time", side_effect=[200.0, 200.0, 200.2, 201.0]), \
             patch.object(app.time, "sleep") as sleep, patch.object(app, "write_json", side_effect=write_request_state):
            app.wait_for_mteam_request()
            app.wait_for_mteam_request()
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 11.8)
        self.assertEqual(app.read_json(app.MTEAM_REQUEST_STATE_FILE, {})["next_request_at"], 213.0)

    def test_scheduler_restores_last_scan_time_from_persisted_status(self):
        app.write_json(app.STATUS_FILE, {"state": "completed", "last_scan_at": "2026-11-13T02:30:00+00:00"})
        expected = app.datetime.datetime.fromisoformat("2026-11-13T02:30:00+00:00").timestamp()
        self.assertEqual(app.scheduler_last_run(), expected)

    def test_manual_scan_does_not_change_global_scheduled_scan_time(self):
        scheduled_at = "2026-11-13T02:30:00+00:00"
        manual_at = "2026-11-13T03:00:00+00:00"
        app.record_scheduled_run("scheduled", scheduled_at)
        app.record_scheduled_run("manual", manual_at)
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_run_at"], scheduled_at)
        self.assertEqual(app.scheduler_last_run(), app.datetime.datetime.fromisoformat(scheduled_at).timestamp())
        app.write_json(app.STATUS_FILE, {"trigger": "manual", "state": "completed", "last_scan_at": manual_at})
        self.assertEqual(app.scheduler_last_run(), app.datetime.datetime.fromisoformat(scheduled_at).timestamp())

    def test_scheduled_scan_updates_global_timer(self):
        scheduled_at = "2026-11-13T03:30:00+00:00"
        self.assertTrue(app.record_scheduled_run("scheduled", scheduled_at))
        self.assertEqual(app.scheduler_last_run(), app.datetime.datetime.fromisoformat(scheduled_at).timestamp())

    def test_status_exposes_next_scheduled_scan_time(self):
        app.write_json(app.SETTINGS_FILE, {"poll_interval_minutes": 30, "auto_scan": True})
        app.write_json(app.STATUS_FILE, {"state": "completed", "last_scan_at": "2026-11-13T02:30:00+00:00"})
        status = app.get_status()
        expected = app.datetime.datetime.fromisoformat("2026-11-13T02:30:00+00:00").timestamp() + 30 * 60
        self.assertEqual(status["next_scan_at"], expected)
        self.assertEqual(status["poll_interval_minutes"], 30)
        self.assertTrue(status["auto_scan"])

    def test_status_hides_next_scheduled_scan_when_auto_scan_disabled(self):
        app.write_json(app.SETTINGS_FILE, {"poll_interval_minutes": 30, "auto_scan": False})
        app.write_json(app.STATUS_FILE, {"state": "completed", "last_scan_at": "2026-11-13T02:30:00+00:00"})
        status = app.get_status()
        self.assertFalse(status["auto_scan"])
        self.assertEqual(status["next_scan_at"], 0)

    def test_fixed_schedule_settings_preserve_legacy_interval_and_validate_payload(self):
        app.write_json(app.SETTINGS_FILE, {"auto_scan": False, "poll_interval_minutes": 35})
        self.assertEqual(app.public_settings()["scan_schedule"], "interval")
        self.assertEqual(app.public_settings()["scan_time"], "03:00")
        self.assertEqual(app.public_settings()["scan_weekday"], 0)
        self.assertFalse(app.public_settings()["auto_scan"])
        clock = app.datetime.datetime(2026, 12, 14, 9).timestamp()
        with patch.object(app.time, "time", return_value=clock):
            app.save_settings({"auto_scan": True, "scan_schedule": "weekly", "scan_time": "09:30", "scan_weekday": 3})
        saved = app.save_settings({"debug_mode": True})
        self.assertEqual((saved["scan_schedule"], saved["scan_time"], saved["scan_weekday"]), ("weekly", "09:30", 3))
        self.assertEqual(app.get_settings()["fixed_schedule_since"], clock)
        self.assertEqual(app.save_settings({"scan_schedule": "interval"})["poll_interval_minutes"], 35)
        for invalid in ({"scan_schedule": []}, {"scan_time": "9:30"}, {"scan_time": "24:00"},
                        {"scan_weekday": -1}, {"scan_weekday": 7}, {"scan_weekday": True}):
            with self.subTest(invalid=invalid), self.assertRaises(app.AppError):
                app.save_settings(invalid)

    def test_next_fixed_scan_uses_nas_wall_time_across_midnight_and_week(self):
        for mode, hour, expected, label in (
            ("daily", "00:10", app.datetime.datetime(2026, 12, 21, 0, 10), "12/21 00:10"),
            ("weekly", "21:30", app.datetime.datetime(2026, 12, 21, 21, 30), "12/21 21:30"),
        ):
            with self.subTest(mode=mode):
                app.write_json(app.SETTINGS_FILE, {"scan_schedule": mode, "scan_time": hour, "scan_weekday": 0})
                now = app.datetime.datetime(2026, 12, 20, 23, 59).timestamp()
                with patch.object(app.time, "time", return_value=now):
                    status = app.get_status()
                self.assertEqual(status["next_scan_at"], expected.timestamp())
                self.assertEqual(status["next_scan_local"], label)
                self.assertFalse(status["fixed_scan_pending"])

    def test_fixed_schedule_ignores_offline_slots_and_changes_start_at_next_slot(self):
        day = app.datetime.datetime(2026, 12, 14, 3).timestamp()
        app.write_json(app.SETTINGS_FILE, {"scan_schedule": "daily"})
        app.write_json(app.SCHEDULE_FILE, {"scheduler_started_at": day + 60})
        with patch.object(app.time, "time", return_value=day + 120):
            self.assertEqual(app.claim_fixed_scan(app.get_settings()), "")
            self.assertEqual(app.get_status()["next_scan_local"], "12/15 03:00")
        app.write_json(app.SCHEDULE_FILE, {"scheduler_started_at": day - 60})
        with patch.object(app.time, "time", return_value=day + 120):
            self.assertTrue(app.get_status()["fixed_scan_pending"])
            app.save_settings({"auto_scan": False})
            self.assertEqual(app.get_status()["next_scan_at"], 0)
            app.save_settings({"auto_scan": True})
            self.assertEqual(app.claim_fixed_scan(app.get_settings()), "")
            self.assertEqual(app.get_status()["next_scan_local"], "12/15 03:00")

    def test_scheduler_waits_for_repairs_and_manual_queue_then_runs_one_fixed_round(self):
        before_due = app.datetime.datetime(2026, 12, 14, 2, 59).timestamp()
        latest_due = app.datetime.datetime(2026, 12, 16, 3).timestamp()
        clock = before_due
        calls = []
        iterations = 0
        app.write_json(app.SETTINGS_FILE, {"scan_schedule": "daily"})
        app.save_scan_requests([{"action": "repair_data", "job_id": "repair"}, {"trigger": "manual"}])

        def repair(_request):
            nonlocal clock
            calls.append("repair")
            clock = latest_due + 60

        def sleep(_seconds):
            nonlocal iterations
            iterations += 1
            if iterations == 5:
                app._stop()

        with patch.object(app, "STOP_SCHEDULER", False), patch.object(app.signal, "signal"), \
             patch.object(app, "recover_data_repairs"), patch.object(app, "run_due_cover_index_cleanup"), \
             patch.object(app, "backfill_library_nfo_batch"), \
             patch.object(app, "run_data_repair_request", side_effect=repair), \
             patch.object(app, "run_poll", side_effect=lambda trigger, *_: calls.append(trigger)), \
             patch.object(app.time, "time", side_effect=lambda: clock), patch.object(app.time, "sleep", side_effect=sleep):
            app.scheduler_loop()
        self.assertEqual(calls, ["repair", "manual", "scheduled_daily"])
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_fixed_slot_at"], latest_due)

    def test_fixed_round_resumes_cooldown_and_stop_consumes_the_slot(self):
        due = app.datetime.datetime(2026, 12, 14, 3).timestamp()
        app.write_json(app.SETTINGS_FILE, {"scan_schedule": "weekly"})
        app.write_json(app.SCHEDULE_FILE, {"last_run_at": "", "scheduler_started_at": due - 60})

        def stop_during_retry(_deadline):
            status = app.read_json(app.STATUS_FILE, {})
            self.assertEqual(status["state"], "waiting_retry")
            self.assertEqual(status["trigger"], "scheduled_weekly")
            raise app.CheckStopped("已停止")

        with patch.object(app.time, "time", return_value=due + 1):
            trigger = app.claim_fixed_scan(app.get_settings())
            self.assertEqual(trigger, "scheduled_weekly")
            app.write_json(app.MTEAM_LIMIT_FILE, {"retry_at": due + 60})
            with patch.object(app, "wait_for_check_deadline", side_effect=app.MTeamRequestInterrupted("后台停止")):
                interrupted = app.run_poll(trigger)
            self.assertEqual(interrupted["state"], "waiting_retry")
            checkpoint = app.read_json(app.STATUS_FILE, {})
            with patch.object(app, "wait_for_check_deadline", side_effect=stop_during_retry):
                stopped = app.run_poll("scheduled", resume=checkpoint)
            self.assertEqual(stopped["state"], "stopped")
            self.assertEqual(stopped["run_id"], interrupted["run_id"])
            self.assertEqual(app.claim_fixed_scan(app.get_settings()), "")
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_fixed_slot_at"], due)
        self.assertTrue(any("每周定点检查" in entry["message"] for entry in app.get_logs()))

    def test_active_check_can_be_stopped_and_stop_request_is_scoped_to_run(self):
        app.write_json(app.STATUS_FILE, {"state": "running", "run_id": "active-run", "results": []})
        result = app.request_check_stop("active-run")
        self.assertEqual(result["state"], "stopping")
        self.assertTrue(app.check_stop_requested("active-run"))
        self.assertFalse(app.check_stop_requested("next-run"))
        self.assertTrue(app.get_status()["stop_requested"])
        with self.assertRaisesRegex(app.AppError, "已切换"):
            app.request_check_stop("old-run")

    def test_stop_request_rejects_inactive_check(self):
        app.write_json(app.STATUS_FILE, {"state": "completed", "run_id": "old-run", "results": []})
        with self.assertRaisesRegex(app.AppError, "已结束"):
            app.request_check_stop("old-run")

    def test_stopping_during_rate_limit_wait_ends_the_current_check(self):
        deadline = app.time.time() + 300
        app.write_json(app.MTEAM_LIMIT_FILE, {"retry_at": deadline, "trigger": "scheduled"})
        with patch.object(app.time, "sleep", side_effect=lambda _seconds: app.request_check_stop(app.get_status()["run_id"])):
            status = app.run_poll("scheduled")
        self.assertEqual(status["state"], "stopped")
        self.assertIn("等待已取消", status["message"])
        self.assertFalse(app.CHECK_STOP_FILE.exists())
        self.assertEqual(app.read_json(app.MTEAM_LIMIT_FILE, {}), {"retry_at": deadline, "resume": False})

    def test_scheduler_recovers_stale_running_state_without_queued_requests(self):
        app.write_json(app.STATUS_FILE, {"state": "running", "started_at": "2026-11-17T00:00:00+00:00", "results": []})
        self.assertTrue(app.recover_interrupted_poll())
        status = app.get_status()
        self.assertEqual(status["state"], "failed")
        self.assertIn("未正常完成", status["message"])
        self.assertTrue(status["last_scan_at"])
        self.assertEqual(app.get_logs()[-1]["event"], "scheduler_recovered")

    def test_scheduler_preserves_queued_work_when_recovering_stale_run(self):
        subscription = app.create_subscription({"performer": "One", "download_dir": "/video/one"})
        app.write_json(app.STATUS_FILE, {"state": "running", "started_at": "2026-11-17T00:00:00+00:00", "results": []})
        app.write_json(app.REQUEST_FILE, [{"trigger": "manual", "subscription_id": subscription["id"]}])
        self.assertTrue(app.recover_interrupted_poll())
        self.assertEqual(app.get_status()["state"], "queued")
        self.assertEqual(app.read_scan_requests()[0]["subscription_id"], subscription["id"])

    def test_subscription_video_listing_returns_number_and_local_filenames(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        video = root / "SSNI-618 1080p 中文字幕 x264.mkv"
        video.touch()
        subtitle = root / "SSNI-618 1080p 中文字幕 x264.MT.zh-HK.srt"
        subtitle.touch()
        subscription = app.create_subscription({"performer": "Actress", "download_dir": "/vol1/video"})
        local_rows = {"SSNI-618": [{"path": str(video), "title": video.name, "rank": [1, 1, 1], "metadata": {"subtitle_available": True}}]}
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {"SSNI-618": {"mteam_metadata": {"id": "1289514", "title": "SSNI-618 4K 非中文 x265", "smallDescr": "LTX模型无码破解 三上悠亚", "rank": [2, 0, 2]}}}})
        with patch.object(app, "scan_local_releases", return_value=local_rows), patch.object(app, "list_local_video_files", side_effect=AssertionError("subscription listing must reuse the scan result")):
            rows = app.get_subscription_videos(subscription["id"])
        self.assertEqual(rows["videos"][0]["code"], "SSNI-618")
        self.assertEqual([item["name"] for item in rows["videos"][0]["files"]], [video.name])
        self.assertEqual(rows["videos"][0]["rank"], [2, 1, 2])
        self.assertEqual(rows["videos"][0]["files"][0]["rank_source"], "M-Team")
        self.assertEqual(rows["videos"][0]["files"][0]["mteam_id"], "1289514")
        self.assertEqual(rows["videos"][0]["files"][0]["subtitle"], "LTX模型无码破解 三上悠亚")
        self.assertEqual(rows["videos"][0]["files"][0]["subtitle_paths"], [str(subtitle)])
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("SELECT code, rank_source, rank_json FROM local_videos").fetchall(), [("SSNI-618", "M-Team", "[2, 1, 2]")])
            self.assertEqual(database.execute("SELECT name FROM local_video_files").fetchall(), [(video.name,)])

        video.unlink()
        with patch.object(app, "scan_local_releases", return_value={}), patch.object(app, "list_local_video_files", return_value=[]):
            rows = app.get_subscription_videos(subscription["id"])
        self.assertEqual(rows["videos"], [])
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM local_videos").fetchone()[0], 0)
            self.assertEqual(database.execute("SELECT COUNT(*) FROM local_video_files").fetchone()[0], 0)

    def test_manual_mteam_id_binding_is_scoped_to_one_unbound_video_and_saved_to_index(self):
        root = Path(app.DATA_ROOT) / "manual-bind"
        subscription_dir = root / "subscription"
        subscription_dir.mkdir(parents=True)
        video = subscription_dir / "IPX-123.mp4"
        video.write_bytes(b"video")
        subscription = {"id": "manual-bind", "performer": "Actress", "download_dir": str(subscription_dir)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        videos = {"IPX-123": [{
            "path": str(video), "title": video.name, "rank": [1, 1, 1],
            "metadata": {"subtitle_available": True},
        }]}
        with patch.object(app, "scan_local_releases", return_value=videos):
            result = app.bind_subscription_video_mteam_id(
                subscription["id"], "ipx 123", str(video), "1291234",
            )
        self.assertEqual(result["mteam_id"], "1291234")
        records = app.read_json(app.RECORDS_FILE, {})
        bound = records[subscription["id"]]["IPX-123"]["local_files"][str(video)]
        self.assertEqual((bound["id"], bound["id_source"]), ("1291234", "manual"))
        with closing(app.connect_video_database()) as database:
            self.assertEqual(
                database.execute(
                    "SELECT mteam_id FROM local_video_files WHERE subscription_id=? AND code=? AND path=?",
                    (subscription["id"], "IPX-123", str(video)),
                ).fetchone()[0],
                "1291234",
            )
        with patch.object(app, "scan_local_releases", return_value=videos), self.assertRaisesRegex(app.AppError, "已绑定"):
            app.bind_subscription_video_mteam_id(subscription["id"], "IPX-123", str(video), "1299999")
        with self.assertRaisesRegex(app.AppError, "至少 5 位数字"):
            app.bind_subscription_video_mteam_id(subscription["id"], "IPX-123", str(video), "bad-id")

    def test_manual_mteam_binding_rejects_files_outside_subscription(self):
        root = Path(app.DATA_ROOT) / "manual-bind-scope"
        subscription_dir = root / "subscription"
        other_dir = root / "other"
        subscription_dir.mkdir(parents=True)
        other_dir.mkdir()
        video = other_dir / "IPX-123.mp4"
        video.touch()
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "manual-bind", "performer": "Actress", "download_dir": str(subscription_dir)},
        ])
        with self.assertRaisesRegex(app.AppError, "不在当前订阅目录内"):
            app.bind_subscription_video_mteam_id("manual-bind", "IPX-123", str(video), "1291234")

    def test_backfill_mteam_id_requires_matching_mteam_tracker_and_exact_file_path(self):
        root = Path(app.DATA_ROOT) / "backfill"
        root.mkdir()
        video = root / "SSNI-618 1080p x264.mkv"
        video.touch()
        unrelated = root / "SSIS-181 1080p.mkv"
        unrelated.touch()
        subscription = {"id": "backfill", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])

        class BackfillDownloader:
            config = {"type": "qbittorrent"}

            def list_tasks(self, hashes=None):
                return {
                    "abc": {"name": video.name, "content_path": str(video), "save_path": str(root)},
                    "def": {"name": unrelated.name, "content_path": str(unrelated), "save_path": str(root)},
                    "ghi": {"name": video.name, "content_path": str(root / "other" / video.name), "save_path": str(root / "other")},
                }

            def list_task_files(self, info_hash):
                return [{"name": video.name if info_hash == "abc" else unrelated.name}]

            def task_mteam_metadata(self, info_hash):
                if info_hash == "abc":
                    return {"comment": "https://kp.m-team.cc/detail/1289514"}, [{"url": "udp://tracker.manfuz.co/announce"}]
                return {"comment": "1280000" if info_hash == "def" else "1287777"}, [{"url": "https://tracker.example.net/announce" if info_hash == "def" else "https://tracker.m-team.cc/announce"}]

        result = app.backfill_subscription_mteam_ids(subscription["id"], BackfillDownloader())
        self.assertEqual(result["filled"], 1)
        self.assertEqual(result["already_present"], 0)
        rows = app.get_subscription_videos(subscription["id"])
        by_name = {item["name"]: item["mteam_id"] for row in rows["videos"] for item in row["files"]}
        self.assertEqual(by_name, {video.name: "1289514", unrelated.name: ""})

    def test_backfill_mteam_id_does_not_overwrite_existing_or_ambiguous_ids(self):
        root = Path(app.DATA_ROOT) / "backfill-existing"
        root.mkdir()
        video = root / "SSNI-618 1080p x264.mkv"
        video.touch()
        subscription = {"id": "backfill", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {"SSNI-618": {"local_files": {str(video): {"id": "1111111"}}}}})

        class BackfillDownloader:
            config = {"type": "qbittorrent"}

            def list_tasks(self, hashes=None):
                return {}

        result = app.backfill_subscription_mteam_ids(subscription["id"], BackfillDownloader())
        self.assertEqual(result["filled"], 0)
        self.assertEqual(result["already_present"], 1)
        self.assertEqual(app.read_json(app.RECORDS_FILE, {})[subscription["id"]]["SSNI-618"]["local_files"][str(video)]["id"], "1111111")

    def test_backfill_repairs_same_number_files_using_their_own_torrent_comments(self):
        root = Path(app.DATA_ROOT) / "repair-duplicate-ids"
        root.mkdir()
        first = root / "SSNI-618-1080p.mp4"
        second = root / "SSNI-618-4K.mp4"
        first.touch()
        second.touch()
        subscription = {"id": "repair", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        app.write_json(app.RECORDS_FILE, {"repair": {"SSNI-618": {"local_files": {
            str(first): {"id": "1289514", "mediainfo": "correct first info"},
            str(second): {"id": "1289514", "mediainfo": "wrong first info", "rank": [1, 0, 1], "subtitle_check": {"status": "not_found"}},
        }}}})

        class BackfillDownloader:
            config = {"type": "qbittorrent"}

            def list_tasks(self):
                return {
                    "firsthash": {"name": first.name, "save_path": str(root), "content_path": str(first)},
                    "secondhash": {"name": second.name, "save_path": str(root), "content_path": str(second)},
                }

            def list_task_files(self, info_hash):
                return [{"name": first.name if info_hash == "firsthash" else second.name}]

            def task_mteam_metadata(self, info_hash):
                identifier = "1289514" if info_hash == "firsthash" else "1283063"
                return {"comment": f"https://kp.m-team.cc/detail/{identifier}"}, [{"url": "https://tracker.manfuz.co/announce"}]

        result = app.backfill_subscription_mteam_ids("repair", BackfillDownloader())
        self.assertEqual(result["filled"], 0)
        self.assertEqual(result["corrected"], 1)
        self.assertEqual(result["verified"], 2)
        saved = app.read_json(app.RECORDS_FILE, {})["repair"]["SSNI-618"]["local_files"]
        self.assertEqual(saved[str(first)]["id"], "1289514")
        self.assertEqual(saved[str(second)]["id"], "1283063")
        self.assertEqual(saved[str(second)]["torrent_hash"], "secondhash")
        self.assertNotIn("mediainfo", saved[str(second)])
        self.assertNotIn("subtitle_check", saved[str(second)])
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(dict(database.execute("SELECT name, mteam_id FROM local_video_files").fetchall()), {first.name: "1289514", second.name: "1283063"})

    def test_backfill_does_not_guess_paths_from_content_path_or_filename(self):
        root = Path(app.DATA_ROOT) / "strict-torrent-paths"
        root.mkdir()
        first = root / "SSNI-618-A.mp4"
        second = root / "SSNI-618-B.mp4"
        first.touch()
        second.touch()
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "strict", "performer": "Actress", "download_dir": str(root)}])

        class BackfillDownloader:
            config = {"type": "qbittorrent"}

            def list_tasks(self):
                return {"hash": {"name": first.name, "save_path": str(root), "content_path": str(second)}}

            def list_task_files(self, info_hash):
                return [{"name": first.name}]

            def task_mteam_metadata(self, info_hash):
                return {"comment": "1289514"}, [{"url": "https://tracker.m-team.cc/announce"}]

        result = app.backfill_subscription_mteam_ids("strict", BackfillDownloader())
        self.assertEqual(result["filled"], 1)
        saved = app.read_json(app.RECORDS_FILE, {})["strict"]["SSNI-618"]["local_files"]
        self.assertEqual(saved[str(first)]["id"], "1289514")
        self.assertNotIn(str(second), saved)

    def test_backfill_distinguishes_identical_filenames_in_mapped_subfolders_and_reuses_sid(self):
        root = Path(app.DATA_ROOT) / "mapped-duplicates"
        (root / "1080p").mkdir(parents=True)
        (root / "4K").mkdir()
        filename = "SSNI-618.mp4"
        first = root / "1080p" / filename
        second = root / "4K" / filename
        first.touch()
        second.touch()
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "mapped", "performer": "Actress", "download_dir": str(root)}])
        client = app.Downloader({"type": "qbittorrent", "url": "http://qb", "path_mappings": [{"local": str(root), "remote": "/downloads"}]})
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            parsed = urllib.parse.urlparse(request.full_url)
            if parsed.path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=one-session"})
            self.assertEqual(request.get_header("Cookie"), "SID=one-session")
            info_hash = urllib.parse.parse_qs(parsed.query).get("hash", [""])[0]
            folder = "1080p" if info_hash == "first" else "4K"
            if parsed.path.endswith("/torrents/info"):
                value = [{"hash": key, "name": f"SSNI-618 {subfolder}", "save_path": "/downloads", "content_path": f"/downloads/{subfolder}"} for key, subfolder in (("first", "1080p"), ("second", "4K"))]
            elif parsed.path.endswith("/files"):
                value = [{"name": f"{folder}/{filename}"}]
            elif parsed.path.endswith("/properties"):
                value = {"comment": "1289514" if info_hash == "first" else "1283063"}
            elif parsed.path.endswith("/trackers"):
                value = [{"url": "https://tracker.manfuz.co/announce"}]
            else:
                raise AssertionError(request.full_url)
            return FakeResponse(json.dumps(value).encode())

        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            result = app.backfill_subscription_mteam_ids("mapped", client)
        saved = app.read_json(app.RECORDS_FILE, {})["mapped"]["SSNI-618"]["local_files"]
        self.assertEqual(result["filled"], 2)
        self.assertEqual(saved[str(first)]["id"], "1289514")
        self.assertEqual(saved[str(second)]["id"], "1283063")
        self.assertEqual(sum(item.full_url.endswith("/auth/login") for item in calls), 1)

    def test_backfill_mteam_id_skips_conflicting_torrents_for_same_local_file(self):
        root = Path(app.DATA_ROOT) / "backfill-ambiguous"
        root.mkdir()
        video = root / "SSNI-618 1080p x264.mkv"
        video.touch()
        subscription = {"id": "backfill", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])

        class BackfillDownloader:
            config = {"type": "qbittorrent"}

            def list_tasks(self, hashes=None):
                return {
                    "abc": {"name": video.name, "content_path": str(video), "save_path": str(root)},
                    "def": {"name": video.name, "content_path": str(video), "save_path": str(root)},
                }

            def list_task_files(self, info_hash):
                return [{"name": video.name}]

            def task_mteam_metadata(self, info_hash):
                identifier = "1289514" if info_hash == "abc" else "1283063"
                return {"comment": identifier}, [{"url": "https://tracker.m-team.cc/announce"}]

        result = app.backfill_subscription_mteam_ids(subscription["id"], BackfillDownloader())
        self.assertEqual(result["filled"], 0)
        self.assertEqual(result["ambiguous"], 1)
        self.assertEqual(app.read_json(app.RECORDS_FILE, {})[subscription["id"]], {})

    def test_same_number_local_files_keep_individual_mteam_ids_and_ranks(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        first = root / "SSNI-865-UC.mp4"
        second = root / "SSNI-865-U.ltx.mp4"
        first.touch()
        second.touch()
        subscription = app.create_subscription({"performer": "Actress", "download_dir": "/vol1/video"})
        files = [
            {"path": str(first), "title": first.name, "rank": [1, 0, 1], "metadata": {}},
            {"path": str(second), "title": second.name, "rank": [2, 1, 2], "metadata": {}},
        ]
        records = {subscription["id"]: {"SSNI-865": {
            "mteam_metadata": {"id": "999", "rank": [2, 2, 2], "title": "shared wrong release"},
            "local_files": {
                str(first): {"id": "111", "rank": [1, 1, 1], "title": "SSNI-865 UC", "subtitle": "UC release"},
                str(second): {"id": "222", "rank": [2, 2, 2], "title": "SSNI-865 U LTX", "subtitle": "LTX release"},
            },
        }}}
        app.write_json(app.RECORDS_FILE, records)
        with patch.object(app, "scan_local_releases", return_value={"SSNI-865": files}), patch.object(app, "list_local_video_files", return_value=[first, second]):
            result = app.get_subscription_videos(subscription["id"])

        self.assertEqual(len(result["videos"]), 1)
        grouped = result["videos"][0]
        self.assertEqual(grouped["code"], "SSNI-865")
        self.assertEqual({file["mteam_id"] for file in grouped["files"]}, {"111", "222"})
        self.assertEqual({tuple(file["rank"]) for file in grouped["files"]}, {(1, 1, 1), (2, 2, 2)})
        self.assertEqual({file["name"] for file in grouped["files"]}, {first.name, second.name})
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(dict(database.execute("SELECT name, mteam_id FROM local_video_files").fetchall()), {first.name: "111", second.name: "222"})

    def test_local_file_matching_assigns_distinct_ids_from_release_title_variants(self):
        items = [
            {"path": "/videos/SSNI-865-UC.mp4"},
            {"path": "/videos/SSNI-865-U.ltx.mp4"},
        ]
        candidates = [
            {"id": "111", "title": "SSNI-865 UC 1080p 中文字幕"},
            {"id": "222", "title": "SSNI-865 U LTX 4K 内嵌中文"},
        ]
        self.assertEqual(app.match_local_file_candidates(items, candidates), {
            str(Path(items[0]["path"])): "111",
            str(Path(items[1]["path"])): "222",
        })

    def test_local_file_mteam_ids_are_cached_only_after_detail_actor_validation(self):
        root = Path(app.DATA_ROOT) / "variants"
        root.mkdir()
        first = root / "SSNI-865-UC.mp4"
        second = root / "SSNI-865-U.ltx.mp4"
        first.touch()
        second.touch()
        subscription = {"performer": "Actress"}
        items = [
            {"path": str(first), "title": first.name, "rank": [1, 0, 1], "metadata": {}},
            {"path": str(second), "title": second.name, "rank": [2, 0, 2], "metadata": {}},
        ]
        candidates = [
            {"id": "111", "code": "SSNI-865", "title": "SSNI-865 UC 1080p", "rank": [1, 1, 1], "resolution": "1080p", "video_codec": "x264", "metadata_complete": True},
            {"id": "222", "code": "SSNI-865", "title": "SSNI-865 U LTX 4K", "rank": [2, 2, 2], "resolution": "4K", "video_codec": "x265", "metadata_complete": True},
        ]
        record = {"code": "SSNI-865", "mteam_metadata": {"id": "999", "rank": [2, 2, 2], "title": "wrong shared metadata"}, "local_files": {
            str(first): {"id": "111", "rank": [1, 1, 1], "size": first.stat().st_size, "mtime_ns": first.stat().st_mtime_ns, "rank_version": app.LOCAL_MTEAM_RANK_VERSION - 1},
            str(second): {"id": "222", "rank": [2, 2, 2], "size": second.stat().st_size, "mtime_ns": second.stat().st_mtime_ns, "rank_version": app.LOCAL_MTEAM_RANK_VERSION - 1},
        }}
        details = {
            "111": {"performer": "Actress", "resolution": "1080p", "videoCodec": "x264", "hasChineseSubtitle": True},
            "222": {"performer": "Actress", "resolution": "4K", "videoCodec": "x265", "labelsNew": [{"name": "中字", "color": "red"}]},
        }
        with patch.object(app, "mteam_detail", side_effect=lambda identifier, token: details[str(identifier)]):
            app.cache_local_file_mteam_metadata(subscription, {"SSNI-865": items}, candidates, {"SSNI-865": record}, "token")

        self.assertEqual({Path(path).name: item["id"] for path, item in record["local_files"].items()}, {first.name: "111", second.name: "222"})
        self.assertTrue(all(item["rank_version"] == app.LOCAL_MTEAM_RANK_VERSION for item in record["local_files"].values()))
        rows = app.index_subscription_videos("sub", {"SSNI-865": items}, {"SSNI-865": record})
        self.assertEqual({file["mteam_id"] for row in rows for file in row["files"]}, {"111", "222"})

    def test_refresh_local_file_uses_saved_mteam_id_when_search_does_not_return_candidate(self):
        root = Path(app.DATA_ROOT) / "direct-refresh"
        root.mkdir()
        video = root / "IPX-536 4K x265.mkv"
        video.touch()
        subscription = {"performer": "Actress"}
        previous = {"id": "1278591", "title": video.name, "rank": [2, 1, 2], "resolution": "4K", "video_codec": "x265", "size": video.stat().st_size, "mtime_ns": video.stat().st_mtime_ns, "rank_version": app.LOCAL_MTEAM_RANK_VERSION - 1}
        record = {"code": "IPX-536", "local_files": {str(video): previous}}
        detail = {"performer": "Actress", "labelsNew": ["中字", "4k", "AI破解"], "hasChineseSubtitle": False, "resolution": "4K", "videoCodec": "H.265(x265/HEVC)"}
        with patch.object(app, "mteam_detail", return_value=detail) as request:
            app.cache_local_file_mteam_metadata(subscription, {"IPX-536": [{"path": str(video), "title": video.name, "rank": [2, 1, 2], "metadata": {}}]}, [], {"IPX-536": record}, "token", force_refresh=True)
        request.assert_called_once_with("1278591", "token")
        self.assertEqual(record["local_files"][str(video)]["id"], "1278591")
        self.assertEqual(record["local_files"][str(video)]["rank"], [2, 2, 2])

    def test_refresh_subscription_videos_updates_all_local_files_by_their_saved_ids(self):
        root = Path(app.DATA_ROOT) / "refresh-all"
        root.mkdir()
        first = root / "IPX-536 4K x265.mkv"
        second = root / "IPX-691 4K x265.mkv"
        first.touch()
        second.touch()
        subscription = {"id": "refresh-all", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token"})
        app.write_json(app.RECORDS_FILE, {"refresh-all": {
            "IPX-536": {"local_files": {str(first): {"id": "1278591", "rank": [2, 1, 2]}}},
            "IPX-691": {"local_files": {str(second): {"id": "1286061", "rank": [2, 1, 2]}}},
        }})
        details = {
            "1278591": {"performer": "Actress", "labelsNew": ["中字"], "hasChineseSubtitle": False, "resolution": "4K", "videoCodec": "x265"},
            "1286061": {"performer": "Actress", "labelsNew": ["中字"], "hasChineseSubtitle": False, "resolution": "4K", "videoCodec": "x265"},
        }
        with patch.object(app, "mteam_detail", side_effect=lambda identifier, token: details[str(identifier)]) as detail:
            result = app.refresh_subscription_videos("refresh-all")
        self.assertEqual(result, {"refreshed": 2, "skipped": 0, "failed": 0, "message": "视频信息刷新完成。"})
        self.assertEqual(detail.call_count, 2)
        saved = app.read_json(app.RECORDS_FILE, {})["refresh-all"]
        self.assertEqual(saved["IPX-536"]["local_files"][str(first)]["rank"], [2, 2, 2])
        self.assertEqual(saved["IPX-691"]["local_files"][str(second)]["rank"], [2, 2, 2])

    def test_hover_file_info_loads_and_caches_mteam_mediainfo(self):
        root = Path(app.DATA_ROOT) / "file-info"
        root.mkdir()
        video = root / "IPX-536.mkv"
        video.touch()
        subscription = {"id": "file-info", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token"})
        app.write_json(app.RECORDS_FILE, {"file-info": {"IPX-536": {"local_files": {str(video): {"id": "1278591"}}}}})
        mediainfo = "General\nComplete name : IPX-536.mkv\nVideo\nFormat : HEVC"
        with patch.object(app, "mteam_detail", return_value={"performer": "Actress", "mediainfo": mediainfo}) as detail:
            first = app.get_subscription_video_file_info("file-info", "IPX-536", str(video))
            second = app.get_subscription_video_file_info("file-info", "IPX-536", str(video))
        self.assertEqual(first, {"path": str(video.resolve()), "mediainfo": "常规\n完整名称 : IPX-536.mkv\n视频\n格式 : HEVC", "mediainfo_checked": True})
        self.assertEqual(second, first)
        detail.assert_called_once_with("1278591", "token")
        saved = app.read_json(app.RECORDS_FILE, {})["file-info"]["IPX-536"]["local_files"][str(video.resolve())]
        self.assertEqual(saved["mediainfo"], mediainfo)
        self.assertTrue(saved["mediainfo_checked"])

    def test_reads_only_the_selected_versions_same_name_nfo_without_rescanning(self):
        root = Path(app.DATA_ROOT) / "nfo-preview"
        root.mkdir()
        first, second = (root / name for name in ("ABC-123 first.mkv", "ABC-123 second.mp4"))
        first.touch()
        second.touch()
        nfo = first.with_suffix(".NFO")
        raw = "<movie>\n  <title>第一版</title>\n</movie>\n"
        nfo.write_bytes(raw.encode("utf-8-sig"))
        (root / "movie.nfo").write_text("<movie><title>共享 NFO</title></movie>", encoding="utf-8")
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "nfo-preview", "performer": "Actress", "download_dir": str(root)}])
        files = app.get_subscription_videos("nfo-preview")["videos"][0]["files"]
        self.assertEqual({file["name"]: file["has_nfo"] for file in files}, {first.name: True, second.name: False})
        endpoint = "/api/subscriptions/nfo-preview/videos/ABC-123/nfo"
        with patch.object(app, "scan_local_releases", side_effect=AssertionError("preview must reuse the index")), \
             patch.dict(os.environ, {"PATH_INFO": endpoint, "REQUEST_METHOD": "POST", "REQUEST_URI": ""}), \
             patch.object(app, "read_body", return_value={"path": str(first)}), patch.object(app, "emit_json") as emit:
            app.handle_request()
        emit.assert_called_once()
        status, result = emit.call_args.args
        self.assertEqual((status, result["name"].casefold(), result["content"]), ("200 OK", nfo.name.casefold(), raw))
        with self.assertRaisesRegex(app.AppError, "同名 NFO"):
            app.get_subscription_video_nfo("nfo-preview", "ABC-123", str(second))

    def test_nfo_preview_rejects_out_of_scope_and_oversize_files(self):
        root = Path(app.DATA_ROOT) / "nfo-scope"
        root.mkdir()
        video = root / "ABC-123.mp4"
        video.touch()
        outside = root.parent / "ABC-123.mp4"
        outside.touch()
        nfo = video.with_suffix(".nfo")
        nfo.write_bytes(b"x" * (app.MAX_NFO_BYTES + 1))
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "nfo-scope", "performer": "Actress", "download_dir": str(root)}])
        app.get_subscription_videos("nfo-scope")
        for code, path, reason in (
            ("ABC-123", outside, "订阅目录"), ("DEF-456", video, "当前版本"), ("ABC-123", video, "1 MiB"),
        ):
            with self.subTest(code=code, path=path):
                with self.assertRaisesRegex(app.AppError, reason):
                    app.get_subscription_video_nfo("nfo-scope", code, str(path))
        nfo.unlink()
        nfo.mkdir()
        with self.assertRaisesRegex(app.AppError, "普通文件"):
            app.get_subscription_video_nfo("nfo-scope", "ABC-123", str(video))

    def test_single_video_refresh_replaces_cached_mediainfo_and_keeps_other_file_metadata(self):
        root = Path(app.DATA_ROOT) / "refresh-mediainfo"
        root.mkdir()
        first = root / "IPX-536-A.mkv"
        second = root / "IPX-536-B.mkv"
        first.touch()
        second.touch()
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "refresh-info", "performer": "Actress", "download_dir": str(root)}])
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token"})
        for field in ("mediainfo", "mediaInfo", "media_info"):
            with self.subTest(field=field):
                app.write_json(app.RECORDS_FILE, {"refresh-info": {"IPX-536": {"local_files": {
                    str(first): {"id": "1278591", "mediainfo": "old info", "mediainfo_checked": True, "torrent_hash": "firsthash", "id_source": "qbittorrent_file"},
                    str(second): {"id": "1286061", "mediainfo": "other file info", "mediainfo_checked": True},
                }}}})
                detail = {"performer": "Actress", "resolution": "1080p", "videoCodec": "x265", "labelsNew": ["中字"], field: "Video\nFormat : HEVC\nWidth : 1920 pixels"}
                with patch.object(app, "mteam_detail", return_value=detail) as request:
                    result = app.refresh_subscription_video_file("refresh-info", "IPX-536", str(first))
                    hover = app.get_subscription_video_file_info("refresh-info", "IPX-536", str(first))
                request.assert_called_once_with("1278591", "token", force_refresh=True)
                self.assertEqual(result["file"]["mediainfo"], "视频\n格式 : HEVC\n宽度 : 1920 像素")
                self.assertEqual(result["file"]["mediainfo"], hover["mediainfo"])
                saved = app.read_json(app.RECORDS_FILE, {})["refresh-info"]["IPX-536"]["local_files"]
                self.assertEqual(saved[str(first)]["mediainfo"], detail[field])
                self.assertEqual(saved[str(first)]["torrent_hash"], "firsthash")
                self.assertEqual(saved[str(second)]["mediainfo"], "other file info")

    def test_single_video_refresh_removes_old_mediainfo_when_detail_has_none(self):
        root = Path(app.DATA_ROOT) / "refresh-empty-mediainfo"
        root.mkdir()
        video = root / "IPX-536.mkv"
        video.touch()
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "empty-info", "performer": "Actress", "download_dir": str(root)}])
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token"})
        app.write_json(app.RECORDS_FILE, {"empty-info": {"IPX-536": {"local_files": {str(video): {"id": "1278591", "mediainfo": "outdated", "mediainfo_checked": True}}}}})
        with patch.object(app, "mteam_detail", return_value={"performer": "Actress"}):
            result = app.refresh_subscription_video_file("empty-info", "IPX-536", str(video))
        self.assertEqual(result["file"]["mediainfo"], "")
        self.assertTrue(result["file"]["mediainfo_checked"])

    def test_mediainfo_localization_translates_labels_but_preserves_technical_values(self):
        source = "General\nComplete name : /media/IPX-536.mkv\nFile size : 14.7 GiB\nVideo\nFormat : HEVC\nWidth : 3 840 pixels\nHeight : 2 160 pixels\nAudio\nChannel(s) : 2 channels\nLanguage : Japanese\nText\nLanguage : Chinese"
        self.assertEqual(app.localize_mediainfo(source), "常规\n完整名称 : /media/IPX-536.mkv\n文件大小 : 14.7 GiB\n视频\n格式 : HEVC\n宽度 : 3 840 像素\n高度 : 2 160 像素\n音频\n声道数 : 2 声道\n语言 : 日语\n字幕\n语言 : 中文")

    def test_existing_video_subtitle_is_fetched_once_and_cached(self):
        subscription = app.create_subscription({"performer": "三上悠亚", "download_dir": "/vol1/video"})
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token"})
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {"SSNI-618": {"code": "SSNI-618", "mteam_metadata": {"id": "1279622", "title": "SSNI-618"}}}})
        subtitle = "LTX模型无码破解 三上悠亚 4k高清高画质破解 无水印 5090显卡自行破解 4k x265 60FPS"
        with patch.object(app, "mteam_detail", return_value={"smallDescr": subtitle}) as detail:
            self.assertEqual(app.get_subscription_video_subtitle(subscription["id"], "SSNI-618"), {"subtitle": subtitle})
            self.assertEqual(app.get_subscription_video_subtitle(subscription["id"], "SSNI-618"), {"subtitle": subtitle})
        detail.assert_called_once_with("1279622", "token")
        saved = app.read_json(app.RECORDS_FILE, {})[subscription["id"]]["SSNI-618"]["mteam_metadata"]
        self.assertTrue(saved["subtitle_checked"])

    def test_short_video_subtitle_falls_back_to_mteam_main_title(self):
        subscription = app.create_subscription({"performer": "三上悠亚", "download_dir": "/vol1/video"})
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {"SSNI-618": {"code": "SSNI-618", "mteam_metadata": {"id": "1279622", "title": "SSNI-618 M-Team 主标题", "subtitle": "LTX", "subtitle_checked": True}}}})
        self.assertEqual(app.get_subscription_video_subtitle(subscription["id"], "SSNI-618"), {"subtitle": "SSNI-618 M-Team 主标题"})
        self.assertEqual(app.subtitle_display_text("短标题", "主标题"), "主标题")
        self.assertEqual(app.subtitle_display_text("六个中文字符", "主标题"), "六个中文字符")

    def test_video_tooltip_returns_cached_mteam_subtitle_instead_of_main_title(self):
        subscription = app.create_subscription({"performer": "三上悠亚", "download_dir": "/vol1/video"})
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {"SSNI-618": {"code": "SSNI-618", "mteam_metadata": {
            "id": "1279622", "title": "SSNI-618 M-Team 主标题", "subtitle": "LTX模型无码破解 三上悠亚", "subtitle_checked": True,
        }}}})
        self.assertEqual(app.get_subscription_video_subtitle(subscription["id"], "SSNI-618"), {"subtitle": "LTX模型无码破解 三上悠亚"})

    def test_activity_reads_live_downloader_tasks_and_joins_subscription_by_hash(self):
        subscription = app.create_subscription({"performer": "Actress", "download_dir": "/vol1/video"})
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080", "username": "user", "password": "secret"}})
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {
            "SSNI-618": {"current": {"id": "1289514", "hash": "livehash", "rank": [2, 1, 2]}},
            "IPX-813": {"current": {"hash": "untaggedhash"}},
            "FAILED-001": {"last_error": "M-Team 参数错误"},
        }})

        class LiveDownloader:
            def __init__(self, config):
                self.config = config

            def list_tasks(self, *, category, status_filter):
                return {
                    "livehash": {"name": "SSNI-618 4K", "progress": .42, "state": "downloading", "tags": "其他, AV订阅-馒头"},
                    "otherhash": {"name": "Other active torrent", "progress": .25, "state": "stalledDL", "tags": "AV订阅-馒头"},
                    "numberedhash": {"name": "IPX-811 1080p x264", "progress": .25, "state": "stalledDL", "tags": "AV订阅-馒头"},
                    "queuedhash": {"name": "IPX-812 1080p x264", "progress": 0, "state": "queuedDL", "tags": "AV订阅-馒头"},
                    "donehash": {"name": "IPX-814", "progress": 1, "complete": True, "state": "uploading", "tags": "AV订阅-馒头"},
                    "errorhash": {"name": "IPX-816", "state": "missingFiles", "failed": True, "tags": "AV订阅-馒头"},
                    "untaggedhash": {"name": "IPX-813", "progress": .25, "state": "downloading"},
                    "similartaghash": {"name": "IPX-815", "progress": .25, "state": "downloading", "tags": "旧AV订阅-馒头, AV订阅-馒头备份"},
                    "sportshash": {"name": "2026 T20I Australia V England 1080p KAYO WEBRiP 50FPS H265 AAC-THECiG.mkv", "state": "downloading"},
                }

        with patch.object(app, "Downloader", LiveDownloader):
            rows = app.get_activity()
        self.assertEqual(len(rows), 3)
        mapped = next(item for item in rows if item["hash"] == "livehash")
        self.assertEqual((mapped["subscription"], mapped["code"], mapped["progress"], mapped["mteam_id"]), ("Actress", "SSNI-618", 42.0, "1289514"))
        self.assertEqual(mapped["message"], "qBittorrent：下载中")
        unknown_subscription = next(item for item in rows if item["hash"] == "numberedhash")
        self.assertEqual((unknown_subscription["subscription"], unknown_subscription["code"]), ("未关联订阅", "IPX-811"))
        queued = next(item for item in rows if item["hash"] == "queuedhash")
        self.assertEqual(queued["message"], "qBittorrent：等待下载")
        self.assertNotIn("errorhash", [item["hash"] for item in rows])
        self.assertNotIn("otherhash", [item["hash"] for item in rows])
        self.assertNotIn("FAILED-001", [item["code"] for item in rows])

    def test_activity_prefers_upgrade_association_for_a_shared_downloader_task(self):
        regular = app.create_subscription({"performer": "Regular", "download_dir": "/vol1/regular"})
        upgrading = app.create_subscription({"performer": "Upgrading", "download_dir": "/vol1/upgrading"})
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})
        app.write_json(app.RECORDS_FILE, {
            regular["id"]: {"SSNI-618": {"current": {"hash": "sharedhash", "rank": [0, 0, 0]}}},
            upgrading["id"]: {"SSNI-618": {"pending": {"hash": "sharedhash", "rank": [2, 2, 0]}}},
        })

        class LiveDownloader:
            def __init__(self, config):
                self.config = config

            def list_tasks(self, *, category, status_filter):
                return {"sharedhash": {"name": "SSNI-618 4K", "progress": .42, "state": "downloading", "tags": "AV订阅-馒头"}}

        with patch.object(app, "Downloader", LiveDownloader):
            rows = app.get_activity()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["subscription"], rows[0]["state"], rows[0]["pending"]), ("Upgrading", "upgrading", True))

    def test_activity_resolves_unrecorded_tagged_task_by_unique_mapped_save_path(self):
        owner = app.create_subscription({"performer": "彩月七緒", "download_dir": "/local/actress"})
        for name in ("One", "Two"):
            app.create_subscription({"performer": name, "download_dir": "/local/shared"})
        app.write_json(app.SETTINGS_FILE, {"downloader": {
            "url": "http://nas:8080", "path_mappings": [{"local": "/local", "remote": "/remote"}],
        }})
        task = {"name": "CAWD-987", "state": "queuedDL", "tags": app.QB_SUBSCRIPTION_TAG}
        tasks = [
            {**task, "hash": "new", "save_path": "/remote/actress/CAWD-987/", "dlspeed": 1572864},
            {**task, "hash": "legacy", "save_path": "/remote/actress"},
            {**task, "hash": "ambiguous", "save_path": "/remote/shared/CAWD-987"},
            {**task, "hash": "unrelated", "save_path": "/remote/actress/OTHER-123"},
            {**task, "hash": "untagged", "save_path": "/remote/actress/CAWD-987", "tags": ""},
        ]
        with patch.object(app.Downloader, "_qb_login"), patch.object(app.Downloader, "_json", return_value=(tasks, None)) as request:
            rows = {item["hash"]: item for item in app.get_activity()}
        self.assertEqual(request.call_count, 1)
        url = urllib.parse.urlsplit(request.call_args.args[0])
        self.assertEqual(url.path, "/api/v2/torrents/info")
        self.assertEqual(urllib.parse.parse_qs(url.query),
                         {"category": [app.QB_SUBSCRIPTION_CATEGORY], "filter": ["downloading"]})
        for key in ("new", "legacy"):
            self.assertEqual((rows[key]["subscription_id"], rows[key]["subscription"]), (owner["id"], "彩月七緒"))
        self.assertEqual(rows["new"]["download_speed"], 1572864)
        self.assertEqual(rows["legacy"]["download_speed"], 0)
        for key in ("ambiguous", "unrelated"):
            self.assertEqual(rows[key]["subscription"], "未关联订阅")
        self.assertNotIn("untagged", rows)

    def test_activity_does_not_assign_untracked_tasks_to_a_subscription_by_title(self):
        subscription = app.create_subscription({"performer": "三上悠亚", "download_dir": "/vol1/video"})
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080", "username": "user", "password": "secret"}})
        app.write_json(app.RECORDS_FILE, {subscription["id"]: {
            "SSIS-663": {
                "last_error": "下载器 API 请求失败 (HTTP 409)",
                "mteam_metadata": {"id": "1234567", "rank": [1, 2, 2]},
            },
            "S01-2026": {"mteam_metadata": {"id": "2345678"}},
        }})

        task_titles = {
            "orphanhash": "SSIS-663 1080p",
            "season1": "20th Century Electric Catalogue S01 2026 1080p NF WEB-DL H.264",
            "season2": "Great Pretender S02 2024 1080p NF WEB-DL H.264",
            "sports1": "2026 T20I Australia V England 1080p KAYO WEBRip",
            "sports2": "20261121 tottenham-ipswich USA eng 1080p",
        }

        with patch.object(app.Downloader, "list_tasks", return_value={
            info_hash: {"name": title, "progress": .06, "state": "downloading", "tags": "AV订阅-馒头"}
            for info_hash, title in task_titles.items()
        }):
            rows = app.get_activity()
        self.assertEqual([row["hash"] for row in rows], ["orphanhash"])
        self.assertEqual((rows[0]["subscription_id"], rows[0]["subscription"], rows[0]["code"], rows[0]["mteam_id"]),
                         ("", "未关联订阅", "SSIS-663", ""))

    def test_activity_surfaces_downloader_read_errors(self):
        app.write_json(app.SETTINGS_FILE, {"downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})

        class UnavailableDownloader:
            def __init__(self, config):
                pass

            def list_tasks(self, *, category, status_filter):
                raise app.AppError("连接失败")

        with patch.object(app, "Downloader", UnavailableDownloader):
            rows = app.get_activity()
        self.assertEqual(rows[0]["state"], "failed")
        self.assertIn("无法读取下载器任务", rows[0]["message"])

    def test_manual_scan_queue_and_run_are_written_to_log(self):
        app.log_event("queue test", event="queued")
        app.log_event("worker started", event="started")
        self.assertEqual([item["event"] for item in app.get_logs()], ["queued", "started"])

    def test_logs_can_be_cleared_for_one_performer_or_all(self):
        app.log_event("one", subscription="Actress")
        app.log_event("other subscription", subscription="Other")
        app.log_event("background")
        self.assertEqual(app.clear_logs("Actress"), {"deleted": 1})
        self.assertEqual([item["message"] for item in app.get_logs()], ["other subscription", "background"])
        self.assertEqual(app.clear_logs(), {"deleted": 2})
        self.assertEqual(app.get_logs(), [])

    def test_legacy_json_logs_are_imported_once_and_incremental_reads_use_ids(self):
        legacy = [
            {"time": "2026-11-20T10:00:00+00:00", "event": "started", "message": "legacy", "round_id": "round-1"},
            {"time": "2026-11-20T10:00:01+00:00", "event": "completed", "message": "old"},
        ]
        app.write_json(app.LOG_FILE, legacy)
        imported = app.get_logs()
        self.assertEqual([item["message"] for item in imported], ["legacy", "old"])
        self.assertEqual(imported[0]["round_id"], "round-1")
        connection = app.connect_log_database()
        self.addCleanup(connection.close)
        self.assertFalse(connection.in_transaction)
        app.log_event("new", subscription="Actress")
        delta = app.get_logs(after_id=imported[-1]["id"])
        self.assertEqual([item["message"] for item in delta], ["new"])
        self.assertEqual(app.clear_logs("Actress"), {"deleted": 1})
        self.assertEqual([item["message"] for item in app.get_logs()], ["legacy", "old"])

    def test_legacy_log_import_is_not_truncated_to_500_entries(self):
        timestamp = app.now_iso()
        app.write_json(app.LOG_FILE, [
            {"time": timestamp, "event": "status", "message": str(index)}
            for index in range(505)
        ])
        rows = app.get_logs()
        self.assertEqual(len(rows), 500)
        self.assertEqual((rows[0]["message"], rows[-1]["message"]), ("5", "504"))
        self.assertEqual(len(app.get_logs(limit=500, before_id=rows[0]["id"])), 5)

    def test_logs_can_be_loaded_in_older_pages_without_losing_newer_entries(self):
        timestamp = app.now_iso()
        app.write_json(app.LOG_FILE, [
            {"time": timestamp, "event": "status", "message": str(index)}
            for index in range(505)
        ])
        newest = app.get_logs(limit=200)
        self.assertEqual((newest[0]["message"], newest[-1]["message"]), ("305", "504"))
        older = app.get_logs(limit=200, before_id=newest[0]["id"])
        self.assertEqual((older[0]["message"], older[-1]["message"]), ("105", "304"))
        self.assertEqual(len(app.get_logs(limit=500)), 500)

    def test_log_search_and_category_filters_query_all_retained_rows(self):
        timestamp = app.now_iso()
        app.write_json(app.LOG_FILE, [
            {
                "time": timestamp, "event": "status", "subscription": "Other",
                "message": f"ordinary {index}"
            }
            for index in range(250)
        ] + [
            {"time": timestamp, "event": "mteam_search_completed", "subscription": "Actress", "message": "needle rare match"}
        ])
        matches = app.get_logs(limit=200, keyword="needle rare", category="M-Team", subscription="Actress")
        self.assertEqual([item["message"] for item in matches], ["needle rare match"])
        self.assertEqual(app.get_logs(limit=200, keyword="ordinary", category="M-Team"), [])

    def test_log_category_keeps_separators_in_filtered_pages_and_incremental_reads(self):
        for event, message, subscription in [
            ("run_separator", "本轮检查开始", "Actress"),
            ("subscription_started", "开始检查", "Actress"),
            ("run_separator", "本轮检查结束", "Actress"),
            ("run_separator", "本轮修复开始 · IPZZ-079", "Actress"),
            ("repair_completed", "IPZZ-079 修复完成", "Actress"),
            ("run_separator", "本轮修复结束 · IPZZ-079", "Actress"),
            ("run_separator", "另一条订阅的分割线", "Other"),
        ]:
            app.log_event(message, event=event, subscription=subscription)
        filters = {"category": "修复", "subscription": "Actress"}
        newest = app.get_logs(limit=3, **filters)
        self.assertEqual([row["event"] for row in newest], ["run_separator", "repair_completed", "run_separator"])
        older = app.get_logs(before_id=newest[0]["id"], **filters)
        self.assertEqual([row["message"] for row in older], ["本轮检查开始", "本轮检查结束"])
        self.assertEqual(app.get_logs(after_id=older[-1]["id"], **filters), newest)
        self.assertEqual(app.get_logs(keyword="IPZZ 079", **filters), newest)
        self.assertEqual(app.get_logs(keyword="没有匹配", **filters), [])
        self.assertEqual(
            [row["event"] for row in app.get_logs(category="字幕", subscription="Actress")],
            ["run_separator"] * 4,
        )

    def test_log_retention_prunes_by_age_instead_of_entry_count(self):
        now = app.datetime.datetime.now(app.datetime.timezone.utc)
        old_time = (now - app.datetime.timedelta(days=16)).isoformat(timespec="seconds")
        recent_time = (now - app.datetime.timedelta(days=2)).isoformat(timespec="seconds")
        app.write_json(app.LOG_FILE, [
            {"time": old_time, "event": "status", "message": "expired"},
            {"time": recent_time, "event": "status", "message": "recent"},
        ])
        connection = app.connect_log_database()
        self.addCleanup(connection.close)
        with connection:
            self.assertEqual(app.prune_activity_logs(connection, force=True), 1)
        self.assertEqual([row["message"] for row in app.get_logs()], ["recent"])

    def test_concurrent_log_writes_are_preserved(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda index: app.log_event(f"parallel-{index}"), range(40)))
        messages = {item["message"] for item in app.get_logs()}
        self.assertEqual(len(messages), 40)

    def test_local_video_files_are_indexed_by_number(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        video = root / "IPX-811 1080p x264.mkv"
        video.write_bytes(b"old")
        video.with_suffix(".nfo").write_text("<movie><video><width>1920</width><height>1080</height><codec>AVC</codec></video></movie>", encoding="utf-8")
        (root / "notes.txt").write_text("not a video", encoding="utf-8")
        found = app.scan_local_releases(str(root))
        self.assertEqual(found["IPX-811"][0]["rank"], [1, 0, 1])
        self.assertNotIn("NOTES", found)

    def test_local_video_scan_uses_matching_nfo_for_wash_rank(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        video = root / "IPX-811 1080p x264.mkv"
        video.touch()
        video.with_suffix(".nfo").write_text("<movie><fileinfo><streamdetails><video><width>1920</width><height>1080</height><codec>h264</codec></video></streamdetails></fileinfo></movie>", encoding="utf-8")
        (root / "IPX-811.zh-CN.srt").touch()
        found = app.scan_local_releases(str(root))
        self.assertEqual(found["IPX-811"][0]["rank"], [1, 1, 1])
        self.assertTrue(found["IPX-811"][0]["metadata"]["subtitle_available"])

    def test_cleanup_orphan_sidecars_removes_only_unpaired_nfo_and_subtitles(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        video = root / "SSNI-229-U.ltx.mp4"
        video.touch()
        paired_nfo = video.with_suffix(".nfo")
        paired_subtitle = root / "SSNI-229.zh.srt"
        orphan_nfo = root / "IPX-811.nfo"
        orphan_subtitle = root / "IPX-811.eng.ass"
        for path in (paired_nfo, paired_subtitle, orphan_nfo, orphan_subtitle):
            path.touch()

        removed, removed_dirs = app.cleanup_orphan_sidecars(str(root))

        self.assertCountEqual(removed, [str(orphan_nfo), str(orphan_subtitle)])
        self.assertEqual(removed_dirs, [])
        self.assertTrue(paired_nfo.exists())
        self.assertTrue(paired_subtitle.exists())
        self.assertFalse(orphan_nfo.exists())
        self.assertFalse(orphan_subtitle.exists())

    def test_cleanup_orphan_sidecars_removes_existing_and_new_empty_subfolders(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        orphan_dir = root / "orphan" / "nested"
        orphan_dir.mkdir(parents=True)
        orphan_nfo = orphan_dir / "IPX-811.nfo"
        orphan_subtitle = orphan_dir / "IPX-811.zh.srt"
        orphan_nfo.touch()
        orphan_subtitle.touch()
        empty = root / "empty" / "nested"
        empty.mkdir(parents=True)
        collection = root / "collection"
        (collection / "empty").mkdir(parents=True)
        hidden_dir = root / "hidden-file"
        hidden_dir.mkdir()
        (hidden_dir / ".keep").touch()
        keep_dir = root / "has-video"
        keep_dir.mkdir()
        (keep_dir / "SSNI-229.mp4").touch()
        (keep_dir / "other.txt").touch()

        removed, removed_dirs = app.cleanup_orphan_sidecars(str(root), excluded_dirs=[str(collection)])

        self.assertCountEqual(removed, [str(orphan_nfo), str(orphan_subtitle)])
        self.assertCountEqual(removed_dirs, [str(path) for path in (orphan_dir, orphan_dir.parent, empty, empty.parent)])
        self.assertFalse((root / "orphan").exists())
        self.assertFalse(empty.parent.exists())
        self.assertTrue(root.is_dir())
        self.assertTrue((collection / "empty").is_dir())
        self.assertTrue((hidden_dir / ".keep").is_file())
        self.assertTrue(keep_dir.is_dir())
        self.assertTrue((keep_dir / "SSNI-229.mp4").exists())
        self.assertTrue((keep_dir / "other.txt").exists())

    def test_cleanup_orphan_sidecars_removes_artwork_only_from_orphan_subtrees(self):
        root = Path(app.DATA_ROOT) / "videos"
        orphans = [
            root / "ABC-123" / "poster.JPG",
            root / "DEF-456" / "preview" / "screenshot-1.jpeg",
            root / "DEF-456" / "fanart.webp",
            root / "DEF-456" / "DEF-456.nfo",
            root / "DEF-456" / "DEF-456.zh-HK.srt",
        ]
        retained = [
            root / "poster.jpg",
            root / "GHI-789" / "poster.png",
            root / "GHI-789" / "GHI-789.nfo",
            root / "GHI-789" / "release" / "GHI-789.mp4",
            root / "GHI-789" / "release" / "extra" / "screenshot-1.png",
            root / "JKL-123" / "JKL-123.mkv.!qB",
            root / "JKL-123" / "JKL-123.srt",
            root / "JKL-123" / "poster.jpg",
            root / "notes" / "photo.png",
            root / "notes" / "readme.txt",
            root / "collection" / "ABC-123.srt",
            root / "collection" / "photo.jpg",
        ]
        for path in orphans + retained:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

        removed, _removed_dirs = app.cleanup_orphan_sidecars(str(root), excluded_dirs=[str(root / "collection")])

        self.assertCountEqual(removed, [str(path) for path in orphans])
        self.assertFalse((root / "ABC-123").exists())
        self.assertFalse((root / "DEF-456").exists())
        for path in retained:
            self.assertTrue(path.is_file(), path)

    def test_subscription_scan_cleans_orphan_sidecars_only_when_enabled(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        orphan = root / "IPX-811.nfo"
        orphan.touch()
        poster = root / "IPX-811" / "poster.jpg"
        poster.parent.mkdir()
        poster.touch()
        empty = root / "empty"
        empty.mkdir()
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "cleanup_orphan_sidecars": False}, FakeDownloader(), [])
        self.assertTrue(orphan.exists())
        self.assertTrue(poster.exists())
        self.assertTrue(empty.is_dir())
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "cleanup_orphan_sidecars": True}, FakeDownloader(), [])
        self.assertFalse(orphan.exists())
        self.assertFalse(poster.parent.exists())
        self.assertFalse(empty.exists())
        cleanup_log = next(entry for entry in app.get_logs() if entry["event"] == "orphan_sidecars_cleaned")
        self.assertEqual(cleanup_log["message"], "自动清理：孤立配套文件 2 个，空目录 2 个。")

    def test_local_video_scan_enumerates_nfo_files_once_per_directory(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        for number in (811, 812, 813):
            video = root / f"IPX-{number}.mkv"
            video.touch()
            video.with_suffix(".nfo").write_text("<movie><video><height>2160</height></video></movie>", encoding="utf-8")
        original_glob = Path.glob
        nfo_glob_calls = []

        def tracked_glob(path, pattern):
            if pattern == "*.nfo":
                nfo_glob_calls.append(str(path))
            return original_glob(path, pattern)

        with patch.object(Path, "glob", tracked_glob):
            found = app.scan_local_releases(str(root))
        self.assertEqual(len(found), 3)
        self.assertEqual(nfo_glob_calls, [str(root)])

    def test_local_video_scan_uses_nfo_title_when_filename_has_no_number(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        video = root / "long-title.mkv"
        video.touch()
        video.with_suffix(".nfo").write_text("<movie><title>SSIS-181</title></movie>", encoding="utf-8")
        found = app.scan_local_releases(str(root))
        self.assertEqual(found["SSIS-181"][0]["path"], str(video))

    def test_unrelated_subtitle_does_not_raise_local_video_language_rank(self):
        root = Path(app.DATA_ROOT) / "videos"
        root.mkdir()
        video = root / "IPX-811 1080p x264.mkv"
        video.touch()
        video.with_suffix(".nfo").write_text("<movie><video><width>1920</width><height>1080</height><codec>AVC</codec></video></movie>", encoding="utf-8")
        (root / "IPX-812.srt").touch()
        found = app.scan_local_releases(str(root))
        self.assertEqual(found["IPX-811"][0]["rank"], [1, 0, 1])
        self.assertFalse(found["IPX-811"][0]["metadata"]["subtitle_available"])

    def test_local_video_scan_reports_inaccessible_or_missing_directory(self):
        with self.assertRaisesRegex(app.AppError, "目录不存在或应用用户无法访问"):
            app.scan_local_releases(str(Path(app.DATA_ROOT) / "missing-directory"))


class DownloaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.enterContext(patch.object(app, "DATA_ROOT", root))
        self.enterContext(patch.object(app, "LOCAL_VIDEO_DATABASE", root / "local-videos.sqlite3"))

    def test_qbittorrent_backfill_queries_torrent_files_properties_and_trackers(self):
        downloader = app.Downloader({"type": "qbittorrent", "url": "http://qb", "username": "user", "password": "pass"})
        downloader.cookies["SID"] = "session"
        responses = {
            "/api/v2/torrents/files?hash=abc": [{"name": "SSNI-618.mkv"}],
            "/api/v2/torrents/properties?hash=abc": {"comment": "1294522"},
            "/api/v2/torrents/trackers?hash=abc": [{"url": "https://tracker.m-team.cc/announce"}],
        }
        requested = []

        def fake_json(path, **kwargs):
            requested.append((path, kwargs.get("headers")))
            return responses[path], None

        with patch.object(downloader, "_json", side_effect=fake_json):
            files = downloader.list_task_files("ABC")
            metadata = downloader.task_mteam_metadata("ABC")
        self.assertEqual(files, [{"name": "SSNI-618.mkv"}])
        self.assertEqual(metadata, (responses["/api/v2/torrents/properties?hash=abc"], responses["/api/v2/torrents/trackers?hash=abc"]))
        self.assertEqual([path for path, _headers in requested], list(responses))
        self.assertTrue(all(headers == {"Cookie": "SID=session"} for _path, headers in requested))

    def test_downloader_response_body_reads_incrementally(self):
        class ChunkedResponse:
            def __init__(self):
                self.parts = [b"{\"state\":", b"\"downloading\"}", b""]
                self.read_sizes = []

            def read1(self, size):
                self.read_sizes.append(size)
                return self.parts.pop(0)

            def read(self, _size):
                raise AssertionError("bulk reads can wait for the full requested size")

        response = ChunkedResponse()
        self.assertEqual(app.read_response_body(response, 1024), b'{"state":"downloading"}')
        self.assertTrue(response.read_sizes)
        self.assertLessEqual(max(response.read_sizes), 64 * 1024)

    def test_poll_downloader_records_queries_only_tracked_active_hashes(self):
        class FilteredDownloader:
            def __init__(self):
                self.requested = None
                self.progress = []
                self._progress = lambda message, event: self.progress.append((message, event))

            def list_tasks(self, hashes=None):
                self.requested = set(hashes or ())
                return {"activehash": {"progress": .5, "complete": False}}

        downloader = FilteredDownloader()
        records = {
            "IPX-811": {"current": {"hash": "activehash", "state": "downloading"}},
            "IPX-812": {"current": {"hash": "donehash", "state": "completed"}},
            "IPX-813": {"last_error": "previous failure"},
        }
        app.poll_downloader_records(downloader, records, [])
        self.assertEqual(downloader.requested, {"activehash", "donehash"})
        self.assertEqual(downloader.progress, [("正在处理下载任务状态（2 个任务）。", "task_status_started")])

    def test_qbittorrent_task_lookup_filters_to_requested_hashes(self):
        info_hash = "a" * 40
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if "/torrents/info?" in path:
                return FakeResponse(json.dumps([{"hash": info_hash, "progress": .5, "state": "downloading"}]).encode())
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            tasks = client.list_tasks([info_hash])
        request = next(item for item in calls if "/torrents/info?" in item.full_url)
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query), {"hashes": [info_hash]})
        self.assertIn(info_hash, tasks)

    def test_path_mappings_validate_and_use_longest_prefix(self):
        mappings = app.normalize_path_mappings([
            {"local": "/vol2/1000/media", "remote": "/media"},
            {"local": "/vol2/1000/media/adult", "remote": "/adult"},
            {"local": "", "remote": ""},
        ])
        self.assertEqual(app.map_path_prefix("/vol2/1000/media/adult/女优", mappings, "local", "remote"), "/adult/女优")
        self.assertEqual(app.map_path_prefix("/vol2/1000/media2/file", mappings, "local", "remote"), "/vol2/1000/media2/file")
        self.assertEqual(app.map_path_prefix("/adult/女优/file", mappings, "remote", "local"), "/vol2/1000/media/adult/女优/file")
        with self.assertRaisesRegex(app.AppError, "必须填写"):
            app.normalize_path_mappings([{"local": "/vol2/media", "remote": ""}])

    def test_qbittorrent_maps_add_and_task_paths(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                return FakeResponse(b"Ok.")
            if "/torrents/files?" in path:
                return FakeResponse(json.dumps([
                    {"index": 0, "name": "demo.mkv"},
                    {"index": 1, "name": "demo.srt"},
                ]).encode())
            if path.endswith("/torrents/filePrio") or path.endswith("/torrents/start"):
                return FakeResponse(b"")
            if "/torrents/info" in path:
                return FakeResponse(json.dumps([{"hash": info_hash, "name": "demo", "progress": .4, "state": "downloading", "save_path": "/media/adult", "content_path": "/media/adult/demo.mkv"}]).encode())
            raise AssertionError(path)

        config = {"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p", "path_mappings": [{"local": "/vol2/1000/media", "remote": "/media"}]}
        client = app.Downloader(config)
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            client.add(raw_torrent, "demo", "/vol2/1000/media/adult")
            task = client.list_tasks()[info_hash]
        add_request = next(item for item in calls if item.full_url.endswith("/torrents/add"))
        self.assertIn(b"/media/adult", add_request.data)
        self.assertIn(b'name="paused"\r\n\r\ntrue\r\n', add_request.data)
        priority_request = next(item for item in calls if item.full_url.endswith("/torrents/filePrio"))
        self.assertIn(b"id=1", priority_request.data)
        self.assertIn(b"priority=0", priority_request.data)
        self.assertLess(calls.index(priority_request), next(index for index, item in enumerate(calls) if item.full_url.endswith("/torrents/start")))
        self.assertEqual(task["save_path"], "/vol2/1000/media/adult")
        self.assertEqual(task["content_path"], "/vol2/1000/media/adult/demo.mkv")

    def test_qbittorrent_does_not_start_a_new_task_without_video_files(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                return FakeResponse(b"Ok.")
            if "/torrents/files?" in path:
                return FakeResponse(json.dumps([{"index": 0, "name": "demo.srt"}]).encode())
            if path.endswith("/torrents/delete"):
                return FakeResponse(b"")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            with self.assertRaisesRegex(app.AppError, "没有可识别的视频文件"):
                client.add(raw_torrent, "demo", "/video")
        add_request = next(item for item in calls if item.full_url.endswith("/torrents/add"))
        delete_request = next(item for item in calls if item.full_url.endswith("/torrents/delete"))
        self.assertIn(b'name="paused"\r\n\r\ntrue\r\n', add_request.data)
        self.assertIn(b"deleteFiles=false", delete_request.data)
        self.assertFalse(any(item.full_url.endswith("/torrents/start") for item in calls))
        self.assertFalse(any(item.full_url.endswith("/torrents/resume") for item in calls))

    def test_qbittorrent_login_add_list_and_remove(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc; HttpOnly"})
            if path.endswith("/app/version"):
                return FakeResponse(b"v4")
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                return FakeResponse(b"Ok.")
            if "/torrents/files?" in path:
                return FakeResponse(json.dumps([{"index": 0, "name": "demo.mp4"}]).encode())
            if path.endswith("/torrents/start"):
                return FakeResponse(b"")
            if "/torrents/info" in path:
                return FakeResponse(json.dumps([{"hash": info_hash, "name": "demo", "progress": 1, "state": "uploading", "save_path": "/video", "tags": "AV订阅-馒头", "category": "AV订阅"}]).encode())
            if path.endswith("/torrents/delete"):
                return FakeResponse(b"")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            self.assertEqual(client.test(), "qBittorrent 连接成功。")
            self.assertEqual(client.add(raw_torrent, "demo", "/video"), info_hash)
            task = client.list_tasks()[info_hash]
            self.assertTrue(task["complete"])
            self.assertEqual(task["tags"], "AV订阅-馒头")
            client.remove(info_hash, True)
        add_request = next(item for item in calls if item.full_url.endswith("/torrents/add"))
        self.assertIn(b"savepath", add_request.data)
        self.assertIn(b"/video", add_request.data)
        self.assertIn('name="tags"\r\n\r\nAV订阅-馒头\r\n'.encode("utf-8"), add_request.data)
        self.assertIn('name="category"\r\n\r\nAV订阅\r\n'.encode("utf-8"), add_request.data)
        delete_request = next(item for item in calls if item.full_url.endswith("/torrents/delete"))
        self.assertIn(b"deleteFiles=true", delete_request.data)
        self.assertEqual(sum(item.full_url.endswith("/auth/login") for item in calls), 1)

    def test_qb_subscription_task_classification_migrates_only_owned_or_tagged_tasks_once(self):
        subscription = {"id": "sub1", "performer": "Actress", "download_dir": "/video/Actress"}

        class MigrationDownloader:
            config = {"type": "qbittorrent", "username": "user"}
            base = "http://nas:8080"

            def __init__(self):
                self.tasks = {
                    "recorded": {"name": "IPX-001", "save_path": "/video/Actress/IPX-001", "tags": "other", "category": ""},
                    "legacy": {"name": "IPX-002", "save_path": "/video/Actress", "tags": "", "category": ""},
                    "tagged": {"name": "OTHER-003", "save_path": "/unrelated", "tags": "AV订阅-馒头", "category": ""},
                    "unrelated": {"name": "OTHER-004", "save_path": "/unrelated", "tags": "", "category": "manual"},
                }
                self.category_checks = self.list_calls = 0
                self.tag_calls, self.category_calls = [], []

            def ensure_subscription_category(self):
                self.category_checks += 1

            def list_tasks(self):
                self.list_calls += 1
                return self.tasks

            def add_task_tags(self, hashes, tags):
                self.tag_calls.append((hashes, tags))

            def set_task_category(self, hashes, category):
                self.category_calls.append((hashes, category))

        downloader = MigrationDownloader()
        records = {"sub1": {"IPX-001": {"current": {"hash": "recorded"}}}}
        with patch.object(app, "list_subscriptions", return_value=[subscription]):
            result = app.migrate_qb_subscription_task_classification(downloader, records, [subscription])
            repeated = app.migrate_qb_subscription_task_classification(downloader, records, [subscription])

        self.assertEqual(result, {"already_migrated": False, "tasks": 3, "tagged": 2, "categorized": 3})
        self.assertTrue(repeated["already_migrated"])
        self.assertEqual(downloader.list_calls, 1)
        self.assertEqual(downloader.tag_calls, [(["legacy", "recorded"], [app.QB_SUBSCRIPTION_TAG])])
        self.assertEqual(downloader.category_calls, [(["legacy", "recorded", "tagged"], app.QB_SUBSCRIPTION_CATEGORY)])

    def test_local_video_index_stores_torrent_hash_and_task_lookup_prefers_it(self):
        video_path = str(Path(app.DATA_ROOT) / "IPX-001.mp4")
        app.sync_video_database("sub1", [{
            "code": "IPX-001", "rank": [1, 2, 1], "rank_source": "M-Team",
            "rank_title": "IPX-001", "updated_at": "now",
            "files": [{
                "path": video_path, "name": "IPX-001.mp4", "size": 123, "mtime_ns": 456,
                "mteam_id": "1234567", "torrent_hash": "a" * 40, "rank": [1, 2, 1],
                "rank_source": "M-Team", "rank_title": "IPX-001", "subtitle": "", "cover_url": "",
            }],
        }], {"sub1"})
        tasks = {
            "a" * 40: {"name": "correct seed"},
            "b" * 40: {"name": "different seed"},
        }

        class PathLookup:
            def list_task_files(self, _info_hash):
                raise AssertionError("hash-bound lookup must not fall back to file path matching")

        self.assertEqual(app.local_video_torrent_hashes(video_path), ["a" * 40])
        self.assertEqual(app.local_task_for_video(video_path, tasks, PathLookup()), [("a" * 40, tasks["a" * 40])])
        self.assertEqual(app.local_task_for_video(video_path, {"b" * 40: tasks["b" * 40]}, PathLookup()), [])

    def test_path_fallback_saves_hash_when_legacy_video_row_has_none(self):
        video_path = str(Path(app.DATA_ROOT) / "Actress" / "IPX-003" / "IPX-003.mp4")
        app.sync_video_database("sub1", [{
            "code": "IPX-003", "rank": [1, 2, 1], "rank_source": "M-Team",
            "rank_title": "IPX-003", "updated_at": "now",
            "files": [{
                "path": video_path, "name": "IPX-003.mp4", "size": 123, "mtime_ns": 456,
                "rank": [1, 2, 1], "rank_source": "M-Team", "rank_title": "IPX-003",
            }],
        }], {"sub1"})
        info_hash = "d" * 40

        class PathLookup:
            def list_task_files(self, _info_hash):
                return [{"name": "IPX-003.mp4"}]

        tasks = {info_hash: {
            "name": "IPX-003", "save_path": str(Path(video_path).parent),
            "content_path": "", "state": "uploading", "complete": True,
        }}
        self.assertEqual(app.local_video_torrent_hashes(video_path), [])
        self.assertEqual(app.local_task_for_video(video_path, tasks, PathLookup()), [(info_hash, tasks[info_hash])])
        self.assertEqual(app.local_video_torrent_hashes(video_path), [info_hash])

    def test_existing_video_index_backfills_torrent_hash_from_per_file_records_once(self):
        video_path = str(Path(app.DATA_ROOT) / "legacy.mp4")
        connection = app.connect_video_database()
        try:
            with connection:
                connection.execute(
                    "INSERT INTO local_videos(subscription_id,code,rank_json,rank_source,rank_title,updated_at) VALUES(?,?,?,?,?,?)",
                    ("sub1", "IPX-002", "[1,2,1]", "M-Team", "IPX-002", "now"),
                )
                connection.execute(
                    """INSERT INTO local_video_files(subscription_id,code,path,name,size,mtime_ns,torrent_hash)
                       VALUES(?,?,?,?,?,?,?)""",
                    ("sub1", "IPX-002", video_path, "legacy.mp4", 123, 456, ""),
                )
                connection.execute("PRAGMA user_version=2")
        finally:
            connection.close()
        app.write_json(app.RECORDS_FILE, {
            "sub1": {"IPX-002": {"local_files": {video_path: {"id": "1234567", "torrent_hash": "c" * 40}}}},
        })

        connection = app.connect_video_database()
        try:
            row = connection.execute(
                "SELECT torrent_hash FROM local_video_files WHERE subscription_id=? AND code=? AND path=?",
                ("sub1", "IPX-002", video_path),
            ).fetchone()
            self.assertEqual(row[0], "c" * 40)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
        finally:
            connection.close()

    def test_qbittorrent_sid_is_shared_between_clients_and_isolated_by_credentials_and_url(self):
        config = {"url": "http://nas:8080", "username": "u", "password": "p"}
        logins = []

        def fake_open(request, timeout=30):
            if request.full_url.endswith("/auth/login"):
                logins.append(request.full_url)
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=shared; HttpOnly"})
            self.assertEqual(request.get_header("Cookie"), "SID=shared")
            return FakeResponse(b"v5.0")

        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            app.Downloader(config).test()
            second = app.Downloader(dict(config))
            second.test()
            self.assertEqual(len(logins), 1)
            app.Downloader({**config, "password": "new-password"}).test()
            app.Downloader({**config, "url": "http://other:8080"}).test()
            app.Downloader({**config, "username": "other"}).test()
        self.assertEqual(len(logins), 4)
        session = json.loads(second._session_file.read_text(encoding="utf-8"))
        self.assertEqual(session, {"sid": "shared"})

    def test_qbittorrent_expired_sid_reauthenticates_once_and_preserves_post_body(self):
        for status in (401, 403):
            with self.subTest(status=status):
                config = {"url": f"http://nas:{status}", "username": "u", "password": "p"}
                client = app.Downloader(config)
                app.write_json(client._session_file, {"sid": "expired"})
                logins = []
                requests = []

                def fake_open(request, timeout=30):
                    if request.full_url.endswith("/auth/login"):
                        logins.append(request)
                        return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=renewed"})
                    requests.append(request)
                    if request.get_header("Cookie") == "SID=expired":
                        raise urllib.error.HTTPError(request.full_url, status, "expired", Message(), io.BytesIO())
                    self.assertEqual(request.get_header("Cookie"), "SID=renewed")
                    return FakeResponse()

                with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
                    client.remove("abc", True)
                self.assertEqual(len(logins), 1)
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0].data, requests[1].data)
                self.assertEqual(requests[1].get_method(), "POST")
                self.assertIn(b"deleteFiles=true", requests[1].data)

    def test_qbittorrent_auth_failure_does_not_retry_forever(self):
        client = app.Downloader({"url": "http://nas:8080"})
        app.write_json(client._session_file, {"sid": "expired"})
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            if request.full_url.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=also-rejected"})
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", Message(), io.BytesIO())

        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            with self.assertRaisesRegex(app.AppError, "认证失败"):
                client.test()
        self.assertEqual(len(calls), 3)

    def test_qbittorrent_reuses_sid_already_renewed_by_another_client(self):
        client = app.Downloader({"url": "http://nas:8080"})
        client.cookies["SID"] = "expired"
        app.write_json(client._session_file, {"sid": "renewed-by-other-client"})
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            if request.get_header("Cookie") == "SID=expired":
                raise urllib.error.HTTPError(request.full_url, 403, "expired", Message(), io.BytesIO())
            self.assertEqual(request.get_header("Cookie"), "SID=renewed-by-other-client")
            return FakeResponse(b"v5")

        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            client.test()
        self.assertEqual(len(calls), 2)
        self.assertFalse(any(item.full_url.endswith("/auth/login") for item in calls))

    def test_qbittorrent_duplicate_is_tracked_without_claiming_task_ownership(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)
        calls = []
        progress = []

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                return FakeResponse(b"Fails.")
            if "/torrents/info" in path:
                return FakeResponse(json.dumps([{"hash": info_hash, "progress": 1, "state": "uploading", "save_path": "/downloads", "content_path": "/downloads/demo.mkv"}]).encode())
            if path.endswith("/torrents/setLocation") or path.endswith("/torrents/recheck"):
                return FakeResponse(b"")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        client.progress_callback = lambda message, event: progress.append((message, event))
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            result = client.add(raw_torrent, "demo", "/other")
        self.assertEqual(result["hash"], info_hash)
        self.assertFalse(result["owned"])
        self.assertEqual(result["existing_task"]["content_path"], "/downloads/demo.mkv")
        self.assertTrue(result["recheck_requested"])
        info_request = next(item for item in calls if item.full_url.endswith("/torrents/info?hashes=" + info_hash))
        self.assertIsNotNone(info_request)
        self.assertFalse(any("已存在相同种子" in message for message, _event in progress))
        self.assertTrue(any(item.full_url.endswith("/torrents/recheck") for item in calls))

    def test_qbittorrent_http_409_tracks_matching_existing_task(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)

        def fake_open(request, timeout=30):
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                raise urllib.error.HTTPError(request.full_url, 409, "Conflict", Message(), io.BytesIO(b"Torrent already exists"))
            if "/torrents/info" in path:
                return FakeResponse(json.dumps([{"hash": info_hash, "progress": 0.5, "state": "downloading"}]).encode())
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            result = client.add(raw_torrent, "demo", "/video")
        self.assertEqual(result["hash"], info_hash)
        self.assertFalse(result["owned"])
        self.assertEqual(result["existing_task"]["state"], "downloading")

    def test_existing_duplicate_outside_subscription_directory_is_moved_and_rechecked(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                raise urllib.error.HTTPError(request.full_url, 409, "Conflict", Message(), io.BytesIO(b"Torrent already exists"))
            if "/torrents/info" in path:
                return FakeResponse(json.dumps([{"hash": info_hash, "progress": 1, "state": "queuedUP",
                    "save_path": "/downloads/old", "content_path": "/downloads/old/demo.mp4"}]).encode())
            if path.endswith("/torrents/setLocation") or path.endswith("/torrents/recheck"):
                return FakeResponse(b"")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p",
            "path_mappings": [{"local": "/volume/performer", "remote": "/downloads/new"}]})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            result = client.add(raw_torrent, "demo", "/volume/performer")
        self.assertTrue(result["recheck_requested"])
        self.assertEqual(result["recheck_location"], "/downloads/new")
        set_location = next(call for call in calls if call.full_url.endswith("/torrents/setLocation"))
        self.assertIn(b"location=%2Fdownloads%2Fnew", set_location.data)
        self.assertTrue(any(call.full_url.endswith("/torrents/recheck") for call in calls))

    def test_existing_duplicate_requires_exact_save_path_even_if_content_path_is_under_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "subscription"
            target.mkdir()
            content = target / "ABP-933.mp4"
            content.write_bytes(b"video")
            client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080"})
            with patch.object(client, "recheck", return_value="/downloads/subscription") as recheck:
                result = client._track_existing_qb_task("a" * 40, {
                    "state": "queuedUP", "complete": True,
                    "save_path": "/downloads", "content_path": str(content),
                }, str(target))
            recheck.assert_called_once_with("a" * 40, str(target))
            self.assertTrue(result["recheck_requested"])
            self.assertEqual(result["recheck_location"], "/downloads/subscription")

    def test_existing_duplicate_with_mapped_save_path_is_not_rechecked(self):
        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080",
            "path_mappings": [{"local": "/volume", "remote": "/downloads"}]})
        with patch.object(client, "recheck") as recheck:
            result = client._track_existing_qb_task("a" * 40, {
                "state": "uploading", "complete": True,
                "save_path": "/downloads/subscription", "content_path": "",
            }, "/volume/subscription")
        recheck.assert_not_called()
        self.assertFalse(result["recheck_requested"])

    def test_qbittorrent_checking_state_is_not_reported_as_complete_at_full_progress(self):
        info_hash = "a" * 40
        def fake_open(request, timeout=30):
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            return FakeResponse(json.dumps([{"hash": info_hash, "progress": 1, "state": "checkingDL"}]).encode())
        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            self.assertFalse(client.list_tasks([info_hash])[info_hash]["complete"])

    def test_qbittorrent_recheck_requests_only_the_missing_task_hash(self):
        calls = []
        info_hash = "a" * 40

        def fake_open(request, timeout=30):
            calls.append(request)
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/setLocation") or path.endswith("/torrents/recheck"):
                return FakeResponse(b"")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p", "path_mappings": [{"local": "/vol2/media", "remote": "/downloads"}]})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            location = client.recheck(info_hash, "/vol2/media/Actress")
        self.assertEqual(location, "/downloads/Actress")
        location_request = next(item for item in calls if item.full_url.endswith("/torrents/setLocation"))
        location_fields = urllib.parse.parse_qs(location_request.data.decode())
        self.assertEqual(location_fields["hashes"], [info_hash])
        self.assertEqual(location_fields["location"], ["/downloads/Actress"])
        request = next(item for item in calls if item.full_url.endswith("/torrents/recheck"))
        self.assertIn(("hashes=" + info_hash).encode(), request.data)
        self.assertLess(calls.index(location_request), calls.index(request))

    def test_qbittorrent_missing_data_does_not_restart_a_paused_task(self):
        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080"})
        with patch.object(client, "recheck") as recheck:
            result = client._track_existing_qb_task("a" * 40, {"state": "pausedDL", "content_path": "/missing/video.mkv"})
        recheck.assert_not_called()
        self.assertTrue(result["recheck_skipped_paused"])

    def test_qbittorrent_http_409_reports_response_when_hash_is_absent(self):
        raw_torrent = torrent_bytes()

        def fake_open(request, timeout=30):
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                raise urllib.error.HTTPError(request.full_url, 409, "Conflict", Message(), io.BytesIO(b"save path is invalid"))
            if "/torrents/info" in path:
                return FakeResponse(b"[]")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            with self.assertRaisesRegex(app.AppError, "HTTP 409.*save path is invalid"):
                client.add(raw_torrent, "demo", "/video")

    def test_qbittorrent_add_accepts_success_json_response(self):
        raw_torrent = torrent_bytes()
        info_hash = app.torrent_info_hash(raw_torrent)

        def fake_open(request, timeout=30):
            path = request.full_url.split("nas:8080", 1)[-1]
            if path.endswith("/auth/login"):
                return FakeResponse(b"Ok.", headers={"Set-Cookie": "SID=abc; HttpOnly"})
            if path.endswith("/torrents/categories"):
                return FakeResponse(json.dumps({"AV订阅": {"name": "AV订阅"}}).encode())
            if path.endswith("/torrents/add"):
                result = {"added_torrent_ids": [info_hash], "failure_count": 0, "pending_count": 0, "success_count": 1}
                return FakeResponse(json.dumps(result).encode())
            if "/torrents/files?" in path:
                return FakeResponse(json.dumps([{"index": 0, "name": "demo.mp4"}]).encode())
            if path.endswith("/torrents/start"):
                return FakeResponse(b"")
            raise AssertionError(path)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            self.assertEqual(client.add(raw_torrent, "demo", "/video"), info_hash)

    def test_qbittorrent_login_distinguishes_rejected_credentials_from_html_route(self):
        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8080", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", return_value=FakeResponse(b"Fails.")):
            with self.assertRaisesRegex(app.AppError, "Web API 已拒绝登录"):
                client._qb_login()
        with patch.object(app.urllib.request, "urlopen", return_value=FakeResponse(b"<!doctype html><html>login</html>", headers={"Content-Type": "text/html"})):
            with self.assertRaisesRegex(app.AppError, "返回了网页"):
                client._qb_login()

    def test_qbittorrent_accepts_204_login_when_session_cookie_is_present(self):
        calls = []

        def fake_open(request, timeout=30):
            calls.append(request)
            if request.full_url.endswith("/api/v2/auth/login"):
                return FakeResponse(b"", status=204, headers={"Set-Cookie": "SID=session-cookie; HttpOnly"})
            if request.full_url.endswith("/api/v2/app/version"):
                self.assertIn("SID=session-cookie", request.get_header("Cookie"))
                return FakeResponse(b"v5.3.0")
            raise AssertionError(request.full_url)

        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8085", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", side_effect=fake_open):
            self.assertEqual(client.test(), "qBittorrent 连接成功。")
        self.assertEqual(len(calls), 2)

    def test_qbittorrent_rejects_204_login_without_session_cookie(self):
        client = app.Downloader({"type": "qbittorrent", "url": "http://nas:8085", "username": "u", "password": "p"})
        with patch.object(app.urllib.request, "urlopen", return_value=FakeResponse(b"", status=204)):
            with self.assertRaisesRegex(app.AppError, "没有会话 Cookie"):
                client._qb_login()

class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.directory = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.enterContext(patch.object(app, "LOCAL_VIDEO_DATABASE", __import__("pathlib").Path(self.directory.name) / "local-videos.sqlite3"))
        self.enterContext(patch.object(app, "LOG_DATABASE_FILE", __import__("pathlib").Path(self.directory.name) / "activity-log.sqlite3"))
        for name in ("DATA_ROOT", "SETTINGS_FILE", "SUBSCRIPTIONS_FILE", "RECORDS_FILE", "STATUS_FILE", "SCHEDULE_FILE", "BACKFILL_STATUS_FILE", "BACKFILL_STATUS_LOCK_FILE", "LOG_FILE", "LOG_LOCK_FILE", "REQUEST_FILE", "LOCK_FILE", "DISABLED_FILE", "MTEAM_LIMIT_FILE", "CHECK_STOP_FILE", "MTEAM_REQUEST_STATE_FILE", "MTEAM_REQUEST_LOCK_FILE"):
            self.enterContext(patch.object(app, name, __import__("pathlib").Path(self.directory.name) / (name.lower() + ".json")))
        self.enterContext(patch.object(app, "mteam_detail", return_value={"performer": "三上悠亚 Actress"}))

    def test_uncensored_filter_uses_or_keywords_and_and_terms_across_summary_and_detail(self):
        offers = [
            {"id": "1", "code": "IPX-101", "small_descr": "Jasna 高清", "labels_new": ["AI破解"]},
            {"id": "2", "code": "IPX-102", "small_descr": "LTX 模型破解", "labels_new": ["AI破解"]},
            {"id": "3", "code": "IPX-103", "small_descr": "Jasna", "labels_new": ["AI破解"]},
            {"id": "4", "code": "IPX-104", "small_descr": "LTX", "labels_new": ["中字"]},
            {"id": "5", "code": "IPX-105", "small_descr": "普通内容", "labels_new": ["AI破解"]},
        ]
        def detail(identifier, *_):
            return {
                "1": {"descr": "采用 LTX 处理"},
                "3": {"descr": "通过 Jasna + LTX 模型"},
                "5": {"descr": "没有相关标识"},
            }[identifier]
        with patch.object(app, "mteam_detail", side_effect=detail) as request:
            matched = app.filter_uncensored_release_candidates(
                offers, ["Jasna LTX", "LTX 模型"], "token",
            )
        self.assertEqual([item["id"] for item in matched], ["1", "2", "3"])
        self.assertEqual([call.args[0] for call in request.call_args_list], ["1", "3", "5"])
        self.assertIn("_mteam_detail", matched[0])

    def test_uncensored_filter_rejects_detail_failure_and_requires_ai_label(self):
        offers = [
            {"id": "1", "code": "IPX-201", "small_descr": "", "labels_new": ["AI破解"]},
            {"id": "2", "code": "IPX-202", "small_descr": "LTX", "labels_new": ["中字"]},
        ]
        with patch.object(app, "mteam_detail", side_effect=app.AppError("detail unavailable")) as request:
            matched = app.filter_uncensored_release_candidates(offers, ["LTX"], "token")
        self.assertEqual(matched, [])
        request.assert_called_once_with("1", "token")

    def test_subscription_search_requests_ai_crack_filter_for_each_keyword_when_enabled(self):
        for flags, expected in (({}, True), ({"uncensored_only": True}, True), ({"uncensored_only": False}, False)):
            with self.subTest(flags=flags), patch.object(app, "mteam_json", return_value={"data": []}) as request:
                subscription = {
                    "id": "sub", "performer": "Actress", "download_dir": self.directory.name,
                    "search_keywords": ["Current name", "Previous name"], **flags,
                }
                app.process_subscription(subscription, {}, {"mteam_token": "token"}, FakeDownloader(), [])
                self.assertEqual([entry.args[0] for entry in request.call_args_list], ["/torrent/search"] * 2)
                payloads = [entry.args[2] for entry in request.call_args_list]
                self.assertEqual([payload["keyword"] for payload in payloads], subscription["search_keywords"])
                for payload in payloads:
                    if expected:
                        self.assertEqual(payload["labelsNew"], ["AI破解"])
                    else:
                        self.assertNotIn("labelsNew", payload)

    def test_uncensored_only_subscription_filters_before_selection_download_and_wash(self):
        offers = [
            {"id": "bad", "code": "IPX-301", "title": "IPX-301 4K x265", "rank": [2, 2, 2],
             "metadata_complete": True, "labels_new": ["AI破解"], "small_descr": "not matching"},
            {"id": "good", "code": "IPX-301", "title": "IPX-301 1080p 中文 x264", "rank": [1, 2, 1],
             "metadata_complete": True, "labels_new": ["AI破解"], "small_descr": "LTX 模型破解"},
        ]
        subscription = {
            "id": "sub", "performer": "Actress", "download_dir": self.directory.name,
            "wash_enabled": True, "exclude_non_chinese": False, "uncensored_only": True,
        }
        with patch.object(app, "mteam_search", return_value=offers), \
             patch.object(app, "mteam_detail", return_value={"performer": "Actress", "descr": "unrelated"}) as detail, \
             patch.object(app, "fetch_torrent", return_value=torrent_bytes()) as fetch, \
             patch.object(app, "scan_local_releases", return_value={}):
            downloader, records = FakeDownloader(), {}
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual([call.args[0] for call in detail.call_args_list], ["bad", "good"])
        fetch.assert_called_once_with("good", "token")
        self.assertEqual(records["sub"]["IPX-301"]["current"]["id"], "good")

    def test_disabling_uncensored_only_keeps_unmatched_search_candidates(self):
        candidate = {
            "id": "plain", "code": "IPX-302", "title": "IPX-302",
            "rank": [1, 0, 1], "metadata_complete": True,
            "labels_new": [], "small_descr": "plain release",
        }
        with patch.object(app, "mteam_search", return_value=[candidate]), \
             patch.object(app, "mteam_detail", return_value={"performer": "Actress"}) as detail, \
             patch.object(app, "fetch_torrent", return_value=torrent_bytes()) as fetch, \
             patch.object(app, "scan_local_releases", return_value={}):
            records, downloader = {}, FakeDownloader()
            app.process_subscription({
                "id": "sub", "performer": "Actress", "download_dir": self.directory.name,
                "exclude_non_chinese": False, "uncensored_only": False,
            }, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual([call.args[0] for call in detail.call_args_list], ["plain"])
        fetch.assert_called_once_with("plain", "token")

    def test_vr_filter_excludes_search_candidates_before_detail_and_version_selection(self):
        base = {"resolution": "1080p", "videoCodec": "x264", "hasChineseSubtitle": True,
                "labelsNew": ["AI破解"], "smallDescr": "LTX"}
        offers = [
            {**base, "id": "101", "name": "abvr-123"},
            {**base, "id": "102", "name": "【vr】 ABC-123", "resolution": "4K", "smallDescr": ""},
            {**base, "id": "103", "name": "ABC-123 VR"},
        ]
        subscription = {"id": "sub", "performer": "Actress", "download_dir": self.directory.name,
                        "wash_enabled": True, "exclude_non_chinese": False, "uncensored_only": True}
        for blocked, expected_ids in ((True, ["103"]), (False, ["101", "102"])):
            with self.subTest(blocked=blocked), \
                 patch.object(app, "mteam_json", return_value={"data": offers}), \
                 patch.object(app, "mteam_detail", return_value={"performer": "Actress", "descr": "LTX"}) as detail, \
                 patch.object(app, "fetch_torrent", return_value=torrent_bytes()) as fetch, \
                 patch.object(app, "scan_local_releases", return_value={}):
                app.process_subscription(subscription, {}, {"mteam_token": "token", "block_vr_videos": blocked},
                                         FakeDownloader(), [])
                self.assertEqual([call.args[0] for call in fetch.call_args_list], expected_ids)
                if blocked:
                    detail.assert_called_once_with("103", "token")

    def test_4k_filter_applies_before_language_priority_to_download_and_upgrade(self):
        offers = [
            {"id": "101", "name": "ABC-123 1080p", "resolution": "1080p", "videoCodec": "x264",
             "labelsNew": ["中字"]},
            {"id": "102", "name": "ABC-123", "videoCodec": "x264", "hasChineseSubtitle": True},
        ]
        details = {
            "101": {"performer": "Actress", "resolution": "1080p", "labelsNew": ["中字"]},
            "102": {"performer": "Actress", "resolution": "2160p", "hasChineseSubtitle": True, "videoCodec": "x264"},
        }
        subscription = {"id": "sub", "performer": "Actress", "download_dir": self.directory.name,
                        "wash_enabled": True, "uncensored_only": False}
        for existing in (False, True):
            for only_4k in (False, True):
                with self.subTest(existing=existing, only_4k=only_4k), \
                     patch.object(app, "mteam_json", return_value={"data": offers}), \
                     patch.object(app, "mteam_detail", side_effect=lambda identifier, token: details[identifier]) as detail, \
                     patch.object(app, "fetch_torrent", return_value=torrent_bytes()) as fetch, \
                     patch.object(app, "scan_local_releases", return_value={}):
                    items = {"ABC-123": {"code": "ABC-123", "current": {
                        "id": "100", "rank": [1, 0, 1], "hash": "oldhash", "state": "completed",
                    }}} if existing else {}
                    app.process_subscription({**subscription, "only_4k": only_4k}, {"sub": items},
                                             {"mteam_token": "token"}, FakeDownloader(), [])
                    expected_id = "102" if only_4k else "101"
                    fetch.assert_called_once_with(expected_id, "token")
                    self.assertEqual(items["ABC-123"]["pending" if existing else "current"]["id"], expected_id)
                    if only_4k:
                        detail.assert_called_once_with("102", "token")

    def test_4k_filter_rejects_hd_or_conflicting_detail_before_torrent_download(self):
        subscription = {"id": "sub", "performer": "Actress", "download_dir": self.directory.name,
                        "only_4k": True, "uncensored_only": False}
        for resolution in ("1080p", "4K"):
            offer = {"id": "101", "name": "ABC-123", "resolution": resolution,
                     "videoCodec": "x264", "hasChineseSubtitle": True}
            with self.subTest(resolution=resolution), \
                 patch.object(app, "mteam_json", return_value={"data": [offer]}), \
                 patch.object(app, "mteam_detail", return_value={"performer": "Actress", "resolution": "1080p"}) as detail, \
                 patch.object(app, "fetch_torrent") as fetch:
                results = []
                app.process_subscription(subscription, {}, {"mteam_token": "token"}, FakeDownloader(), results)
                fetch.assert_not_called()
                if resolution == "1080p":
                    detail.assert_not_called()
                else:
                    self.assertEqual(results[0]["state"], "skipped")
                    self.assertIn("未确认是 4K", results[0]["message"])

    def test_scrape_only_skips_subscription_search_and_updates_bound_local_metadata(self):
        root = Path(self.directory.name) / "scrape-only"
        root.mkdir()
        video = root / "ABC-123 1080p x264.mp4"
        video.touch()
        unbound_video = root / "DEF-234 4K x265.mp4"
        unbound_video.touch()
        subscription = {
            "id": "sub", "performer": "Actress", "download_dir": str(root),
            "skip_new_downloads": True, "wash_enabled": True,
        }
        records = {"sub": {"ABC-123": {"code": "ABC-123", "local_files": {str(video): {"id": "10001"}}}}}
        downloader, results = FakeDownloader(), []
        with patch.object(app, "mteam_search") as search, \
             patch.object(app, "mteam_detail", return_value={
                 "performer": "Actress", "resolution": "1080p", "videoCodec": "x264",
                 "hasChineseSubtitle": False, "smallDescr": "本地版本资料",
             }) as detail, \
             patch.object(app, "fetch_torrent") as fetch, \
             patch.object(app, "_download_existing_local_subtitles") as subtitles, \
             patch.object(app, "sync_subscription_covers") as artwork:
            app.process_subscription(subscription, records, {"mteam_token": "token", "debug_mode": True}, downloader, results)
        search.assert_not_called()
        fetch.assert_not_called()
        detail.assert_called_once_with("10001", "token")
        self.assertEqual(subtitles.call_count, 2)
        self.assertEqual(downloader.added, [])
        self.assertEqual(downloader.removed, [])
        self.assertTrue(video.is_file())
        self.assertTrue(unbound_video.is_file())
        self.assertEqual(set(records["sub"]), {"ABC-123", "DEF-234"})
        self.assertEqual(records["sub"]["DEF-234"]["local_files"], {})
        self.assertEqual(records["sub"]["ABC-123"]["local_files"][str(video)]["id"], "10001")
        rows = artwork.call_args.args[1]
        self.assertEqual(rows[0]["files"][0]["mteam_id"], "10001")
        messages = [entry["message"] for entry in app.get_logs()]
        self.assertTrue(any("跳过订阅搜索" in message for message in messages))
        self.assertFalse(any("搜索诊断" in message for message in messages))

    def test_freeleech_gates_selected_version_for_download_and_both_upgrade_paths(self):
        subscription = {"id": "sub", "performer": "Actress", "search_keywords": ["Actress"],
                        "download_dir": self.directory.name, "wash_enabled": True, "exclude_non_chinese": False,
                        "uncensored_only": False}
        base = {"category": "405", "team": "12", "resolution": "1080p", "videoCodec": "x264",
                "hasChineseSubtitle": True}
        paid = {**base, "id": "1283417", "name": "ABC-123 4K", "resolution": "4K",
                "status": {"discount": "PERCENT_50", "discountEndTime": None, "mallSingleFree": None}}
        free = {**base, "id": "855301", "name": "ABC-123 1080p",
                "status": {"discount": "PERCENT_50", "discountEndTime": None, "mallSingleFree": {
                    "status": "ONGOING", "startDate": "2026-11-26 10:26:55", "endDate": "2026-11-29 10:26:55",
                }}}
        checked_at = app.mteam_promotions.promotion_timestamp("2026-11-27 12:00:00")
        for existing in ("new", "completed", "pending"):
            for only_free, best, expected in ((True, paid, None), (True, free, "855301"), (False, paid, "1283417")):
                with self.subTest(existing=existing, only_free=only_free, expected=expected):
                    old = {"id": "12345", "rank": [1, 0, 1], "hash": "oldhash", "state": "completed"}
                    current_item = {"code": "ABC-123", "current": old}
                    pending = {"id": "12346", "rank": [1, 0, 1], "hash": "ongoing", "state": "upgrading"}
                    if existing == "pending":
                        current_item["pending"] = pending
                    records = {"sub": {} if existing == "new" else {"ABC-123": current_item}}
                    downloader, results = FakeDownloader(), []
                    offers = [free, best] if best is paid else [free]
                    with patch.object(app.time, "time", return_value=checked_at), \
                         patch.object(app, "mteam_json", return_value={"data": offers}) as request, \
                         patch.object(app, "fetch_torrent", return_value=torrent_bytes()) as fetch:
                        app.mteam_detail.reset_mock()
                        app.process_subscription(subscription, records, {"mteam_token": "token", "freeleech_only": only_free},
                                                 downloader, results)
                        self.assertEqual(app.mteam_detail.call_count, 1)
                    request.assert_called_once()
                    self.assertEqual(request.call_args.args[0], "/torrent/search")
                    self.assertNotIn("discount", request.call_args.args[2])
                    if expected:
                        fetch.assert_called_once_with(expected, "token")
                        self.assertEqual(len(downloader.added), 1)
                        self.assertEqual(downloader.removed, [("ongoing", True)] if existing == "pending" else [])
                    else:
                        fetch.assert_not_called()
                        self.assertEqual(downloader.added, [])
                        self.assertEqual(downloader.removed, [])
                        self.assertEqual(results[0]["state"], "skipped")
                        self.assertIn("1283417", results[0]["message"])
                        self.assertNotIn("retry_after", current_item)
                        self.assertNotIn("last_error", current_item)
                        if existing == "pending":
                            self.assertIs(records["sub"]["ABC-123"]["pending"], pending)
                        if existing == "completed":
                            self.assertNotIn("pending", current_item)
                        if existing == "new":
                            self.assertFalse(records["sub"])

    def test_freeleech_rechecks_same_id_if_snapshot_ages_expires_or_waits_for_rate_limit(self):
        start = app.mteam_promotions.promotion_timestamp("2026-11-27 12:00:00")
        now = start
        monotonic = 100
        keyword = "Original search ltx"
        context = app.CheckContext()
        raw = {"id": "855301", "name": "ABC-123 4K", "status": {
            "discount": "FREE", "discountEndTime": "2026-11-27 12:00:20",
        }}
        candidate = {"id": raw["id"], "code": "ABC-123", "title": raw["name"], "rank": [2, 2, 1]}
        subscription = {"performer": "Actress", "download_dir": self.directory.name}
        for cause, selected_on_refresh in (("stale", True), ("expired", False), ("rate_limit", False)):
            with self.subTest(cause=cause), \
                 patch.object(app.MTEAM_POLL_CACHE, "execution", context, create=True), \
                 patch.object(app.time, "time", side_effect=lambda: now), \
                 patch.object(app.time, "monotonic", side_effect=lambda: monotonic):
                now, monotonic = start, 100
                initial = app.MTeamSearchPromotions(
                    keyword, [raw, {"id": "1283417", "status": {"discount": "FREE"}}], uncensored_only=True,
                )
                gate = app.MTeamFreeleechGate([{**candidate, "_search_promotions": initial},
                                              {"id": "1283417", "_search_promotions": initial}], "token")
                replacement = {"id": "1283417", "status": {"discount": "FREE"}}
                refreshed = [replacement]
                if selected_on_refresh:
                    refreshed.append({**raw, "status": {"discount": "FREE"}})
                elif cause == "rate_limit":
                    refreshed.append({**raw, "status": {"discount": "PERCENT_50"}})
                downloader = FakeDownloader()

                def fetch(*_):
                    nonlocal now, monotonic
                    if cause == "expired":
                        now += 20
                        monotonic += 20
                    elif cause == "stale":
                        monotonic += 61
                    else:
                        context.resume_after_wait()
                    return torrent_bytes()

                with patch.object(app, "mteam_json", return_value={"data": refreshed}) as request, \
                     patch.object(app, "fetch_torrent", side_effect=fetch):
                    if selected_on_refresh:
                        app.submit_candidate(subscription, candidate, "token", downloader, None, freeleech_gate=gate)
                        self.assertEqual(len(downloader.added), 1)
                    else:
                        reason = "找不到该种子" if cause == "expired" else "未确认该种子当前免费"
                        with self.assertRaisesRegex(app.MTeamFreeleechDeferred, f"855301.*{reason}"):
                            app.submit_candidate(subscription, candidate, "token", downloader, None, freeleech_gate=gate)
                        self.assertFalse(downloader.added)
                    gate.require({"id": "1283417"})
                    request.assert_called_once()
                    self.assertEqual(request.call_args.args[0], "/torrent/search")
                    self.assertEqual(request.call_args.args[2]["keyword"], keyword)
                    self.assertEqual(request.call_args.args[2]["labelsNew"], ["AI破解"])

    def test_subscription_check_leaves_former_subtitle_collection_untouched(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        video = root / "ABC-123 1080p x264.mkv"
        video.touch()
        subtitle = root / "ABC-123 1080p x264.MT.zh-HK.srt"
        subtitle.write_text("Chinese subtitles", encoding="utf-8")
        dest = root / "collected-subtitles"
        dest.mkdir()
        existing_copy = dest / "DEF-456.srt"
        existing_copy.write_text("Previously exported", encoding="utf-8")
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        records = {"sub": {"ABC-123": {"local_files": {str(video): {"id": "1289514", "rank": [1, 1, 1], "metadata_complete": True}}}}}
        settings = {"mteam_token": "token", "cleanup_orphan_sidecars": True, "subtitle_collection_dir": str(dest)}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_subtitle_download", side_effect=AssertionError("local subtitle already exists")):
            app.process_subscription(subscription, records, settings, FakeDownloader(), [])
        self.assertEqual([item.name for item in dest.iterdir()], [existing_copy.name])
        self.assertEqual(existing_copy.read_text(encoding="utf-8"), "Previously exported")
        self.assertTrue(subtitle.exists())

    def test_non_chinese_local_video_checks_subtitles_even_when_search_returns_no_results(self):
        root = Path(self.directory.name) / "subtitle-check"
        root.mkdir()
        video = root / "IPX-536.mp4"
        video.touch()
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root)}
        records = {"sub": {"IPX-536": {"local_files": {str(video): {"id": "1278591", "rank": [2, 0, 2]}}}}}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_subtitle_download", return_value={"status": "not_found", "files": []}) as download:
            app.process_subscription(subscription, records, {"mteam_token": "token"}, FakeDownloader(), [])
        download.assert_called_once_with("IPX-536", "1278591", [video], "token")

    def test_keyword_query_is_performer_plus_additional_term(self):
        subscription = {"id": "sub", "performer": "三上悠亚", "keywords": "ltx", "download_dir": "/video", "wash_enabled": True, "exclude_non_chinese": False}
        downloader = FakeDownloader()
        records = {}
        captured = []
        candidate = {"id": "1", "code": "SSNI-618", "title": "SSNI-618 1080p x265", "rank": [1, 0, 2], "seeders": 10, "created": "2026"}
        with patch.object(app, "mteam_search", side_effect=lambda keyword, token, **kwargs: captured.append(keyword) or [candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(captured, ["三上悠亚"])
        self.assertEqual(records["sub"]["SSNI-618"]["current"]["state"], "downloading")
        self.assertEqual(records["sub"]["SSNI-618"]["mteam_metadata"]["id"], "1")
        self.assertEqual(downloader.added[0][2], "/video/SSNI-618")

    def test_multi_directory_local_wash_runs_before_online_upgrade_and_cleans_only_after_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first_dir = root / "disk-one" / "三上悠亚"
            second_dir = root / "disk-two" / "三上悠亚"
            unrelated_dir = root / "disk-three" / "樱空桃"
            first_dir.mkdir(parents=True)
            second_dir.mkdir(parents=True)
            unrelated_dir.mkdir(parents=True)
            first_video = first_dir / "IPX-811 1080p x264.mkv"
            second_video = second_dir / "IPX-811 1080p 中文字幕 x265.mkv"
            unrelated_video = unrelated_dir / "IPX-811 4K 内嵌中文 x265.mkv"
            first_video.write_bytes(b"old 1")
            second_video.write_bytes(b"old 2")
            first_video.with_suffix(".nfo").write_text(
                "<movie><width>1920</width><height>1080</height><codec>x264</codec><subtitlelanguage>jpn</subtitlelanguage></movie>",
                encoding="utf-8",
            )
            second_video.with_suffix(".nfo").write_text(
                "<movie><width>1920</width><height>1080</height><codec>x265</codec><subtitlelanguage>chi</subtitlelanguage></movie>",
                encoding="utf-8",
            )
            unrelated_video.write_bytes(b"other performer")
            app.write_json(app.SUBSCRIPTIONS_FILE, [
                {"id": "sub", "performer": "三上 悠亚", "download_dir": str(first_dir)},
                {"id": "other", "performer": "三上悠亚", "download_dir": str(second_dir)},
                {"id": "unrelated", "performer": "樱空桃", "download_dir": str(unrelated_dir)},
            ])
            subscription = {"id": "sub", "performer": "三上 悠亚", "keywords": "", "download_dir": str(first_dir), "wash_enabled": True}
            candidate = {"id": "1", "code": "IPX-811", "title": "IPX-811 4K 内嵌中文 x265", "rank": [2, 2, 2], "seeders": 10, "created": "2026"}
            records = {}
            downloader = FakeDownloader("newhash")
            with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
                app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True, "debug_mode": True}, downloader, [])
            current = records["sub"]["IPX-811"]["current"]
            self.assertEqual(current["local_paths"], [str(second_video)])
            self.assertCountEqual(current["local_roots"], [str(first_dir), str(second_dir)])
            self.assertIn("pending", records["sub"]["IPX-811"])
            self.assertFalse(first_video.exists())
            self.assertTrue(second_video.exists())
            messages = [item["message"] for item in app.get_logs()]
            local_phase = next(index for index, message in enumerate(messages) if "本地洗版阶段完成" in message)
            online_comparison = next(index for index, message in enumerate(messages) if "正在核对候选版本" in message)
            self.assertLess(local_phase, online_comparison)

            downloader.complete = True
            app.poll_downloader_records(downloader, records["sub"], [])
            self.assertFalse(first_video.exists())
            self.assertFalse(second_video.exists())
            self.assertTrue(unrelated_video.exists())

    def test_multi_directory_local_wash_disabled_scans_only_subscription_directory(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video/one", "wash_enabled": True}
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "other", "performer": "Actress", "download_dir": "/video/two"}])
        with patch.object(app, "scan_local_releases", return_value={}) as scan, patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": False}, FakeDownloader(), [])
        scan.assert_called_once_with("/video/one")

    def test_multi_directory_scan_cache_scans_each_folder_once_per_poll(self):
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "one", "performer": "Actress", "download_dir": "/disk/one"},
            {"id": "two", "performer": "Actress", "download_dir": "/disk/two"},
        ])
        subscriptions = app.list_subscriptions()
        cache = {}
        scan_results = {
            "/disk/one": {"IPX-811": [{"path": "/disk/one/IPX-811.mkv", "title": "IPX-811 local one", "rank": [1, 0, 1], "metadata": {}}]},
            "/disk/two": {"IPX-811": [{"path": "/disk/two/IPX-811.mkv", "title": "IPX-811 local two", "rank": [2, 1, 2], "metadata": {}}]},
        }
        with patch.object(app, "scan_local_releases", side_effect=lambda directory: scan_results[directory]) as scan, patch.object(app, "mteam_search", return_value=[]), patch.object(app, "index_subscription_videos") as index:
            for subscription in subscriptions:
                app.process_subscription(subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [], local_scan_cache=cache)
        self.assertCountEqual([call.args[0] for call in scan.call_args_list], ["/disk/one", "/disk/two"])
        self.assertEqual(index.call_args_list[0].args[1], scan_results["/disk/one"])
        self.assertEqual(index.call_args_list[1].args[1], scan_results["/disk/two"])

    def test_detail_actor_mismatch_is_skipped_instead_of_saved_to_wrong_folder(self):
        subscription = {"id": "sub", "performer": "桃乃木香奈", "keywords": "", "download_dir": "/video/momonogi", "wash_enabled": True}
        candidate = {"id": "1280000", "code": "IPZZ-034", "title": "IPZZ-034", "rank": [1, 1, 1], "seeders": 10, "created": "2026"}
        records = {}
        results = []
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "樱空桃"}), patch.object(app, "fetch_torrent") as fetch, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        fetch.assert_not_called()
        self.assertEqual(downloader.added, [])
        self.assertEqual(records["sub"], {})
        self.assertEqual(results[0]["state"], "skipped")
        self.assertIn("未找到女优关键字", results[0]["message"])

    def test_detail_performer_match_ignores_spacing_and_punctuation(self):
        self.assertTrue(app.detail_contains_performer({"actors": [{"name": "樱空桃"}]}, " 樱空 桃 "))

    def test_refresh_existing_info_forces_detail_for_cached_number(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        cached = {"id": "1289514", "title": "SSIS-181", "rank": [1, 1, 1], "resolution": "1080p", "video_codec": "x264", "metadata_complete": True}
        candidate = {"id": "1289514", "code": "SSIS-181", "title": "SSIS-181", "rank": [1, 1, 1], "resolution": "1080p", "video_codec": "x264", "metadata_complete": True, "seeders": 10, "created": "2026"}
        records = {"sub": {"SSIS-181": {"code": "SSIS-181", "mteam_metadata": cached}}}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"labelsNew": [{"name": "中字", "color": "red"}], "resolution": "2160p", "videoCodec": "H.265(x265/HEVC)"}) as detail, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, FakeDownloader(), [], refresh_existing_info=True)
        detail.assert_called_once_with("1289514", "token")
        self.assertEqual(records["sub"]["SSIS-181"]["mteam_metadata"]["rank"], [2, 2, 2])

    def test_unchecked_scan_refreshes_rank_when_mteam_rank_rule_version_changes(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        cached = {"id": "1", "title": "SSNI-618", "rank": [2, 2, 2], "resolution": "4K", "video_codec": "x265", "metadata_complete": True}
        candidate = {"id": "1", "code": "SSNI-618", "title": "SSNI-618", "rank": [0, 0, 0], "metadata_complete": False, "seeders": 10, "created": "2026"}
        records = {"sub": {"SSNI-618": {"code": "SSNI-618", "mteam_metadata": cached}}}
        detail_data = {"performer": "Actress", "labelsNew": ["中字"], "hasChineseSubtitle": False, "resolution": "4K", "videoCodec": "x265"}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value=detail_data) as detail, patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, FakeDownloader(), [])
        detail.assert_called_once_with("1", "token")
        self.assertEqual(records["sub"]["SSNI-618"]["mteam_metadata"]["rank"], [2, 2, 2])
        self.assertEqual(records["sub"]["SSNI-618"]["mteam_metadata"]["mteam_rank_version"], app.MTEAM_RANK_VERSION)

    def test_forced_refresh_fetches_stored_video_even_when_search_does_not_return_it(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        cached = {"id": "1289514", "title": "SSIS-181", "rank": [1, 1, 1], "resolution": "1080p", "video_codec": "x264", "metadata_complete": True}
        records = {"sub": {"SSIS-181": {"code": "SSIS-181", "mteam_metadata": cached}}}
        detail_data = {"labelsNew": [{"name": "中字", "color": "red"}], "resolution": "2160p", "videoCodec": "H.265(x265/HEVC)"}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", return_value=detail_data) as detail, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, FakeDownloader(), [], refresh_existing_info=True)
        detail.assert_called_once_with("1289514", "token")
        self.assertEqual(records["sub"]["SSIS-181"]["mteam_metadata"]["rank"], [2, 2, 2])

    def test_unchecked_scan_preserves_saved_existing_video_metadata(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        existing_metadata = {"id": "old", "title": "SSIS-181 内嵌中文 4K x265", "rank": [2, 2, 2], "resolution": "4K", "video_codec": "x265", "metadata_complete": True}
        candidate = {"id": "same", "code": "SSIS-181", "title": "SSIS-181 中文字幕 4K x265", "rank": [2, 1, 2], "seeders": 8, "created": "2026"}
        records = {"sub": {"SSIS-181": {"code": "SSIS-181", "current": {"id": "old", "rank": [2, 2, 2], "hash": "oldhash"}, "mteam_metadata": existing_metadata}}}
        with patch.object(app, "mteam_search", return_value=[candidate]) as search, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, FakeDownloader(), [])
        search.assert_called_once_with("Actress", "token", uncensored_only=True)
        self.assertIs(records["sub"]["SSIS-181"]["mteam_metadata"], existing_metadata)

    def test_shared_coappearance_number_compares_and_washes_across_subscription_directories(self):
        root = Path(self.directory.name) / "new-arina"
        root.mkdir()
        video = root / "SSIS-698.mkv"
        video.write_bytes(b"existing target video")
        app.save_actress_translation({"source_name": "新ありな", "chinese_name": "新有菜"}, create=True)
        app.save_actress_translation({"source_name": "三上悠亜", "chinese_name": "三上悠亚"}, create=True)
        subscription = {"id": "new-arina", "performer": "新有菜", "download_dir": str(root), "wash_enabled": True}
        local = {"SSIS-698": [{"path": str(video), "title": "SSIS-698", "rank": [1, 0, 1], "metadata": {}}]}
        current = {"id": "", "code": "SSIS-698", "title": "SSIS-698", "rank": [1, 0, 1], "state": "completed", "local_existing": True, "local_paths": [str(video)], "owns_task": False}
        records = {"new-arina": {"SSIS-698": {"code": "SSIS-698", "current": current}}}
        candidate = {"id": "1279572", "code": "SSIS-698", "title": "SSIS-698 共演", "rank": [2, 2, 2], "seeders": 20, "created": "2026", "metadata_complete": True}
        downloader = FakeDownloader()
        results = []
        with patch.object(app, "list_subscriptions", return_value=[subscription, {"id": "other", "performer": "三上悠亚", "download_dir": "/other"}]), \
             patch.object(app, "mteam_search", return_value=[candidate]), \
             patch.object(app, "mteam_detail", return_value={"出演者": "三上悠亜,新ありな,相沢みなみ"}), \
             patch.object(app, "find_indexed_local_releases", return_value=[{"subscription_id": "other", "path": "/other/SSIS-698.mkv", "rank": [1, 2, 1], "mtime_ns": 1}]), \
             patch.object(app, "scan_local_releases", return_value=local), \
             patch.object(app, "cache_local_file_mteam_metadata"), \
             patch.object(app, "apply_local_file_mteam_ranks"), \
             patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        self.assertEqual(records["new-arina"]["SSIS-698"]["current"]["local_roots"], [str(root), "/other"])
        self.assertEqual(records["new-arina"]["SSIS-698"]["pending"]["shared_subscription_ids"], ["other"])
        self.assertEqual(len(downloader.added), 1)
        self.assertIn("洗版原因", results[-1]["message"])

    def test_completed_coappearance_wash_replaces_old_files_and_hardlinks_new_version_to_each_subscription(self):
        source_root = Path(self.directory.name) / "source"
        source_dir = source_root / "SSIS-698"
        source_dir.mkdir(parents=True)
        new_video = source_dir / "SSIS-698-4K.mkv"
        new_video.write_bytes(b"new shared version")
        new_video.with_suffix(".nfo").write_text("new nfo", encoding="utf-8")
        other_root = Path(self.directory.name) / "other"
        other_dir = other_root / "SSIS-698"
        other_dir.mkdir(parents=True)
        old_video = other_dir / "SSIS-698-1080p.mkv"
        old_video.write_bytes(b"old shared version")
        old_video.with_suffix(".nfo").write_text("old nfo", encoding="utf-8")
        old_current = {
            "id": "", "code": "SSIS-698", "title": "old", "rank": [1, 2, 1],
            "state": "completed", "local_existing": True, "local_paths": [str(old_video)],
            "local_roots": [str(source_root), str(other_root)], "download_dir": str(source_root),
        }
        pending = {
            "id": "1279572", "code": "SSIS-698", "title": "new", "rank": [2, 2, 2],
            "hash": "newhash", "state": "upgrading", "owns_task": True,
            "download_dir": str(source_root), "shared_subscription_ids": ["other"],
        }
        source_record = {"code": "SSIS-698", "current": old_current, "pending": pending}
        other_record = {"code": "SSIS-698", "current": dict(old_current)}
        all_records = {"source": {"SSIS-698": source_record}, "other": {"SSIS-698": other_record}}
        downloader = FakeDownloader("newhash", complete=True)
        with patch.object(app, "list_subscriptions", return_value=[
            {"id": "source", "performer": "新有菜", "download_dir": str(source_root)},
            {"id": "other", "performer": "三上悠亚", "download_dir": str(other_root)},
        ]):
            app.poll_downloader_records(downloader, all_records["source"], [], all_records, token="")
        linked_video = other_dir / new_video.name
        self.assertTrue(linked_video.is_file())
        self.assertEqual(linked_video.stat().st_ino, new_video.stat().st_ino)
        self.assertFalse(old_video.exists())
        self.assertFalse(old_video.with_suffix(".nfo").exists())
        self.assertEqual(other_record["current"]["local_paths"], [str(linked_video)])

    def test_blacklisted_number_is_not_submitted_or_upgraded(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "blacklist": ["SSNI-618"], "download_dir": "/video", "wash_enabled": True}
        candidate = {"id": "1", "code": "SSNI-618", "title": "SSNI-618 4K x265", "rank": [2, 0, 2], "seeders": 10, "created": "2026"}
        downloader = FakeDownloader()
        records = {}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(downloader.added, [])
        self.assertEqual(records["sub"], {})

    def test_manual_poll_persists_number_and_downloader_state(self):
        candidate = {"id": "1", "code": "SSNI-618", "title": "SSNI-618 1080p x265", "rank": [1, 1, 2], "seeders": 10, "created": "2026"}
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}, "poll_interval_minutes": 60, "auto_scan": True})
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "sub", "performer": "三上悠亚", "keywords": "ltx", "download_dir": "/video", "wash_enabled": True}])
        app.write_json(app.RECORDS_FILE, {"sub": {"SSNI-618": {"code": "SSNI-618", "last_error": "參數錯誤", "retry_after": time.time() + 3600}}})
        with patch.object(app, "Downloader", return_value=FakeDownloader()), patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            status = app.run_poll("manual")
        saved = app.read_json(app.RECORDS_FILE, {})
        self.assertEqual(status["state"], "completed")
        self.assertEqual(saved["sub"]["SSNI-618"]["current"]["state"], "downloading")
        self.assertNotIn("retry_after", saved["sub"]["SSNI-618"])
        events = [item["event"] for item in app.get_logs()]
        for event in ("downloader_sync_started", "downloader_sync_completed", "local_scan_started", "local_scan_completed", "mteam_search_started", "mteam_search_completed"):
            self.assertIn(event, events)
        separators = [item["message"] for item in app.get_logs() if item["event"] == "run_separator"]
        self.assertEqual(separators, ["本轮检查开始 · 手动检查", "本轮检查结束 · 手动检查"])
        round_entries = [item for item in app.get_logs() if item.get("round_id")]
        self.assertTrue(round_entries)
        self.assertEqual(len({item["round_id"] for item in round_entries}), 1)
        self.assertTrue(all(item["subscription"] == "三上悠亚" for item in round_entries if item["event"] == "run_separator"))

    def test_missing_downloader_task_is_resubmitted_for_same_mteam_release(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True, "exclude_non_chinese": False}
        candidate = {"id": "1287499", "code": "SSIS-419", "title": "SSIS-419 初体験は三上悠亜", "rank": [1, 0, 1], "seeders": 10, "created": "2026", "metadata_complete": True}
        records = {"sub": {"SSIS-419": {"code": "SSIS-419", "current": {
            "id": "1287499", "code": "SSIS-419", "title": candidate["title"], "rank": [1, 0, 1],
            "hash": "removed-task", "state": "downloading", "progress": 25,
        }}}}
        downloader = FakeDownloader("replacement-task")
        downloader.complete = False
        results = []

        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.poll_downloader_records(downloader, records["sub"], results)
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)

        self.assertEqual(len(downloader.added), 1)
        self.assertEqual(records["sub"]["SSIS-419"]["current"]["hash"], "replacement-task")
        self.assertEqual(records["sub"]["SSIS-419"]["current"]["state"], "downloading")
        self.assertFalse(records["sub"]["SSIS-419"].get("retry_after"))

    def test_qbittorrent_missing_files_task_is_rechecked_instead_of_removed(self):
        class MissingFilesDownloader(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.rechecked = []

            def list_tasks(self, hashes=None):
                return {"existinghash": {"progress": 1, "complete": True, "failed": True, "state": "missingFiles"}}

            def recheck(self, info_hash, download_dir=""):
                self.rechecked.append(info_hash)

        downloader = MissingFilesDownloader()
        records = {"SSIS-419": {"code": "SSIS-419", "current": {
            "hash": "existinghash", "state": "downloading", "title": "SSIS-419", "progress": 100,
        }}}
        results = []
        app.poll_downloader_records(downloader, records, results)
        self.assertEqual(downloader.rechecked, ["existinghash"])
        self.assertEqual(downloader.removed, [])
        self.assertEqual(records["SSIS-419"]["current"]["state"], "downloading")
        self.assertIn("补下载缺失数据", records["SSIS-419"]["current"]["message"])

    def test_completed_owned_task_missing_local_video_is_rechecked(self):
        class ExistingCompletedDownloader(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.rechecked = []

            def list_tasks(self, hashes=None):
                return {"old-task": {"progress": 1, "complete": True, "state": "uploading"}}

            def recheck(self, info_hash, download_dir=""):
                self.rechecked.append((info_hash, download_dir))
                return "/mapped/subscription/path"

        root = Path(self.directory.name) / "empty-video-dir"
        root.mkdir()
        downloader = ExistingCompletedDownloader()
        records = {"SSIS-419": {"code": "SSIS-419", "current": {
            "hash": "old-task", "id": "1287499", "state": "completed", "owns_task": True,
            "title": "SSIS-419 Actress", "progress": 100, "download_dir": str(root),
        }}}
        results = []

        app.poll_downloader_records(downloader, records, results)

        self.assertEqual(downloader.rechecked, [("old-task", str(root / "SSIS-419"))])
        self.assertEqual(records["SSIS-419"]["current"]["state"], "downloading")
        self.assertTrue(records["SSIS-419"]["current"]["completed_missing_recheck_requested"])
        self.assertEqual(results[-1]["state"], "downloading")

    def test_completed_owned_task_missing_local_video_is_rechecked_only_once(self):
        class ExistingCompletedDownloader(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.rechecked = []

            def list_tasks(self, hashes=None):
                return {"old-task": {"progress": 1, "complete": True, "state": "uploading"}}

            def recheck(self, info_hash, download_dir=""):
                self.rechecked.append(info_hash)

        root = Path(self.directory.name) / "empty-video-dir-once"
        root.mkdir()
        downloader = ExistingCompletedDownloader()
        records = {"SSIS-419": {"code": "SSIS-419", "current": {
            "hash": "old-task", "id": "1287499", "state": "completed", "owns_task": True,
            "title": "SSIS-419 Actress", "progress": 100, "download_dir": str(root),
            "completed_missing_recheck_requested": True,
        }}}

        app.poll_downloader_records(downloader, records, [])

        self.assertEqual(downloader.rechecked, [])
        self.assertEqual(records["SSIS-419"]["current"]["state"], "downloading")

    def test_completed_record_without_local_video_is_resubmitted(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True, "exclude_non_chinese": False}
        candidate = {"id": "1287499", "code": "SSIS-419", "title": "SSIS-419 Actress", "rank": [1, 0, 1], "seeders": 10, "created": "2026", "metadata_complete": True}
        records = {"sub": {"SSIS-419": {"code": "SSIS-419", "current": {
            "id": "1287499", "code": "SSIS-419", "title": candidate["title"], "rank": [1, 0, 1],
            "hash": "old-task", "state": "completed", "progress": 100, "download_dir": str(root),
        }}}}
        downloader = FakeDownloader("replacement-task")
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "Actress"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.poll_downloader_records(downloader, records["sub"], results)
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        self.assertEqual(len(downloader.added), 1)
        self.assertEqual(records["sub"]["SSIS-419"]["current"]["hash"], "replacement-task")
        self.assertEqual(records["sub"]["SSIS-419"]["current"]["state"], "downloading")
        self.assertTrue(any(item["state"] == "missing" for item in results))

    def test_debug_mode_logs_per_number_skip_reason(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True, "exclude_non_chinese": False}
        candidate = {"id": "1287499", "code": "SSIS-419", "title": "SSIS-419 Actress", "rank": [1, 0, 1], "seeders": 10, "created": "2026", "metadata_complete": True}
        records = {"sub": {"SSIS-419": {"code": "SSIS-419", "current": {"id": "1287499", "hash": "old-task", "state": "downloading"}}}}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token", "debug_mode": True}, FakeDownloader(), [])
        messages = [entry["message"] for entry in app.get_logs() if entry["event"] == "debug_decision"]
        self.assertTrue(any("已由本地文件 ID 或记录确认安装" in message for message in messages))
        candidate_log = next(message for message in messages if "正在核对候选版本" in message)
        self.assertIn("候选版本 · 1080p · 非中文 · x264（M-Team ID 1287499）", candidate_log)
        self.assertIn("当前记录 · 下载中 · M-Team ID 1287499", candidate_log)
        self.assertIn("本地未发现该番号的视频", candidate_log)
        self.assertNotIn("待下载版本", candidate_log)

    def test_candidate_diagnostic_uses_file_id_from_subscription_records(self):
        root = Path(self.directory.name) / "debug-bound-local-id"
        root.mkdir()
        video = root / "IPX-216.mp4"
        video.touch()
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "1278125", "code": "IPX-216", "title": "IPX-216 1080p x264", "rank": [1, 1, 1], "seeders": 10, "created": "2026", "metadata_complete": True}
        metadata = {**app.candidate_metadata(candidate), "size": video.stat().st_size, "mtime_ns": video.stat().st_mtime_ns,
                    "rank_version": app.LOCAL_MTEAM_RANK_VERSION}
        records = {"sub": {"IPX-216": {
            "code": "IPX-216", "local_files": {str(video): metadata}, "mteam_metadata": app.candidate_metadata(candidate),
        }}}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        with patch.object(app, "mteam_search", return_value=[candidate]):
            app.process_subscription(subscription, records, {"mteam_token": "token", "debug_mode": True}, FakeDownloader(), [])
        candidate_log = next(
            entry["message"] for entry in app.get_logs()
            if entry["event"] == "debug_decision" and "正在核对候选版本" in entry["message"]
        )
        self.assertIn("本地版本 · 1080p · 中文字幕 · x264（M-Team ID 1278125", candidate_log)
        self.assertNotIn("未绑定 M-Team ID", candidate_log)

    def test_debug_mode_logs_when_local_number_is_missing_from_search_results(self):
        root = Path(self.directory.name) / "debug-missing-search-result"
        root.mkdir()
        video = root / "ABF-017.mp4"
        video.touch()
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "debug_mode": True}, FakeDownloader(), [])
        messages = [entry["message"] for entry in app.get_logs() if entry["event"] == "debug_decision"]
        self.assertTrue(any("ABF-017 搜索诊断" in message and "没有返回该番号候选" in message for message in messages))

    def test_debug_search_diagnostic_uses_human_readable_candidate_details(self):
        root = Path(self.directory.name) / "debug-search-result"
        root.mkdir()
        (root / "SSIS-951.mp4").touch()
        subscription = {"id": "sub", "performer": "河北彩花", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {
            "id": "1280508", "code": "SSIS-951",
            "title": "SSIS-951 夜、ホテル、女上司と二人きり。相部屋逆NTR 河北彩花",
            "rank": [1, 1, 2], "seeders": 12, "metadata_complete": True,
        }
        with patch.object(app, "mteam_search", return_value=[candidate]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "debug_mode": True}, FakeDownloader(), [])
        messages = [entry["message"] for entry in app.get_logs() if entry["event"] == "debug_decision"]
        diagnostic = next(message for message in messages if "SSIS-951 搜索诊断" in message)
        self.assertIn("找到 1 个候选", diagnostic)
        self.assertIn("候选 1 · M-Team ID 1280508", diagnostic)
        self.assertIn("版本等级：1080p · 中文字幕 · x265", diagnostic)
        self.assertIn("详情分级完整", diagnostic)
        self.assertIn("主标题：《SSIS-951 夜、ホテル、女上司と二人きり。相部屋逆NTR 河北彩花》", diagnostic)
        self.assertNotIn("rank=", diagnostic)
        self.assertNotIn("complete=", diagnostic)
        self.assertNotIn("候选选择：候选", "\n".join(messages))

    def test_manual_poll_can_check_only_the_requested_subscription(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "one", "performer": "One", "keywords": "", "download_dir": "/video/one", "wash_enabled": True},
            {"id": "two", "performer": "Two", "keywords": "", "download_dir": "/video/two", "wash_enabled": True},
        ])
        with patch.object(app, "Downloader", return_value=FakeDownloader()), patch.object(app, "mteam_search", return_value=[]) as search, patch.object(app, "scan_local_releases", return_value={}):
            result = app.run_poll("manual", "two")
        self.assertEqual(result["state"], "completed")
        search.assert_called_once_with("Two", "token", uncensored_only=True)

    def test_poll_saves_submitted_task_hash_before_subscription_finishes(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"url": "http://nas:8080"}})
        subscription = {"id": "one", "performer": "Actress", "download_dir": "/video/one", "wash_enabled": True}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        candidate = {"id": "10001", "code": "CAWD-987", "title": "CAWD-987", "rank": [1, 2, 1],
                     "metadata_complete": True}

        def verify_submission(*_):
            records = app.read_json(app.RECORDS_FILE, {})
            self.assertEqual(records["one"]["CAWD-987"]["current"]["hash"], "newhash")

        with patch.object(app, "Downloader", return_value=FakeDownloader()), \
             patch.object(app, "scan_local_releases", return_value={}), \
             patch.object(app, "mteam_search", return_value=[candidate]), \
             patch.object(app, "fetch_torrent", return_value=torrent_bytes()), \
             patch.object(app, "sync_subscription_covers", side_effect=verify_submission) as sync:
            status = app.run_poll("manual", "one")
        self.assertEqual(status["state"], "completed")
        sync.assert_called_once()

    def test_scheduled_and_manual_checks_complete_each_subscription_before_the_next(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"url": "http://nas:8080"}})
        subscriptions = []
        for name in ("One", "Two"):
            directory = Path(self.directory.name) / name
            directory.mkdir()
            subscriptions.append({"id": name, "performer": name, "download_dir": str(directory), "wash_enabled": True})
        app.write_json(app.SUBSCRIPTIONS_FILE, subscriptions)
        for trigger in ("manual", "scheduled"):
            with self.subTest(trigger=trigger):
                events = []
                app.write_json(app.RECORDS_FILE, {name: {"IPX-810": {
                    "code": "IPX-810", "current": {"hash": name, "state": "completed", "rank": [1, 1, 1]},
                }, "IPX-811": {"mteam_metadata": {"id": "123456", "rank": [0, 0, 0]}}} for name in ("One", "Two")})
                candidate = {"id": "10001", "code": "CAWD-987", "title": "CAWD-987", "rank": [1, 2, 1],
                             "metadata_complete": True}

                def search(keyword, _token, *, uncensored_only):
                    events.append(("search", keyword.split()[0]))
                    return [candidate]

                def submit(subscription, *_):
                    events.append(("submit", subscription["id"]))
                    return {**candidate, "hash": subscription["id"] + "-new"}

                def enrich(seed, *_):
                    events.append(("rank", seed["code"]))
                    return seed

                with patch.object(app, "Downloader", return_value=FakeDownloader(complete=True)), \
                     patch.object(app, "archive_subscription_videos", side_effect=lambda sub, *_: events.append(("archive", sub["id"]))), \
                     patch.object(app, "scan_local_releases", return_value={}), \
                     patch.object(app, "find_local_releases", return_value=[{"path": "/already-complete"}]), \
                     patch.object(app, "mteam_search", side_effect=search), \
                     patch.object(app, "submit_candidate", side_effect=submit), \
                     patch.object(app, "enrich_candidate_from_detail", side_effect=enrich), \
                     patch.object(app, "_download_release_subtitles", side_effect=lambda _release, _code, _token, name, _meta: events.append(("subtitle", name))), \
                     patch.object(app, "sync_subscription_covers", side_effect=lambda sub, *_: events.append(("artwork", sub["id"]))):
                    self.assertEqual(app.run_poll(trigger)["state"], "completed")
                expected = [(stage, "IPX-811" if stage == "rank" else name) for name in ("One", "Two")
                            for stage in ("archive", "search", "submit", "rank", "subtitle", "artwork")]
                self.assertEqual(events, expected)

    def test_scheduled_poll_archives_local_videos_before_search_like_manual_poll(self):
        root = Path(self.directory.name) / "scheduled-archive"
        root.mkdir()
        video = root / "SSIS-698 1080p.mp4"
        video.touch()
        subscription = {"id": "scheduled", "performer": "Actress", "download_dir": str(root), "wash_enabled": True}
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        observed = []

        def archive(*args):
            observed.append("archive")
            self.assertEqual(args[0]["id"], "scheduled")
            self.assertIn("SSIS-698", args[1])
            return True

        def search(*args, **kwargs):
            observed.append("search")
            return []

        scan = {"SSIS-698": [{"path": str(video), "title": video.name, "rank": [1, 0, 1], "metadata": {}}]}
        with patch.object(app, "Downloader", return_value=FakeDownloader()), \
             patch.object(app, "scan_local_releases", return_value=scan), \
             patch.object(app, "archive_subscription_videos", side_effect=archive) as archive_call, \
             patch.object(app, "mteam_search", side_effect=search):
            result = app.run_poll("scheduled")

        self.assertEqual(result["state"], "completed")
        archive_call.assert_called_once()
        self.assertEqual(observed, ["archive", "search"])

    def test_rate_limit_waits_with_countdown_then_retries_poll(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "one", "performer": "One", "keywords": "", "download_dir": "/video/one", "wash_enabled": True},
            {"id": "two", "performer": "Two", "keywords": "", "download_dir": "/video/two", "wash_enabled": True},
        ])
        clock = [1000.0]
        countdown_states = []
        def fake_sleep(seconds):
            countdown_states.append(app.get_status())
            clock[0] += seconds
        with patch.object(app.time, "time", side_effect=lambda: clock[0]), patch.object(app.time, "sleep", side_effect=fake_sleep), patch.object(app, "Downloader", return_value=FakeDownloader()), patch.object(app, "mteam_search", side_effect=[[], app.MTeamRateLimitError("限流", 60), []]) as search, patch.object(app, "scan_local_releases", return_value={}):
            status = app.run_poll("manual")
        self.assertEqual(status["state"], "completed")
        self.assertEqual(search.call_count, 3)
        self.assertEqual([call.args[0] for call in search.call_args_list], ["One", "Two", "Two"])
        self.assertTrue(countdown_states)
        waiting_states = [item for item in countdown_states if item["state"] == "waiting_retry"]
        self.assertTrue(waiting_states)
        self.assertGreater(waiting_states[0]["retry_in"], 0)
        self.assertFalse(app.MTEAM_LIMIT_FILE.exists())
        self.assertTrue(any(item["event"] == "retry_resuming" for item in app.get_logs()))

    def test_poll_preserves_progress_across_repeated_rate_limits(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "one", "performer": "One", "keywords": "", "download_dir": "/video/one", "wash_enabled": True},
            {"id": "two", "performer": "Two", "keywords": "", "download_dir": "/video/two", "wash_enabled": True},
        ])
        clock = [1000.0]
        observed_limit_counts = set()

        def fake_sleep(seconds):
            observed_limit_counts.add(app.read_json(app.MTEAM_LIMIT_FILE, {}).get("consecutive_rate_limits"))
            clock[0] += seconds

        limited = app.MTeamRateLimitError("限流", 60)
        with patch.object(app, "MTEAM_DEFAULT_COOLDOWN", 60), patch.object(app.time, "time", side_effect=lambda: clock[0]), patch.object(app.time, "sleep", side_effect=fake_sleep), patch.object(app, "Downloader", return_value=FakeDownloader()), patch.object(app, "mteam_search", side_effect=[[], limited, limited, []]) as search, patch.object(app, "scan_local_releases", return_value={}):
            status = app.run_poll("manual")

        self.assertEqual(status["state"], "completed")
        self.assertEqual([call.args[0] for call in search.call_args_list], ["One", "Two", "Two", "Two"])
        self.assertEqual(observed_limit_counts, {1, 2})
        self.assertEqual(len([item for item in app.get_logs() if item["event"] == "rate_limited"]), 2)
        self.assertFalse(app.MTEAM_LIMIT_FILE.exists())
        separators = [item for item in app.get_logs() if item["event"] == "run_separator"]
        self.assertEqual(len(separators), 4)
        self.assertEqual({item["subscription"] for item in separators}, {"One", "Two"})

    def test_mteam_search_retries_the_limited_request_in_place(self):
        clock = [1000.0]
        waiting_states = []
        limited = json.dumps({"code": 429, "message": "請求過於頻繁"}).encode()
        success = json.dumps({"code": 0, "data": []}).encode()
        app.write_json(app.STATUS_FILE, {"state": "running", "results": []})

        def fake_sleep(seconds):
            waiting_states.append(app.get_status())
            clock[0] += seconds

        wait_for_deadline = app.wait_for_check_deadline

        def observe_countdown(deadline):
            # Only record countdown sleeps, not retries for atomic file replacement on Windows.
            with patch.object(app.time, "sleep", side_effect=fake_sleep):
                wait_for_deadline(deadline)

        app.MTEAM_POLL_CACHE.active = {"details": {}, "options": {}}
        app.MTEAM_POLL_CACHE.performer = "Actress"
        try:
            with patch.object(app, "MTEAM_DEFAULT_COOLDOWN", 60), patch.object(
                app.time, "time", side_effect=lambda: clock[0]
            ), patch.object(app, "wait_for_check_deadline", side_effect=observe_countdown), patch.object(
                app, "mteam_request", side_effect=[(limited, {}), (success, {})]
            ) as request:
                self.assertEqual(app.mteam_search("Actress ltx", "token"), [])
        finally:
            app.MTEAM_POLL_CACHE.active = None
            app.MTEAM_POLL_CACHE.performer = ""

        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        self.assertTrue(waiting_states)
        self.assertTrue(all(item["state"] == "waiting_retry" for item in waiting_states))
        self.assertFalse(app.MTEAM_LIMIT_FILE.exists())
        events = [item["event"] for item in app.get_logs()]
        self.assertIn("retry_waiting", events)
        self.assertIn("retry_resuming", events)

    def test_stop_during_http_and_json_rate_limit_preserves_queue_and_cooldown(self):
        subscription = {"id": "one", "performer": "Actress", "download_dir": "/video", "wash_enabled": True}
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        clock = [1000.0]
        for transport in ("HTTP", "JSON"):
            with self.subTest(transport=transport):
                app.MTEAM_LIMIT_FILE.unlink(missing_ok=True)
                app.REQUEST_FILE.unlink(missing_ok=True)
                clock[0] = 1000.0
                headers = Message()
                headers["Retry-After"] = "60"
                response = io.BytesIO(b'{"code":429,"message":"too many requests"}')
                limited = urllib.error.HTTPError("https://api.m-team.cc/api/torrent/search", 429, "", headers, response)
                if transport == "JSON":
                    limited = FakeResponse(response.getvalue())

                def stop_and_queue(seconds):
                    active = app.get_status()
                    self.assertEqual(active["state"], "waiting_retry")
                    app.queue_scan("manual", "one")
                    self.assertEqual(app.get_status()["state"], "waiting_retry")
                    self.assertEqual(app.get_status()["queued_count"], 1)
                    app.request_check_stop(active["run_id"])
                    clock[0] += seconds

                with patch.object(app, "MTEAM_DEFAULT_COOLDOWN", 60), \
                     patch.object(app.time, "time", side_effect=lambda: clock[0]), \
                     patch.object(app.time, "sleep", side_effect=stop_and_queue), \
                     patch.object(app, "Downloader", return_value=FakeDownloader()), \
                     patch.object(app, "scan_local_releases", return_value={}), \
                     patch.object(app, "wait_for_mteam_request"), \
                     patch.object(app.MTEAM_OPENER, "open", side_effect=[limited]) as request:
                    status = app.run_poll("manual")
                request.assert_called_once()
                self.assertEqual(status["state"], "stopped")
                self.assertEqual(app.get_status()["queued_count"], 1)
                self.assertEqual(app.read_json(app.MTEAM_LIMIT_FILE, {}), {"retry_at": 1060.0, "resume": False})
                self.assertEqual(clock[0], 1001.0)

    def test_restarting_check_preserves_round_and_skips_completed_subscriptions(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": code, "performer": code, "download_dir": f"/video/{code}", "wash_enabled": True}
            for code in ("one", "two")
        ])
        with patch.object(app, "Downloader", return_value=FakeDownloader()), \
             patch.object(app, "scan_local_releases", return_value={}), \
             patch.object(app, "mteam_search", side_effect=[[], app.MTeamRequestInterrupted("服务停止"), []]) as search:
            interrupted = app.run_poll("scheduled")
            checkpoint = app.read_json(app.STATUS_FILE, {})
            self.assertEqual(interrupted["state"], "running")
            self.assertEqual(checkpoint["completed_subscription_ids"], ["one"])
            self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_run_at"], "")
            self.assertFalse(app.recover_interrupted_poll())
            resumed = app.run_poll("scheduled", resume=checkpoint)
        self.assertEqual([call.args[0] for call in search.call_args_list], ["one", "two", "two"])
        self.assertEqual(resumed["run_id"], checkpoint["run_id"])
        self.assertEqual(resumed["state"], "completed")
        separators = [entry for entry in app.get_logs() if entry["event"] == "run_separator"]
        self.assertEqual(len(separators), 4)
        self.assertEqual({entry["round_id"] for entry in separators}, {resumed["round_id"]})
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_run_at"], resumed["completed_at"])

    def test_scheduler_stop_during_rate_wait_does_not_start_next_subscription(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}})
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "first", "performer": "桃乃木香奈", "keywords": "", "download_dir": "/video/first", "wash_enabled": True},
            {"id": "second", "performer": "香水纯", "keywords": "", "download_dir": "/video/second", "wash_enabled": True},
        ])
        clock = [1000.0]
        limited = json.dumps({"code": 429, "message": "請求過於頻繁"}).encode()

        def stop_scheduler(seconds):
            clock[0] += seconds
            app.STOP_SCHEDULER = True

        app.STOP_SCHEDULER = False
        try:
            with patch.object(app, "MTEAM_DEFAULT_COOLDOWN", 60), patch.object(app.time, "time", side_effect=lambda: clock[0]), patch.object(app.time, "sleep", side_effect=stop_scheduler), patch.object(app, "Downloader", return_value=FakeDownloader()), patch.object(app, "mteam_request", return_value=(limited, {})) as request, patch.object(app, "scan_local_releases", return_value={}):
                status = app.run_poll("scheduled")
        finally:
            app.STOP_SCHEDULER = False

        self.assertEqual(status["state"], "waiting_retry")
        self.assertEqual(request.call_count, 1)
        started = [item["subscription"] for item in app.get_logs() if item["event"] == "subscription_started"]
        self.assertEqual(started, ["桃乃木香奈"])

    def test_poll_removes_stale_episode_number_failures_without_touching_downloads(self):
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"type": "qbittorrent", "url": "http://nas:8080"}, "poll_interval_minutes": 60, "auto_scan": True})
        app.write_json(app.SUBSCRIPTIONS_FILE, [{"id": "sub", "performer": "三上悠亚", "keywords": "", "download_dir": "/video", "wash_enabled": True}])
        app.write_json(app.RECORDS_FILE, {"sub": {
            "S01E41-2160": {"code": "S01E41-2160", "last_error": "參數錯誤"},
            "S03E11-1080": {"code": "S03E11-1080", "last_error": "參數錯誤"},
            "IPX-811": {"code": "IPX-811", "current": {"hash": "owned", "state": "downloading"}},
        }})
        with patch.object(app, "Downloader", return_value=FakeDownloader()), patch.object(app, "mteam_search", return_value=[]), patch.object(app, "scan_local_releases", return_value={}):
            app.run_poll("manual")
        saved = app.read_json(app.RECORDS_FILE, {})["sub"]
        self.assertEqual(set(saved), {"IPX-811"})

    def test_higher_release_is_added_before_old_data_is_removed(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        old = {"id": "old", "code": "IPX-811", "title": "IPX-811 4K x264", "rank": [2, 0, 1], "hash": "oldhash", "state": "completed", "progress": 100}
        candidate = {"id": "new", "code": "IPX-811", "title": "IPX-811 1080p 中文 x265", "rank": [1, 1, 2], "seeders": 8, "created": "2026"}
        records = {"sub": {"IPX-811": {"code": "IPX-811", "current": old}}}
        downloader = FakeDownloader("newhash")
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            results = []
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        self.assertEqual(records["sub"]["IPX-811"]["pending"]["state"], "upgrading")
        self.assertIn("分辨率：4K → 1080p", records["sub"]["IPX-811"]["pending"]["message"])
        self.assertIn("中文等级：非中文 → 中文字幕", records["sub"]["IPX-811"]["pending"]["message"])
        self.assertEqual(results[-1]["message"], records["sub"]["IPX-811"]["pending"]["message"])
        self.assertEqual(downloader.removed, [])
        downloader.complete = True
        app.poll_downloader_records(downloader, records["sub"], [])
        self.assertEqual(downloader.removed, [("oldhash", True)])
        self.assertEqual(records["sub"]["IPX-811"]["current"]["hash"], "newhash")
        self.assertNotIn("pending", records["sub"]["IPX-811"])

    def test_chinese_filter_selects_chinese_alternative_and_can_be_disabled(self):
        subscription = {"id": "sub", "performer": "Actress", "download_dir": "/video"}
        base = {"code": "IPX-811", "title": "IPX-811", "seeders": 8, "created": "2026", "metadata_complete": True}
        native = {**base, "id": "1", "rank": [2, 0, 2]}
        chinese = {**base, "id": "2", "rank": [1, 1, 1]}
        details = {
            "1": {"performer": "Actress", "hasChineseSubtitle": False},
            "2": {"performer": "Actress", "hasChineseSubtitle": True},
        }
        for enabled, offers, expected in ((True, [native, chinese], "2"), (False, [native, chinese], "2"),
                                          (True, [native], None), (False, [native], "1")):
            with self.subTest(enabled=enabled), \
                 patch.object(app, "mteam_search", return_value=offers), \
                 patch.object(app, "mteam_detail", side_effect=lambda identifier, *_: details[identifier]), \
                 patch.object(app, "fetch_torrent", return_value=torrent_bytes()) as fetch, \
                 patch.object(app, "scan_local_releases", return_value={}):
                records, downloader = {}, FakeDownloader()
                app.process_subscription({**subscription, "exclude_non_chinese": enabled}, records, {"mteam_token": "token"}, downloader, [])
                if expected is None:
                    fetch.assert_not_called()
                    self.assertEqual(records["sub"], {})
                else:
                    fetch.assert_called_once_with(expected, "token")
                    self.assertEqual(records["sub"]["IPX-811"]["current"]["id"], expected)

    def test_chinese_filter_does_not_wash_with_non_chinese_or_unconfirmed_candidates(self):
        subscription = {"id": "sub", "performer": "Actress", "download_dir": "/video"}
        current = {"id": "old", "code": "IPX-811", "title": "IPX-811", "rank": [1, 2, 1],
                   "hash": "oldhash", "state": "completed"}
        base = {"code": "IPX-811", "title": "IPX-811", "seeders": 8, "created": "2026"}
        candidates = [{**base, "id": "1", "rank": [2, 0, 2], "metadata_complete": True},
                      {**base, "id": "2", "rank": [2, 0, 2], "metadata_complete": False},
                      {**base, "id": "3", "rank": [2, 2, 2], "metadata_complete": True}]
        details = {"2": {"performer": "Actress", "smallDescr": "日文字幕", "resolution": "4K", "videoCodec": "x265"},
                   "3": {"performer": "Actress", "labelsNew": [], "hasChineseSubtitle": False}}
        records, downloader = {"sub": {"IPX-811": {"code": "IPX-811", "current": current}}}, FakeDownloader()
        with patch.object(app, "mteam_search", return_value=candidates), \
             patch.object(app, "mteam_detail", side_effect=lambda identifier, *_: details[identifier]), \
             patch.object(app, "fetch_torrent") as fetch, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        fetch.assert_not_called()
        self.assertEqual(downloader.removed, [])
        self.assertIs(records["sub"]["IPX-811"]["current"], current)
        self.assertNotIn("pending", records["sub"]["IPX-811"])
        self.assertTrue(any(item["event"] == "non_chinese_filtered" for item in app.get_logs()))

    def test_same_pending_mteam_release_is_not_resubmitted_when_rank_improves(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        pending = {"id": "same-id", "code": "IPX-811", "title": "IPX-811 4K 中文 x265", "rank": [1, 0, 1], "hash": "same-hash", "state": "upgrading", "progress": 45}
        current = {"id": "old-id", "code": "IPX-811", "title": "IPX-811 1080p x264", "rank": [1, 0, 1], "hash": "old-hash", "state": "completed", "progress": 100}
        records = {"sub": {"IPX-811": {"code": "IPX-811", "current": current, "pending": pending}}}
        candidate = {"id": "same-id", "code": "IPX-811", "title": "IPX-811 4K 内嵌中文 x265", "rank": [2, 2, 2], "seeders": 10, "created": "2026"}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent") as fetch, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        fetch.assert_not_called()
        self.assertEqual(downloader.added, [])
        self.assertEqual(downloader.removed, [])
        self.assertEqual(records["sub"]["IPX-811"]["pending"]["hash"], "same-hash")
        self.assertEqual(records["sub"]["IPX-811"]["pending"]["rank"], [2, 2, 2])

    def test_upgrade_reason_describes_each_rank_dimension(self):
        self.assertEqual(app.upgrade_reason([2, 0, 1], [1, 2, 2]), "中文等级：非中文 → 内嵌中文；分辨率：4K → 1080p")

    def test_codec_only_improvement_does_not_trigger_wash(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        current = {"id": "old", "code": "IPX-811", "title": "IPX-811 1080p x264", "rank": [1, 1, 1], "hash": "old-hash", "state": "completed", "progress": 100}
        candidate = {"id": "new", "code": "IPX-811", "title": "IPX-811 1080p x265", "rank": [1, 1, 2], "seeders": 8, "created": "2026"}
        records = {"sub": {"IPX-811": {"code": "IPX-811", "current": current}}}
        downloader = FakeDownloader("new-hash")
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent") as fetch, patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token", "debug_mode": True}, downloader, [])
        fetch.assert_not_called()
        self.assertEqual(downloader.added, [])
        self.assertNotIn("pending", records["sub"]["IPX-811"])
        self.assertEqual(records["sub"]["IPX-811"]["current"]["hash"], "old-hash")
        decision = next(entry["message"] for entry in app.get_logs() if "洗版判断" in entry["message"])
        self.assertEqual(decision.splitlines(), [
            "IPX-811 洗版判断 · 分辨率和中文等级相同，无需洗版",
            "候选版本 · 1080p · 中文字幕 · x265（M-Team ID new）",
            "当前记录 · 1080p · 中文字幕 · x264（M-Team ID old）",
        ])

    def test_existing_local_number_skips_duplicate_and_is_removed_after_upgrade(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        old_path = root / "IPX-811 1080p x264.mkv"
        old_path.write_bytes(b"old video")
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "new", "code": "IPX-811", "title": "IPX-811 4K 中文 x265", "rank": [2, 1, 2], "seeders": 8, "created": "2026"}
        records = {}
        downloader = FakeDownloader("newhash")
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(
            app, "fetch_torrent", return_value=torrent_bytes()
        ), patch.object(app, "mteam_subtitle_download", return_value={"status": "not_found"}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertTrue(old_path.exists())
        self.assertIn("pending", records["sub"]["IPX-811"])
        downloader.complete = True
        app.poll_downloader_records(downloader, records["sub"], [])
        self.assertFalse(old_path.exists())
        self.assertEqual(records["sub"]["IPX-811"]["current"]["hash"], "newhash")

    def test_completed_qbit_duplicate_upgrade_is_reconciled_in_same_check(self):
        root = Path(self.directory.name) / "duplicate-completed-upgrade"
        root.mkdir()
        old_video = root / "ABF-017 1080p x264 old.mkv"
        new_video = root / "ABF-017 4K 内嵌中文 x264 new.mp4"
        old_video.write_bytes(b"old release")
        subscription = {"id": "sub", "performer": "凉森玲梦", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "new-mteam-id", "code": "ABF-017", "title": "ABF-017 4K 内嵌中文 x264", "rank": [2, 2, 1], "seeders": 20, "created": "2026", "metadata_complete": True}

        class CompletedDuplicateDownloader(FakeDownloader):
            def add(self, data, title, download_dir):
                self.added.append((data, title, download_dir))
                new_video.write_bytes(b"already complete in qBittorrent")
                return {"hash": "existinghash", "owned": False, "existing_task": {
                    "progress": 1.0, "complete": True, "state": "queuedUP", "content_path": str(new_video),
                }}

            def list_tasks(self, hashes=None):
                requested = set(hashes or {"existinghash"})
                return {"existinghash": {"progress": 1.0, "complete": True, "state": "queuedUP", "content_path": str(new_video)}} if "existinghash" in requested else {}

        downloader = CompletedDuplicateDownloader()
        records = {}
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "凉森玲梦"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)

        self.assertFalse(old_video.exists())
        self.assertTrue(new_video.exists())
        record = records["sub"]["ABF-017"]
        self.assertNotIn("pending", record)
        self.assertEqual(record["current"]["hash"], "existinghash")
        self.assertEqual(record["current"]["state"], "completed")
        self.assertFalse(record["current"]["owns_task"])
        self.assertIn("已确认 qBittorrent 中已有", record["current"]["message"])
        self.assertNotEqual(record["current"]["message"], "下载完成。")
        self.assertFalse(any(item.get("state") == "upgrading" for item in results))
        self.assertEqual([item["state"] for item in results if item.get("code") == "ABF-017"], ["completed"])
        self.assertTrue(any(item["event"] == "downloader_sync_started" for item in app.get_logs()))
        self.assertTrue(any(item["event"] == "downloader_sync_completed" for item in app.get_logs()))

    def test_folder_with_old_same_number_file_does_not_satisfy_new_seed_file_check(self):
        root = Path(self.directory.name) / "torrent-folder"
        old_dir = root / "ABP-933 old 1080p"
        candidate_dir = root / "ABP-933 new 1080p"
        old_dir.mkdir(parents=True)
        candidate_dir.mkdir()
        old_video = old_dir / "ABP-933 1080p 中文字幕.mp4"
        expected_video = candidate_dir / "ABP-933 1080p 内嵌中文.mp4"
        old_video.write_bytes(b"old external-subtitle release")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "new-embedded-id", "code": "ABP-933", "title": "ABP-933 1080p 内嵌中文", "rank": [1, 2, 1], "seeders": 20, "created": "2026", "metadata_complete": True}
        task = {"content_path": str(candidate_dir), "save_path": str(root)}

        class DirectoryTaskDownloader(FakeDownloader):
            def list_task_files(self, info_hash):
                return [{"name": str(expected_video.relative_to(root)).replace("\\", "/")}]

        downloader = DirectoryTaskDownloader()
        self.assertEqual(app.existing_task_release_in_subscription(task, str(root), "ABP-933", downloader, "hash"), "")
        expected_video.write_bytes(b"new embedded release")
        self.assertEqual(app.existing_task_release_in_subscription(task, str(root), "ABP-933", downloader, "hash"), str(expected_video.resolve()))

    def test_old_same_number_file_does_not_complete_or_clean_pending_seed_upgrade(self):
        root = Path(self.directory.name) / "torrent-folder-upgrade"
        old_dir = root / "ABP-933 old 1080p"
        candidate_dir = root / "ABP-933 new 1080p"
        old_dir.mkdir(parents=True)
        candidate_dir.mkdir()
        old_video = old_dir / "ABP-933 1080p 中文字幕.mp4"
        expected_video = candidate_dir / "ABP-933 1080p 内嵌中文.mp4"
        old_video.write_bytes(b"old release")
        active = {"id": "new-id", "code": "ABP-933", "hash": "existinghash", "state": "upgrading", "owns_task": False,
                  "download_dir": str(root), "progress": 0, "rank": [1, 2, 1]}
        old = {"id": "old-id", "code": "ABP-933", "hash": "oldhash", "state": "completed", "owns_task": True,
               "download_dir": str(root), "rank": [1, 1, 1], "local_existing": True, "local_paths": [str(old_video)]}
        records = {"sub": {"ABP-933": {"code": "ABP-933", "current": old, "pending": active}}}

        class IncompleteDirectoryTask(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.rechecked = []

            def list_tasks(self, hashes=None):
                return {"existinghash": {"complete": True, "progress": 1, "state": "queuedUP",
                    "content_path": str(candidate_dir), "save_path": str(root)}}

            def list_task_files(self, info_hash):
                return [{"name": str(expected_video.relative_to(root)).replace("\\", "/")}]

            def recheck(self, info_hash, download_dir=""):
                self.rechecked.append(info_hash)
                return download_dir

        downloader = IncompleteDirectoryTask()
        results = []
        app.poll_downloader_records(downloader, records["sub"], results, records, "Actress")
        self.assertEqual(active["state"], "downloading")
        self.assertEqual(old["state"], "completed")
        self.assertTrue(old_video.exists())
        self.assertFalse(expected_video.exists())
        self.assertEqual(downloader.rechecked, ["existinghash"])
        self.assertIn("pending", records["sub"]["ABP-933"])

    def test_verified_existing_candidate_is_not_reupgraded_until_file_changes(self):
        root = Path(self.directory.name) / "verified-repeat"
        root.mkdir()
        video = root / "ABP-933 1080p 内嵌中文.mp4"
        video.write_bytes(b"verified candidate file")
        stat = video.stat()
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "new-id", "code": "ABP-933", "title": video.stem, "rank": [1, 2, 1], "seeders": 20, "created": "2026", "metadata_complete": True}
        record = {"code": "ABP-933", "current": {"id": "new-id", "hash": "existinghash", "state": "completed", "owns_task": False,
            "rank": [1, 0, 1], "verified_local_path": str(video), "verified_local_signature": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}}}
        records = {"sub": {"ABP-933": record}}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "scan_local_releases", return_value={"ABP-933": [{"path": str(video), "title": video.name, "rank": [0, 0, 0], "metadata": {}}]}), patch.object(app, "fetch_torrent") as fetch:
            app.process_subscription(subscription, records, {"mteam_token": "token", "debug_mode": True}, downloader, [])
        fetch.assert_not_called()
        self.assertEqual(downloader.added, [])
        self.assertTrue(any("已由本地文件 ID 或记录确认安装" in item["message"] for item in app.get_logs() if item["event"] == "debug_decision"))

    def test_same_mteam_id_search_rank_mismatch_refreshes_detail_before_wash(self):
        root = Path(self.directory.name) / "same-id-rank-mismatch"
        root.mkdir()
        video = root / "ABF-017 mislabeled 4K x264.mp4"
        video.write_bytes(b"1080p local video")
        video.with_suffix(".nfo").write_text("<movie><video><width>1920</width><height>1080</height><codec>AVC</codec></video></movie>", encoding="utf-8")
        stat = video.stat()
        subscription = {"id": "sub", "performer": "凉森玲梦", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "1292971", "code": "ABF-017", "title": "ABF-017 4K x264", "rank": [2, 2, 1],
            "seeders": 10, "created": "2026", "metadata_complete": True}
        local_metadata = {"id": "1285318", "rank": [1, 2, 1], "metadata_complete": True,
            "mteam_rank_version": app.MTEAM_RANK_VERSION, "rank_version": app.LOCAL_MTEAM_RANK_VERSION,
            "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        records = {"sub": {"ABF-017": {
            "code": "ABF-017",
            "current": {"id": "", "code": "ABF-017", "rank": [1, 2, 1], "state": "completed",
                "local_existing": True, "owns_task": False, "local_paths": [str(video)], "download_dir": str(root)},
            "mteam_metadata": {"id": "1292971", "title": candidate["title"], "rank": [1, 2, 1],
                "metadata_complete": True, "mteam_rank_version": app.MTEAM_RANK_VERSION},
            "local_files": {str(video): local_metadata},
        }}}
        detail = {"performer": "凉森玲梦", "resolution": "1080p", "videoCodec": "H.264",
            "labelsNew": ["中字"], "hasChineseSubtitle": False,
            "mediainfo": "Video\nFormat : AVC\nWidth : 1 920 pixels\nHeight : 1 080 pixels"}
        downloader = FakeDownloader("replacement")
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value=detail) as detail_lookup, patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        detail_lookup.assert_called_once_with("1292971", "token", force_refresh=True)
        verification = records["sub"]["ABF-017"]["rank_verification"]
        with patch.object(app.time, "time", return_value=verification["checked_at"] + app.MTEAM_RANK_RECHECK_SECONDS), \
             patch.object(app, "mteam_search", return_value=[candidate]), \
             patch.object(app, "mteam_detail", return_value=detail) as detail_lookup:
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        detail_lookup.assert_called_once_with("1292971", "token", force_refresh=True)
        self.assertEqual(records["sub"]["ABF-017"]["mteam_metadata"]["rank"], [1, 2, 1])
        self.assertNotIn("pending", records["sub"]["ABF-017"])
        self.assertEqual(downloader.added, [])

    def test_same_mteam_id_stale_lower_cache_is_replaced_by_media_info_and_washed(self):
        root = Path(self.directory.name) / "same-id-rank-upgrade"
        root.mkdir()
        video = root / "ABF-017 mislabeled 4K x264.mp4"
        video.write_bytes(b"1080p local video")
        video.with_suffix(".nfo").write_text("<movie><video><width>1920</width><height>1080</height><codec>AVC</codec></video></movie>", encoding="utf-8")
        stat = video.stat()
        subscription = {"id": "sub", "performer": "凉森玲梦", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "1292971", "code": "ABF-017", "title": "ABF-017 4K x264", "rank": [2, 2, 1],
            "seeders": 10, "created": "2026", "metadata_complete": True}
        local_metadata = {"id": "1285318", "rank": [1, 2, 1], "metadata_complete": True,
            "mteam_rank_version": app.MTEAM_RANK_VERSION, "rank_version": app.LOCAL_MTEAM_RANK_VERSION,
            "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        records = {"sub": {"ABF-017": {
            "code": "ABF-017",
            "current": {"id": "", "code": "ABF-017", "rank": [1, 2, 1], "state": "completed",
                "local_existing": True, "owns_task": False, "local_paths": [str(video)], "download_dir": str(root)},
            "mteam_metadata": {"id": "1292971", "title": candidate["title"], "rank": [1, 2, 1],
                "metadata_complete": True, "mteam_rank_version": app.MTEAM_RANK_VERSION},
            "local_files": {str(video): local_metadata},
        }}}
        detail = {"performer": "凉森玲梦", "resolution": "2160p", "videoCodec": "H.264",
            "labelsNew": ["中字"], "hasChineseSubtitle": False,
            "mediainfo": "Video\nFormat : AVC\nWidth : 3 840 pixels\nHeight : 2 160 pixels"}
        downloader = FakeDownloader("replacement")
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value=detail) as detail_lookup, patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        detail_lookup.assert_called_once_with("1292971", "token", force_refresh=True)
        self.assertEqual(records["sub"]["ABF-017"]["mteam_metadata"]["rank"], [2, 2, 1])
        self.assertEqual(records["sub"]["ABF-017"]["pending"]["id"], "1292971")
        self.assertEqual(records["sub"]["ABF-017"]["pending"]["upgrade_reason"], "分辨率：1080p → 4K")
        self.assertEqual(len(downloader.added), 1)

    def test_verified_same_id_file_is_bound_to_local_index_instead_of_requeued(self):
        root = Path(self.directory.name) / "verified-same-id"
        root.mkdir()
        video = root / "ABF-017 4K x264.mp4"
        video.write_bytes(b"verified torrent file")
        stat = video.stat()
        candidate = {"id": "1292971", "code": "ABF-017", "title": video.stem,
            "rank": [2, 2, 1], "seeders": 10, "created": "2026", "metadata_complete": True}
        current = {"id": "1292971", "code": "ABF-017", "rank": [2, 2, 1], "state": "completed",
            "owns_task": False, "download_dir": str(root), "verified_local_path": str(video),
            "verified_local_signature": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}}
        record = {"code": "ABF-017", "current": current}
        records = {"sub": {"ABF-017": record}}
        local_item = {"path": str(video), "title": video.name, "rank": [2, 1, 1], "metadata": {}}
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), \
             patch.object(app, "scan_local_releases", return_value={"ABF-017": [local_item]}), \
             patch.object(app, "cache_local_file_mteam_metadata"), \
             patch.object(app, "_download_existing_local_subtitles"), \
             patch.object(app, "index_subscription_videos", return_value=[]):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(record["local_files"][str(video)]["id"], "1292971")
        self.assertEqual(local_item["rank"], [2, 2, 1])
        self.assertEqual(local_item["rank_source"], "M-Team")
        self.assertEqual(downloader.added, [])
        self.assertTrue(any(entry["event"] == "verified_release_reconciled" for entry in app.get_logs()))

    def test_completed_duplicate_with_only_old_same_number_file_does_not_clean_old_version(self):
        root = Path(self.directory.name) / "duplicate-missing-target"
        root.mkdir()
        old_video = root / "ABF-017 1080p x264 old.mkv"
        new_video = root / "ABF-017 4K 内嵌中文 x264 new.mp4"
        old_video.write_bytes(b"old release")
        subscription = {"id": "sub", "performer": "凉森玲梦", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "new-mteam-id", "code": "ABF-017", "title": new_video.stem, "rank": [2, 2, 1], "seeders": 20, "created": "2026", "metadata_complete": True}

        class MissingDuplicateDownloader(FakeDownloader):
            def add(self, data, title, download_dir):
                return {"hash": "existinghash", "owned": False, "existing_task": {
                    "progress": 1, "complete": True, "state": "queuedUP", "content_path": str(new_video),
                }}

            def list_tasks(self, hashes=None):
                requested = set(hashes or {"existinghash"})
                return {"existinghash": {"progress": 1, "complete": True, "state": "queuedUP", "content_path": str(new_video)}} if "existinghash" in requested else {}

            def recheck(self, info_hash, download_dir=""):
                self.removed.append(("recheck", info_hash, download_dir))
                return download_dir

        downloader = MissingDuplicateDownloader()
        records = {}
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "凉森玲梦"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        record = records["sub"]["ABF-017"]
        self.assertTrue(old_video.exists())
        self.assertFalse(new_video.exists())
        self.assertIn("pending", record)
        self.assertEqual(record["pending"]["state"], "downloading")
        self.assertEqual(downloader.removed, [("recheck", "existinghash", str(root / "ABF-017"))])
        self.assertEqual(results[-1]["state"], "downloading")

    def test_existing_local_number_is_not_downloaded_twice(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        video = root / "IPX-811 4K 中文 x265.mkv"
        video.write_bytes(b"already downloaded")
        video.with_suffix(".nfo").write_text("<movie><video><width>3840</width><height>2160</height><codec>HEVC</codec></video><subtitlelanguage>chi</subtitlelanguage></movie>", encoding="utf-8")
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "new", "code": "IPX-811", "title": "IPX-811 1080p x264", "rank": [1, 1, 1], "seeders": 8, "created": "2026"}
        records = {}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(downloader.added, [])
        self.assertEqual(records["sub"]["IPX-811"]["current"]["state"], "completed")

    def test_local_duplicate_wash_recurses_within_subscription_directory(self):
        root = Path(self.directory.name) / "三上悠亚"
        nested = root / "SSNI-229 1080p 中文字幕 x265"
        nested.mkdir(parents=True)
        better = nested / "SSNI-229-U.ltx.mp4"
        lower = root / "SSNI-229 4K x264-U.ltx.mp4"
        better.write_bytes(b"better")
        lower.write_bytes(b"lower")
        better.with_suffix(".nfo").write_text("<movie><video><width>1920</width><height>1080</height><codec>HEVC</codec></video><subtitlelanguage>chi</subtitlelanguage></movie>", encoding="utf-8")
        lower.with_suffix(".nfo").write_text("<movie><video><width>3840</width><height>2160</height><codec>AVC</codec></video></movie>", encoding="utf-8")
        subscription = {"id": "sub", "performer": "三上悠亚", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertTrue(better.exists())
        self.assertFalse(lower.exists())
        local_wash = next(item for item in app.get_logs() if item["event"] == "local_wash_completed")
        self.assertIn("中文等级：非中文 → 中文字幕；分辨率：4K → 1080p", local_wash["message"])
        self.assertEqual(local_wash["subscription"], "三上悠亚")

    def test_check_auto_binds_each_duplicate_before_local_washing(self):
        root = Path(self.directory.name) / "auto-bind-wash"
        root.mkdir()
        embedded, external = [root / f"MIRD-284 4k x265 {suffix}.mp4" for suffix in ("A", "Z")]
        for video in (embedded, external):
            video.write_bytes(b"video")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        downloader = FileMetadataDownloader(
            {key: {"name": video.name, "save_path": str(root), "content_path": str(video), "complete": True} for key, video in (("first", embedded), ("second", external))},
            {"first": [{"name": embedded.name}], "second": [{"name": external.name}]},
            {"first": ({"comment": "https://kp.m-team.cc/detail/1286124"}, [{"url": "https://tracker.m-team.cc/announce"}]),
             "second": ({"comment": "1280579"}, [{"url": "https://tracker.manfuz.co/announce"}])},
        )
        details = {
            "1286124": {"performer": "Actress", "resolution": "2160p", "videoCodec": "x265", "labelsNew": ["中字"], "hasChineseSubtitle": False},
            "1280579": {"performer": "Actress", "resolution": "2160p", "videoCodec": "x265", "labelsNew": [], "hasChineseSubtitle": True},
        }
        records = {}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", side_effect=lambda identifier, token: details[identifier]) as detail:
            app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, downloader, [])
        self.assertTrue(embedded.exists())
        self.assertFalse(external.exists())
        self.assertEqual(downloader.removed, [("second", True)])
        self.assertEqual(downloader.list_calls, 1)
        self.assertCountEqual(downloader.file_calls, ["first", "second"])
        self.assertEqual(detail.call_count, 2)
        self.assertEqual(records["sub"]["MIRD-284"]["local_files"][str(embedded)]["id"], "1286124")
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("SELECT mteam_id FROM local_video_files").fetchall(), [("1286124",)])

    def test_local_wash_prefers_bound_version_after_qbittorrent_id_lookup(self):
        for lookup in ("no_match", "error", "conflict"):
            with self.subTest(lookup=lookup):
                root = Path(self.directory.name) / lookup
                root.mkdir()
                bound = root / "DSOD-060 1080p x264.mp4"
                unbound = root / "DSOD-060 4K 内嵌中文 x265.mp4"
                for path in (bound, unbound):
                    path.write_bytes(b"video")
                sidecar = unbound.with_suffix(".nfo")
                sidecar.write_text("<movie/>", encoding="utf-8")
                subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
                tasks = {"bound": bound, "unbound": unbound}
                if lookup == "conflict":
                    tasks["second"] = unbound
                tracker = [{"url": "https://tracker.m-team.cc/announce"}]
                metadata = {
                    "bound": ({"comment": "1286124"}, tracker),
                    "unbound": ({"comment": "1280579" if lookup == "conflict" else ""}, tracker),
                    "second": ({"comment": "1283711"}, tracker),
                }
                downloader = FileMetadataDownloader(
                    {key: {"name": path.name, "save_path": str(root), "content_path": str(path), "complete": True}
                     for key, path in tasks.items()},
                    {key: [{"name": path.name}] for key, path in tasks.items()},
                    metadata,
                )

                def read_metadata(info_hash):
                    if lookup == "error" and info_hash == "unbound":
                        raise app.AppError("qBittorrent 暂时不可用")
                    return metadata[info_hash]

                detail = {"resolution": "1080p", "videoCodec": "x264", "labelsNew": [], "hasChineseSubtitle": False}
                with patch.object(downloader, "task_mteam_metadata", side_effect=read_metadata), \
                     patch.object(app, "mteam_search", return_value=[]), \
                     patch.object(app, "mteam_detail", return_value=detail), \
                     patch.object(app, "_download_existing_local_subtitles"):
                    app.process_subscription(
                        subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": True}, downloader, [],
                    )
                self.assertTrue(bound.is_file())
                if lookup == "no_match":
                    self.assertFalse(unbound.exists())
                    self.assertFalse(sidecar.exists())
                    self.assertEqual(downloader.removed, [("unbound", True)])
                    log = next(item for item in app.get_logs() if item["event"] == "local_wash_completed")
                    self.assertIn("补绑后仍无逐文件 M-Team ID，优先保留已绑定版本", log["message"])
                else:
                    self.assertTrue(unbound.is_file())
                    self.assertTrue(sidecar.is_file())
                    self.assertEqual(downloader.removed, [])

    def test_check_auto_binds_single_file_without_wash_or_duplicate_download(self):
        root = Path(self.directory.name) / "auto-bind-single"
        root.mkdir()
        video = root / "SSNI-618.mp4"
        video.write_bytes(b"video")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription])
        downloader = FileMetadataDownloader(
            {"hash": {"name": video.name, "save_path": str(root), "content_path": str(video)}},
            {"hash": [{"name": video.name}]},
            {"hash": ({"comment": "1283711"}, [{"url": "https://tracker.m-team.cc/announce"}])},
        )
        records = {}
        candidate = {"id": "1283711", "code": "SSNI-618", "title": "SSNI-618", "rank": [1, 2, 2], "seeders": 1, "created": "2026", "metadata_complete": True}
        detail = {"performer": "Actress", "resolution": "1080p", "videoCodec": "x265", "labelsNew": ["中字"]}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value=detail), patch.object(app, "fetch_torrent") as fetch, patch.object(app, "mteam_subtitle_download") as subtitle:
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        record = records["sub"]["SSNI-618"]
        self.assertEqual(record["local_files"][str(video)]["id"], "1283711")
        self.assertEqual(record["local_files"][str(video)]["id_source"], "qbittorrent_file")
        self.assertEqual(record["current"]["rank"], [1, 2, 2])
        self.assertEqual(downloader.added, [])
        fetch.assert_not_called()
        subtitle.assert_not_called()

    def test_auto_bind_leaves_existing_ids_and_avoids_downloader_requests_when_complete(self):
        root = Path(self.directory.name) / "auto-bind-complete"
        root.mkdir()
        video = root / "SSNI-618.mp4"
        video.touch()
        records = {"SSNI-618": {"local_files": {str(video): {"id": "1283711", "rank": [1, 2, 2]}}}}
        downloader = FileMetadataDownloader({}, {}, {})
        app.bind_missing_local_mteam_ids({"performer": "Actress"}, app.scan_local_releases(str(root)), records, downloader)
        self.assertEqual(downloader.list_calls, 0)
        self.assertEqual(records["SSNI-618"]["local_files"][str(video)]["id"], "1283711")

    def test_auto_bind_reuses_qb_file_and_comment_cache_within_one_round(self):
        root = Path(self.directory.name) / "auto-bind-cache"
        root.mkdir()
        videos = [root / f"SSNI-{number}.mp4" for number in (618, 619)]
        for video in videos:
            video.touch()
        downloader = FileMetadataDownloader(
            {"hash": {"name": "合集", "save_path": str(root.parent), "content_path": str(root)}},
            {"hash": [{"name": f"{root.name}/{video.name}"} for video in videos]},
            {"hash": ({"comment": "1283711"}, [{"url": "https://tracker.m-team.cc/announce"}])},
        )
        scanned = app.scan_local_releases(str(root))
        records, cache = {}, {}
        for code in ("SSNI-618", "SSNI-619"):
            app.bind_missing_local_mteam_ids({"performer": "Actress"}, {code: scanned[code]}, records, downloader, cache)
        self.assertEqual(downloader.list_calls, 1)
        self.assertEqual(downloader.file_calls, ["hash"])
        self.assertEqual(downloader.metadata_calls, ["hash"])
        self.assertEqual({record["local_files"][str(video)]["id"] for record, video in zip(records.values(), videos)}, {"1283711"})

    def test_auto_bind_rejects_untrusted_wrong_path_and_conflicting_torrents(self):
        root = Path(self.directory.name) / "auto-bind-rejected"
        root.mkdir()
        videos = [root / f"SSNI-{number}.mp4" for number in (618, 619, 620)]
        for video in videos:
            video.touch()
        first, second, third = videos
        downloader = FileMetadataDownloader(
            {key: {"name": video.name, "save_path": str(root), "content_path": str(video)} for key, video in (("untrusted", first), ("wrongpath", second), ("conflict1", third), ("conflict2", third))},
            {"untrusted": [{"name": first.name}], "wrongpath": [{"name": f"elsewhere/{second.name}"}], "conflict1": [{"name": third.name}], "conflict2": [{"name": third.name}]},
            {"untrusted": ({"comment": "1283711"}, [{"url": "https://tracker.example.org/announce"}]),
             "conflict1": ({"comment": "1283712"}, [{"url": "https://tracker.m-team.cc/announce"}]),
             "conflict2": ({"comment": "1283713"}, [{"url": "https://tracker.manfuz.co/announce"}])},
        )
        records = {}
        app.bind_missing_local_mteam_ids({"performer": "Actress"}, app.scan_local_releases(str(root)), records, downloader)
        self.assertEqual(records, {})
        self.assertNotIn("wrongpath", downloader.metadata_calls)

    def test_local_wash_uses_individual_mteam_grades_before_deleting(self):
        root = Path(self.directory.name) / "metadata-before-wash"
        root.mkdir()
        embedded = root / "MIRD-284 4k x265 A.mp4"
        external = root / "MIRD-284 4k x265 Z.mp4"
        embedded.write_bytes(b"embedded video")
        external.write_bytes(b"external video")
        embedded_nfo = embedded.with_suffix(".nfo")
        external_subtitle = external.with_suffix(".srt")
        embedded_nfo.write_text("<movie/>", encoding="utf-8")
        external_subtitle.write_text("subtitle", encoding="utf-8")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        records = {"sub": {"MIRD-284": {"local_files": {
            str(embedded): {"id": "111", "rank": [2, 0, 2]},
            str(external): {"id": "222", "rank": [2, 0, 2]},
        }}}}
        details = {
            "111": {"performer": "Actress", "resolution": "2160p", "videoCodec": "x265", "labelsNew": ["中字"], "hasChineseSubtitle": False},
            "222": {"performer": "Actress", "resolution": "2160p", "videoCodec": "x265", "labelsNew": [], "hasChineseSubtitle": True},
        }
        class MatchingDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"embeddedhash": {"complete": True, "content_path": str(embedded)},
                    "externalhash": {"complete": True, "content_path": str(external)}}

        downloader = MatchingDownloader()
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", side_effect=lambda identifier, token: details[identifier]) as detail, patch.object(app, "_download_existing_local_subtitles"):
            app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, downloader, [])
        self.assertTrue(embedded.exists())
        self.assertFalse(external.exists())
        self.assertTrue(embedded_nfo.exists())
        self.assertFalse(external_subtitle.exists())
        self.assertEqual(downloader.removed, [("externalhash", True)])
        self.assertEqual({call.args[0] for call in detail.call_args_list}, {"111", "222"})
        log = next(item for item in app.get_logs() if item["event"] == "local_wash_completed")
        self.assertIn("中文等级：中文字幕 → 内嵌中文", log["message"])
        self.assertIn("M-Team ID 111", log["message"])
        self.assertIn("M-Team ID 222", log["message"])
        self.assertNotIn("版本等级相同", log["message"])

    def test_local_wash_reuses_complete_file_cache_and_never_uses_number_level_rank(self):
        root = Path(self.directory.name) / "cached-wash"
        root.mkdir()
        embedded = root / "MIRD-284 4k x265 A.mp4"
        external = root / "MIRD-284 4k x265 Z.mp4"
        embedded.write_bytes(b"embedded video")
        external.write_bytes(b"external video")
        files = {}
        for path, identifier, rank in ((embedded, "111", [2, 2, 2]), (external, "222", [2, 1, 2])):
            stat = path.stat()
            files[str(path)] = {"id": identifier, "rank": rank, "metadata_complete": True,
                "mteam_rank_version": app.MTEAM_RANK_VERSION, "rank_version": app.LOCAL_MTEAM_RANK_VERSION,
                "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        records = {"sub": {"MIRD-284": {"local_files": files,
            "mteam_metadata": {"id": "999", "rank": [2, 1, 2]}}}}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", side_effect=AssertionError("complete cache should be reused")), patch.object(app, "_download_existing_local_subtitles"):
            app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertTrue(embedded.exists())
        self.assertFalse(external.exists())

    def test_local_wash_keeps_entire_group_when_mteam_verification_fails(self):
        root = Path(self.directory.name) / "failed-wash"
        root.mkdir()
        first = root / "MIRD-284 4k x265 A.mp4"
        second = root / "MIRD-284 4k x265 Z.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        records = {"sub": {"MIRD-284": {"local_files": {str(first): {"id": "111"}, str(second): {"id": "222"}}}}}
        failures = [app.AppError("详情接口失败"), {"performer": "Actress", "labelsNew": ["中字"]}]
        for failure in failures:
            with self.subTest(failure=failure):
                kwargs = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", **kwargs), patch.object(app, "_download_existing_local_subtitles"):
                    downloader = FakeDownloader()
                    app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, downloader, [])
                self.assertTrue(first.exists())
                self.assertTrue(second.exists())
                self.assertEqual(downloader.removed, [])
        self.assertTrue(any(item["event"] == "local_wash_skipped" for item in app.get_logs()))

    def test_local_wash_does_not_assign_one_number_level_id_to_duplicate_files(self):
        root = Path(self.directory.name) / "unbound-wash"
        root.mkdir()
        first = root / "MIRD-284 4k x265 A.mp4"
        second = root / "MIRD-284 4k x265 Z.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        records = {"sub": {"MIRD-284": {"mteam_metadata": {"id": "999", "rank": [2, 2, 2]}}}}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "_download_existing_local_subtitles"):
            app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    def test_local_wash_rate_limit_does_not_delete_files(self):
        root = Path(self.directory.name) / "limited-wash"
        root.mkdir()
        first = root / "MIRD-284 4k x265 A.mp4"
        second = root / "MIRD-284 4k x265 Z.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root)}
        records = {"sub": {"MIRD-284": {"local_files": {str(first): {"id": "111"}, str(second): {"id": "222"}}}}}
        with patch.object(app, "mteam_search", return_value=[]), \
             patch.object(app, "mteam_detail", side_effect=app.MTeamRateLimitError("限流")):
            with self.assertRaises(app.MTeamRateLimitError):
                app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    def test_local_wash_reads_each_directory_owner_metadata_without_cross_performer_comparison(self):
        root = Path(self.directory.name)
        own_dir, other_dir, unrelated_dir = [root / name for name in ("own", "same-performer", "other-performer")]
        for directory in (own_dir, other_dir, unrelated_dir):
            directory.mkdir()
        embedded = other_dir / "MIRD-284 4k x265 A.mp4"
        external = other_dir / "MIRD-284 4k x265 Z.mp4"
        unrelated = unrelated_dir / "MIRD-284 4k x265 A.mp4"
        for video in (embedded, external, unrelated):
            video.write_bytes(b"video")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(own_dir)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [subscription,
            {"id": "same", "performer": "Actress", "download_dir": str(other_dir)},
            {"id": "different", "performer": "Different", "download_dir": str(unrelated_dir)}])
        files = {}
        for video, identifier, rank in ((embedded, "111", [2, 2, 2]), (external, "222", [2, 1, 2])):
            stat = video.stat()
            files[str(video)] = {"id": identifier, "rank": rank, "metadata_complete": True,
                "mteam_rank_version": app.MTEAM_RANK_VERSION, "rank_version": app.LOCAL_MTEAM_RANK_VERSION,
                "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        records = {"sub": {}, "same": {"MIRD-284": {"local_files": files}},
            "different": {"MIRD-284": {"local_files": {str(unrelated): {"id": "999", "rank": [2, 2, 2]}}}}}
        with patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", side_effect=AssertionError("cached file metadata is sufficient")):
            app.process_subscription(subscription, records, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertTrue(embedded.exists())
        self.assertFalse(external.exists())
        self.assertTrue(unrelated.exists())

    def test_local_duplicate_wash_removes_matching_downloader_task_and_sidecars(self):
        root = Path(self.directory.name) / "三上悠亚"
        root.mkdir()
        better = root / "SSNI-229 4K 内嵌中文 x265.mp4"
        lower = root / "SSNI-229 1080p 中文字幕 x264.mp4"
        better.write_bytes(b"better")
        lower.write_bytes(b"lower")
        nfo = lower.with_suffix(".nfo")
        subtitle = lower.with_name(lower.stem + ".zh.srt")
        nfo.write_text("metadata", encoding="utf-8")
        subtitle.write_text("subtitle", encoding="utf-8")

        class MatchingDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"oldhash": {"complete": True, "content_path": str(lower)}}

        records = {"sub": {"SSNI-229": {"current": {"hash": "oldhash"}}}}
        downloader = MatchingDownloader()
        releases = app.scan_local_releases(str(root))
        remaining = app.wash_local_duplicate_releases(str(root), releases, "三上悠亚", downloader, downloader.list_tasks(), records)

        self.assertEqual(remaining["SSNI-229"], [next(item for item in releases["SSNI-229"] if item["path"] == str(better))])
        self.assertTrue(better.exists())
        self.assertFalse(lower.exists())
        self.assertFalse(nfo.exists())
        self.assertFalse(subtitle.exists())
        self.assertEqual(downloader.removed, [("oldhash", True)])
        self.assertNotIn("current", records["sub"]["SSNI-229"])

    def test_local_duplicate_wash_matches_task_by_torrent_file_list_when_content_path_differs(self):
        root = Path(self.directory.name) / "torrent-file-match"
        root.mkdir()
        better = root / "SSNI-229 4K 内嵌中文 x265.mp4"
        lower = root / "SSNI-229 1080p 中文字幕 x264.mp4"
        better.write_bytes(b"better")
        lower.write_bytes(b"lower")

        class FileListDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"oldhash": {
                    "name": "SSNI-229 torrent",
                    "complete": True,
                    "content_path": str(root / "stale-location" / lower.name),
                    "save_path": str(root),
                }}

            def list_task_files(self, info_hash):
                self.file_list_hash = info_hash
                return [{"name": lower.name, "size": lower.stat().st_size}]

        downloader = FileListDownloader()
        releases = app.scan_local_releases(str(root))
        app.wash_local_duplicate_releases(
            str(root), releases, "Actress", downloader, downloader.list_tasks(), {}
        )

        self.assertEqual(downloader.file_list_hash, "oldhash")
        self.assertEqual(downloader.removed, [("oldhash", True)])
        self.assertFalse(lower.exists())
        self.assertTrue(better.exists())

    def test_local_wash_keeps_downloader_task_pointing_to_retained_video(self):
        root = Path(self.directory.name) / "bound-task-path"
        root.mkdir()
        retained = root / "DSOD-060 1080p x264.mp4"
        duplicate = root / "DSOD-060 4K 内嵌中文 x265.mp4"
        retained.write_bytes(b"retained video")
        duplicate.write_bytes(b"duplicate video")
        releases = app.scan_local_releases(str(root))
        next(item for item in releases["DSOD-060"] if Path(item["path"]) == retained)["mteam_id"] = "1286124"
        downloader = FakeDownloader()
        tasks = {"storedhash": {"complete": True, "content_path": str(retained)}}
        with patch.object(app, "local_video_torrent_hashes", return_value=["storedhash"]):
            app.wash_local_duplicate_releases(str(root), releases, "Actress", downloader, tasks)
        self.assertTrue(retained.is_file())
        self.assertFalse(duplicate.exists())
        self.assertEqual(downloader.removed, [])

    def test_local_duplicate_wash_keeps_files_when_downloader_task_is_shared(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        better = root / "SSNI-229 4K 内嵌中文 x265.mp4"
        lower = root / "SSNI-229 1080p 中文字幕 x264.mp4"
        better.write_bytes(b"better")
        lower.write_bytes(b"lower")

        class MatchingDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"sharedhash": {"complete": True, "content_path": str(lower)}}

        records = {
            "one": {"SSNI-229": {"current": {"hash": "sharedhash"}}},
            "two": {"SSNI-229": {"current": {"hash": "sharedhash"}}},
        }
        downloader = MatchingDownloader()
        releases = app.scan_local_releases(str(root))
        remaining = app.wash_local_duplicate_releases(str(root), releases, "Actress", downloader, downloader.list_tasks(), records)

        self.assertTrue(lower.exists())
        self.assertEqual(len(remaining["SSNI-229"]), 2)
        self.assertEqual(downloader.removed, [])
        failure = next(item for item in app.get_logs() if item["event"] == "local_wash_failed")
        self.assertIn("多个订阅记录共用", failure["message"])

    def test_local_duplicate_wash_keeps_files_when_downloader_removal_fails(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        better = root / "SSNI-229 4K 内嵌中文 x265.mp4"
        lower = root / "SSNI-229 1080p 中文字幕 x264.mp4"
        better.write_bytes(b"better")
        lower.write_bytes(b"lower")

        class FailingDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"oldhash": {"complete": True, "content_path": str(lower)}}

            def remove(self, info_hash, delete_data=True):
                raise app.AppError("downloader unavailable")

        downloader = FailingDownloader()
        releases = app.scan_local_releases(str(root))
        remaining = app.wash_local_duplicate_releases(str(root), releases, "Actress", downloader, downloader.list_tasks(), {})

        self.assertTrue(lower.exists())
        self.assertEqual(len(remaining["SSNI-229"]), 2)

    def test_local_duplicate_wash_prefers_x265_over_x264(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        first = root / "SSNI-229 1080p 中文字幕 x264-A.mp4"
        second = root / "SSNI-229 1080p 中文字幕 x265-B.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": False}, FakeDownloader(), [])
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())

    def test_local_duplicate_wash_removes_one_file_when_all_rank_dimensions_match(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        first = root / "SSNI-229 1080p 中文字幕 x265-A.mp4"
        second = root / "SSNI-229 1080p 中文字幕 x265-B.mp4"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        sidecar = first.with_suffix(".srt")
        sidecar.write_text("subtitle", encoding="utf-8")
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        with patch.object(app, "mteam_search", return_value=[]):
            app.process_subscription(subscription, {}, {"mteam_token": "token", "local_multi_disk_wash": True}, FakeDownloader(), [])
        self.assertFalse(first.exists())
        self.assertFalse(sidecar.exists())
        self.assertTrue(second.exists())
        log = next(item for item in app.get_logs() if item["event"] == "local_wash_completed")
        self.assertIn("版本等级相同", log["message"])

    def test_other_subscription_local_number_is_hardlinked_and_higher_candidate_is_queued_for_wash(self):
        root = Path(self.directory.name)
        source_dir = root / "source-subscription"
        target_dir = root / "target-subscription"
        source_dir.mkdir()
        target_dir.mkdir()
        source = source_dir / "IPX-811 1080p 中文字幕 x264.mkv"
        subtitle = source.with_suffix(".srt")
        nfo = source.with_suffix(".nfo")
        source.write_bytes(b"video bytes")
        subtitle.write_text("subtitle", encoding="utf-8")
        nfo.write_text("<movie><title>IPX-811</title><fileinfo><streamdetails><video><width>1920</width><height>1080</height><codec>x264</codec></video></streamdetails></fileinfo></movie>", encoding="utf-8")
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "source", "performer": "Co-star A", "download_dir": str(source_dir)},
            {"id": "target", "performer": "Co-star B", "download_dir": str(target_dir)},
        ])
        app.index_subscription_videos("source", app.scan_local_releases(str(source_dir)), {})
        candidate = {"id": "1289514", "code": "IPX-811", "title": "IPX-811 4K 内嵌中文 x265", "rank": [2, 2, 2], "seeders": 20, "created": "2026", "metadata_complete": True}
        downloader = FakeDownloader()
        records = {}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "Co-star A, Co-star B"}), patch.object(app, "fetch_torrent") as fetch:
            app.process_subscription(app.list_subscriptions()[1], records, {"mteam_token": "token"}, downloader, [])
        fetch.assert_called_once_with("1289514", "token")
        self.assertEqual(len(downloader.added), 1)
        target_video = target_dir / "IPX-811" / source.name
        self.assertTrue(target_video.exists())
        self.assertEqual(source.stat().st_ino, target_video.stat().st_ino)
        self.assertEqual((target_video.parent / subtitle.name).stat().st_ino, subtitle.stat().st_ino)
        self.assertEqual((target_video.parent / nfo.name).stat().st_ino, nfo.stat().st_ino)
        target_record = records["target"]["IPX-811"]
        self.assertEqual(target_record["pending"]["shared_subscription_ids"], ["source"])
        self.assertEqual(target_record["pending"]["rank"], [2, 2, 2])
        self.assertTrue(target_record["current"]["local_existing"])
        self.assertIn(str(target_video), target_record["current"]["local_paths"])
        self.assertIn(str(source), target_record["current"]["local_paths"])
        self.assertEqual(target_record["current"]["rank"], [1, 1, 1])
        app.remove_local_releases([str(target_video)], str(target_dir), "IPX-811")
        self.assertTrue(source.exists())
        self.assertTrue(subtitle.exists())
        self.assertTrue(nfo.exists())
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("SELECT subscription_id, code FROM local_videos ORDER BY subscription_id").fetchall(), [("source", "IPX-811"), ("target", "IPX-811")])

    def test_local_video_index_exposes_hardlink_count(self):
        root = Path(self.directory.name) / "hardlink-index"
        root.mkdir()
        original = root / "SSIS-698.mkv"
        linked = root / "SSIS-698-linked.mkv"
        original.write_bytes(b"same underlying video")
        os.link(original, linked)
        rows = app.index_subscription_videos("hardlinks", app.scan_local_releases(str(root)), {})
        counts = {Path(item["path"]).name: item["hardlink_count"] for row in rows for item in row["files"]}
        self.assertEqual(counts, {original.name: 2, linked.name: 2})

    def test_hardlink_path_endpoint_returns_only_indexed_paths_to_same_inode(self):
        root = Path(self.directory.name) / "hardlink-paths"
        first_dir = root / "first"
        second_dir = root / "second"
        first_dir.mkdir(parents=True)
        second_dir.mkdir()
        first = first_dir / "SSIS-698.mkv"
        second = second_dir / "SSIS-698-linked.mkv"
        unrelated = second_dir / "SSIS-698-other.mkv"
        first.write_bytes(b"shared inode")
        os.link(first, second)
        unrelated.write_bytes(b"different inode")
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "first", "performer": "A", "download_dir": str(first_dir)},
            {"id": "second", "performer": "B", "download_dir": str(second_dir)},
        ])
        app.index_subscription_videos("first", app.scan_local_releases(str(first_dir)), {})
        app.index_subscription_videos("second", app.scan_local_releases(str(second_dir)), {})
        self.assertEqual(app.get_subscription_video_hardlinks("first", "SSIS-698", str(first)), {
            "paths": sorted([str(first.resolve()), str(second.resolve())]), "count": 2,
        })

    def test_other_subscription_indexed_number_with_missing_file_is_not_reused(self):
        root = Path(self.directory.name)
        source_dir = root / "source"
        target_dir = root / "target"
        source_dir.mkdir()
        target_dir.mkdir()
        source = source_dir / "IPX-811 1080p x264.mkv"
        source.write_bytes(b"gone before reuse")
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "source", "performer": "Co-star A", "download_dir": str(source_dir)},
            {"id": "target", "performer": "Co-star B", "download_dir": str(target_dir)},
        ])
        app.index_subscription_videos("source", app.scan_local_releases(str(source_dir)), {})
        source.unlink()
        candidate = {"id": "1289514", "code": "IPX-811", "title": "IPX-811 1080p x264", "rank": [1, 1, 1], "seeders": 20, "created": "2026", "metadata_complete": True}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "Co-star B"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(app.list_subscriptions()[1], {}, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(len(downloader.added), 1)
        self.assertFalse((target_dir / source.name).exists())
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM local_video_files WHERE subscription_id = 'source'").fetchone()[0], 0)

    def test_other_subscription_reuse_still_validates_mteam_performer(self):
        root = Path(self.directory.name)
        source_dir = root / "source"
        target_dir = root / "target"
        source_dir.mkdir()
        target_dir.mkdir()
        source = source_dir / "IPX-811 1080p x264.mkv"
        source.write_bytes(b"video")
        app.write_json(app.SUBSCRIPTIONS_FILE, [
            {"id": "source", "performer": "Co-star A", "download_dir": str(source_dir)},
            {"id": "target", "performer": "Co-star B", "download_dir": str(target_dir)},
        ])
        app.index_subscription_videos("source", app.scan_local_releases(str(source_dir)), {})
        candidate = {"id": "1289514", "code": "IPX-811", "title": "IPX-811 1080p x264", "rank": [1, 1, 1], "seeders": 20, "created": "2026", "metadata_complete": True}
        downloader = FakeDownloader()
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "Unrelated Actress"}), patch.object(app, "fetch_torrent") as fetch:
            app.process_subscription(app.list_subscriptions()[1], {}, {"mteam_token": "token"}, downloader, results)
        fetch.assert_not_called()
        self.assertEqual(downloader.added, [])
        self.assertFalse((target_dir / source.name).exists())
        self.assertEqual(results[0]["state"], "skipped")

    def test_other_subscription_reuse_refuses_cross_filesystem_copy(self):
        root = Path(self.directory.name)
        source_dir = root / "source"
        target_dir = root / "target"
        source_dir.mkdir()
        target_dir.mkdir()
        source = source_dir / "IPX-811 1080p x264.mkv"
        source.write_bytes(b"video")
        with patch.object(app.os, "link", side_effect=OSError(app.errno.EXDEV, "cross-device link")):
            with self.assertRaisesRegex(app.AppError, "为避免整文件复制"):
                app.link_local_release_to_subscription(str(source), str(target_dir), "IPX-811")
        target = target_dir / source.name
        self.assertFalse(target.exists())
        self.assertTrue(source.exists())

    def test_failed_upgrade_submission_keeps_existing_release(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        old = {"id": "old", "code": "IPX-811", "title": "IPX-811 1080p x264", "rank": [1, 0, 1], "hash": "oldhash", "state": "completed"}
        candidate = {"id": "new", "code": "IPX-811", "title": "IPX-811 4K 中文 x265", "rank": [2, 1, 2], "seeders": 8, "created": "2026"}
        records = {"sub": {"IPX-811": {"code": "IPX-811", "current": old}}}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "fetch_torrent", side_effect=app.AppError("temporary failure")), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertIs(records["sub"]["IPX-811"]["current"], old)
        self.assertNotIn("pending", records["sub"]["IPX-811"])
        self.assertEqual(downloader.removed, [])

    def test_same_tracked_mteam_id_is_redownloaded_when_its_file_is_gone_and_local_rank_is_lower(self):
        root = Path(self.directory.name) / "restore-embedded"
        root.mkdir()
        external = root / "MIRD-284 4k x265.mkv"
        external.write_bytes(b"external subtitles release")
        stat = external.stat()
        candidate = {"id": "1286124", "code": "MIRD-284", "title": "MIRD-284 4K 内嵌中文 x265", "rank": [2, 2, 2], "seeders": 20, "created": "2026", "metadata_complete": True}
        subscription = {"id": "restore", "performer": "Actress", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        old_current = {"id": "1286124", "code": "MIRD-284", "title": "MIRD-284 4K 内嵌中文 x265", "rank": [2, 2, 2], "hash": "old-embedded-hash", "state": "completed"}
        file_metadata = {"id": "1280579", "title": "MIRD-284 4K 中文字幕 x265", "rank": [2, 1, 2], "metadata_complete": True,
            "mteam_rank_version": app.MTEAM_RANK_VERSION, "rank_version": app.LOCAL_MTEAM_RANK_VERSION, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        records = {"restore": {"MIRD-284": {"code": "MIRD-284", "current": old_current,
            "mteam_metadata": {"id": "1286124", "title": candidate["title"], "rank": [2, 2, 2], "metadata_complete": True, "mteam_rank_version": app.MTEAM_RANK_VERSION},
            "local_files": {str(external): file_metadata}}}}
        downloader = FakeDownloader("new-embedded-hash")
        detail = {"performer": "Actress", "resolution": "2160p", "videoCodec": "x265", "labelsNew": ["中字"], "hasChineseSubtitle": False}
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value=detail), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(len(downloader.added), 1)
        self.assertTrue(external.exists())
        self.assertEqual(records["restore"]["MIRD-284"]["pending"]["id"], "1286124")
        self.assertEqual(records["restore"]["MIRD-284"]["pending"]["upgrade_reason"], "中文等级：中文字幕 → 内嵌中文")

    def test_unknown_existing_rank_never_triggers_automatic_replacement(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        old = {"id": "old", "code": "SSIS-181", "title": "SSIS-181", "rank": [0, 0, 0], "hash": "oldhash", "state": "completed"}
        candidate = {"id": "new", "code": "SSIS-181", "title": "SSIS-181 外挂中字", "rank": [2, 1, 2], "seeders": 8, "created": "2026"}
        records = {"sub": {"SSIS-181": {"code": "SSIS-181", "current": old}}}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "scan_local_releases", return_value={}):
            results = []
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
        self.assertEqual(downloader.added, [])
        self.assertNotIn("pending", records["sub"]["SSIS-181"])
        self.assertIn("等级未知", results[0]["message"])

    def test_unknown_existing_rank_is_fetched_from_stored_mteam_id_before_washing(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        old = {"id": "1289514", "code": "SSIS-181", "title": "SSIS-181", "rank": [0, 0, 0], "hash": "oldhash", "state": "completed"}
        cached = {"id": "1289514", "title": "SSIS-181", "rank": [0, 0, 0], "metadata_complete": False}
        candidate = {"id": "1287499", "code": "SSIS-181", "title": "SSIS-181 1080p 中文字幕", "rank": [1, 1, 1], "seeders": 8, "created": "2026", "metadata_complete": True}
        records = {"sub": {"SSIS-181": {"code": "SSIS-181", "current": old, "mteam_metadata": cached}}}
        detail_data = {"performer": "Actress", "labelsNew": [{"name": "中字", "color": "red"}], "resolution": "2160p", "videoCodec": "H.265(x265/HEVC)"}
        downloader = FakeDownloader()

        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value=detail_data) as detail, patch.object(app, "fetch_torrent") as fetch, patch.object(app, "scan_local_releases", return_value={}):
            results = []
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)

        detail.assert_called_once_with("1289514", "token")
        fetch.assert_not_called()
        self.assertEqual(downloader.added, [])
        self.assertEqual(old["rank"], [2, 2, 2])
        self.assertEqual(records["sub"]["SSIS-181"]["mteam_metadata"]["rank"], [2, 2, 2])
        self.assertFalse(any("等级未知" in result.get("message", "") for result in results))

    def test_unknown_local_release_is_removed_after_known_upgrade_completes(self):
        root = Path(self.directory.name) / "videos"
        root.mkdir()
        old_path = root / "SSIS-419.mkv"
        old_path.write_bytes(b"unknown old video")
        old_nfo = old_path.with_suffix(".nfo")
        old_subtitle = root / "SSIS-419.zh.srt"
        old_nfo.write_text("unknown metadata", encoding="utf-8")
        old_subtitle.write_text("subtitle", encoding="utf-8")
        subscription = {"id": "sub", "performer": "三上悠亚", "keywords": "", "download_dir": str(root), "wash_enabled": True}
        old = {"id": "", "code": "SSIS-419", "title": old_path.name, "rank": [0, 0, 0], "hash": "", "state": "completed", "local_existing": True, "local_paths": [str(old_path)], "local_roots": [str(root)], "download_dir": str(root)}
        records = {"sub": {"SSIS-419": {"code": "SSIS-419", "current": old}}}
        candidate = {"id": "1287499", "code": "SSIS-419", "title": "SSIS-419 1080p 中文字幕", "rank": [1, 1, 1], "seeders": 8, "created": "2026", "metadata_complete": True}
        downloader = FakeDownloader("betterhash")
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "三上悠亚"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={"SSIS-419": [{"path": str(old_path), "title": old_path.name, "rank": [0, 0, 0], "metadata": {}}]}):
            results = []
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)
            self.assertIn("pending", records["sub"]["SSIS-419"])
            self.assertTrue(old_path.exists())
            downloader.complete = True
            app.poll_downloader_records(downloader, records["sub"], [])

        self.assertFalse(old_path.exists())
        self.assertFalse(old_nfo.exists())
        self.assertFalse(old_subtitle.exists())
        self.assertEqual(records["sub"]["SSIS-419"]["current"]["hash"], "betterhash")

    def test_local_higher_rank_prevents_washing_to_lower_candidate(self):
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": "/video", "wash_enabled": True}
        old = {"id": "old", "code": "SSIS-181", "title": "SSIS-181", "rank": [0, 0, 0], "hash": "oldhash", "state": "completed"}
        candidate = {"id": "new", "code": "SSIS-181", "title": "SSIS-181 外挂中字", "rank": [2, 1, 2], "seeders": 8, "created": "2026"}
        records = {"sub": {"SSIS-181": {"code": "SSIS-181", "current": old}}}
        local = {"SSIS-181": [{"path": "/video/SSIS-181.mkv", "title": "SSIS-181 内嵌中字", "rank": [2, 2, 2], "metadata": {}}]}
        downloader = FakeDownloader()
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "scan_local_releases", return_value=local):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, [])
        self.assertEqual(downloader.added, [])
        self.assertEqual(old["rank"], [2, 2, 2])
        self.assertNotIn("pending", records["sub"]["SSIS-181"])

    def test_shared_old_task_is_not_removed_until_other_subscription_replaces_it(self):
        old = {"hash": "shared", "rank": [1, 0, 1], "title": "old", "state": "completed", "owns_task": True}
        shared = {"hash": "shared", "rank": [1, 0, 1], "title": "old", "state": "completed", "owns_task": False}
        first = {"current": old, "pending": {"hash": "new-a", "rank": [2, 1, 2], "title": "new A", "state": "downloading"}}
        second = {"current": shared}
        records = {"one": {"IPX-811": first}, "two": {"IPX-811": second}}

        class CompleteDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"new-a": {"progress": 1, "complete": True}}

        downloader = CompleteDownloader()
        app.poll_downloader_records(downloader, records["one"], [], records)
        self.assertEqual(downloader.removed, [])
        self.assertTrue(shared["owns_task"])

        second["pending"] = {"hash": "new-b", "rank": [2, 1, 2], "title": "new B", "state": "downloading"}
        class CompleteSecondDownloader(FakeDownloader):
            def list_tasks(self, hashes=None):
                return {"new-b": {"progress": 1, "complete": True}}

        second_downloader = CompleteSecondDownloader()
        app.poll_downloader_records(second_downloader, records["two"], [], records)
        self.assertEqual(second_downloader.removed, [("shared", True)])

    def test_shared_completed_torrent_is_hardlinked_into_subscription_folder(self):
        source_root = Path(self.directory.name) / "source"
        source = source_root / "release"
        source.mkdir(parents=True)
        source_video = source / "video.mkv"
        source_video.write_bytes(b"video")
        target = Path(self.directory.name) / "second-subscription"
        app.copy_release_to_subscription(str(source), str(target))
        target_video = target / "release" / "video.mkv"
        self.assertEqual(target_video.read_bytes(), b"video")
        self.assertEqual(target_video.stat().st_ino, source_video.stat().st_ino)

    def test_existing_downloader_task_warns_without_linking_files(self):
        root = Path(self.directory.name)
        source = root / "existing-task" / "SSNI-229.mp4"
        source.parent.mkdir()
        source.write_bytes(b"video")
        target = root / "actress-subscription"
        subscription = {"id": "sub", "performer": "Actress", "keywords": "", "download_dir": str(target), "wash_enabled": True}
        candidate = {"id": "1289514", "code": "SSNI-229", "title": "SSNI-229 4K", "rank": [2, 1, 1], "seeders": 5, "created": "2026", "metadata_complete": True}

        class ExistingTaskDownloader(FakeDownloader):
            def add(self, data, title, download_dir):
                self.added.append((data, title, download_dir))
                return {"hash": "existinghash", "owned": False, "existing_task": {"state": "uploading", "content_path": "/downloads/SSNI-229.mp4"}}

        downloader = ExistingTaskDownloader()
        records = {}
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "Actress"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()), patch.object(app, "scan_local_releases", return_value={}):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)

        self.assertEqual(results[0]["state"], "downloading")
        self.assertIn("已有该种子", results[0]["message"])
        self.assertIn("/downloads/SSNI-229.mp4", results[0]["message"])
        self.assertIn("不自动硬链接", results[0]["message"])
        self.assertFalse(any(item["event"] == "duplicate_task" for item in app.get_logs()))
        release = records["sub"]["SSNI-229"]["current"]
        self.assertIsNotNone(release)
        self.assertFalse(release["copy_required"])
        self.assertFalse(target.exists())

    def test_existing_same_torrent_with_file_in_subscription_directory_is_not_warned(self):
        root = Path(self.directory.name) / "same-torrent-installed"
        root.mkdir()
        video = root / "SSNI-229 4K 中文 x265.mp4"
        video.write_bytes(b"already installed")
        subscription = {"id": "sub", "performer": "Actress", "download_dir": str(root), "wash_enabled": True}
        candidate = {"id": "1289514", "code": "SSNI-229", "title": video.stem, "rank": [2, 1, 2], "seeders": 5, "created": "2026", "metadata_complete": True}

        class InstalledDuplicateDownloader(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.progress = []
                self.progress_callback = None

            def _progress(self, message, event):
                self.progress.append((message, event))

            def add(self, data, title, download_dir):
                self.added.append((data, title, download_dir))
                return {"hash": "existinghash", "owned": False, "existing_task": {
                    "state": "uploading", "complete": True, "content_path": str(video),
                }}

        downloader = InstalledDuplicateDownloader()
        records = {}
        results = []
        with patch.object(app, "mteam_search", return_value=[candidate]), patch.object(app, "mteam_detail", return_value={"performer": "Actress"}), patch.object(app, "fetch_torrent", return_value=torrent_bytes()):
            app.process_subscription(subscription, records, {"mteam_token": "token"}, downloader, results)

        self.assertFalse(any(event == "duplicate_task" for _message, event in downloader.progress))
        record = records["sub"]["SSNI-229"]
        self.assertTrue(record["current"]["local_existing"])
        self.assertEqual(downloader.added, [])
        self.assertFalse(any(event == "duplicate_task" for _message, event in downloader.progress))
        self.assertFalse(any("已存在相同种子" in item.get("message", "") for item in results))

    def test_completed_existing_downloader_task_warns_when_subscription_file_is_missing(self):
        root = Path(self.directory.name)
        source = root / "downloader" / "SSNI-229.mp4"
        source.parent.mkdir()
        source.write_bytes(b"source video")
        target = root / "subscription"
        release = {
            "hash": "existinghash", "state": "downloading", "owns_task": False,
            "copy_required": True, "download_dir": str(target), "code": "SSNI-229", "title": "SSNI-229",
            "directory_warning_logged": True,
        }
        records = {"SSNI-229": {"current": release}}

        class CompletedDownloader(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.rechecked = []
                self.progress_callback = None
                self.content_path = str(source)

            def _progress(self, message, event):
                if self.progress_callback:
                    self.progress_callback(message, event)

            def list_tasks(self, hashes=None):
                return {"existinghash": {"complete": True, "progress": 1, "content_path": self.content_path}}

            def recheck(self, info_hash, download_dir=""):
                self.rechecked.append(info_hash)
                self.content_path = str(Path(download_dir) / "SSNI-229.mp4")

        results = []
        downloader = CompletedDownloader()
        downloader.progress_callback = lambda message, event: app.log_event(message, event=event, subscription="Actress")
        app.poll_downloader_records(downloader, records, results)
        self.assertEqual(downloader.rechecked, ["existinghash"])
        target_video = target / "SSNI-229" / "SSNI-229.mp4"
        target_video.parent.mkdir(parents=True)
        target_video.write_bytes(b"restored video")
        app.poll_downloader_records(downloader, records, results)
        self.assertNotIn("directory_recheck_requested", release)
        target_video.unlink()
        app.poll_downloader_records(downloader, records, results)

        self.assertTrue(target.exists())
        self.assertFalse(target_video.exists())
        self.assertNotIn("copy_required", release)
        self.assertTrue(release["directory_warning_logged"])
        self.assertEqual(downloader.rechecked, ["existinghash", "existinghash"])
        self.assertTrue(release["directory_recheck_requested"])
        warnings = [item for item in app.get_logs() if item["event"] == "existing_task_directory_recheck"]
        self.assertEqual(len(warnings), 2)
        self.assertIn("未找到 SSNI-229", warnings[0]["message"])

    def test_shared_completed_torrent_refuses_copy_across_filesystems(self):
        source_root = Path(self.directory.name) / "source"
        source_root.mkdir()
        source = source_root / "video.mkv"
        source.write_bytes(b"video")
        target = Path(self.directory.name) / "second-subscription"
        with patch.object(app.os, "link", side_effect=OSError(app.errno.EXDEV, "cross-device link")):
            with self.assertRaisesRegex(app.AppError, "未复制文件"):
                app.copy_release_to_subscription(str(source), str(target))
        target_video = target / source.name
        self.assertFalse(target_video.exists())
        self.assertTrue(source.exists())

    def test_shared_directory_cross_filesystem_failure_removes_partial_links(self):
        source = Path(self.directory.name) / "source"
        source.mkdir()
        (source / "first.mkv").write_bytes(b"first")
        (source / "second.mkv").write_bytes(b"second")
        target = Path(self.directory.name) / "second-subscription"
        original_link = app.os.link

        def fail_second_link(source_file, target_file):
            if Path(source_file).name == "second.mkv":
                raise OSError(app.errno.EXDEV, "cross-device link")
            return original_link(source_file, target_file)

        with patch.object(app.os, "link", side_effect=fail_second_link):
            with self.assertRaisesRegex(app.AppError, "未复制文件"):
                app.copy_release_to_subscription(str(source), str(target))
        self.assertFalse((target / "source" / "first.mkv").exists())
        self.assertTrue((source / "first.mkv").exists())


if __name__ == "__main__":
    unittest.main()
