import copy
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.bin import app


ImageResponse = app.cover_images.ImageResponse

class RepairDownloader:
    def __init__(self, tasks=None, files=None, ids=None):
        self.tasks = tasks or {}
        self.files = files or {}
        self.ids = ids or {}
        self.queries = 0
        self.task_queries = []
        self.file_queries = []
        self.metadata_queries = []

    def list_tasks(self, hashes=None):
        self.queries += 1
        self.task_queries.append(None if hashes is None else list(hashes))
        return self.tasks if hashes is None else {key: self.tasks[key] for key in hashes if key in self.tasks}

    def list_task_files(self, info_hash):
        self.file_queries.append(info_hash)
        return self.files[info_hash]

    def task_mteam_metadata(self, info_hash):
        self.metadata_queries.append(info_hash)
        value = self.ids[info_hash]
        return {"comment": value[0]}, [{"url": value[1]}]


class DataRepairTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in ("DATA_ROOT", "SETTINGS_FILE", "SUBSCRIPTIONS_FILE", "RECORDS_FILE", "STATUS_FILE", "SCHEDULE_FILE", "LOG_FILE", "REQUEST_FILE", "LOCK_FILE", "DISABLED_FILE", "MTEAM_LIMIT_FILE", "MTEAM_REQUEST_STATE_FILE", "MTEAM_REQUEST_LOCK_FILE", "LOG_DATABASE_FILE", "LOCAL_VIDEO_DATABASE"):
            value = self.root if name == "DATA_ROOT" else self.root / name.lower()
            self.enterContext(patch.object(app, name, value))
        self.enterContext(patch.object(app, "STOP_SCHEDULER", False))
        self.enterContext(patch.object(app.cover_images, "fetch_image", side_effect=OSError("模拟图片不可用")))
        for name in ("execution", "active", "performer", "repair_job_id"):
            self.enterContext(patch.object(app.MTEAM_POLL_CACHE, name, None, create=True))
        self.videos = self.root / "videos"
        self.videos.mkdir()
        self.subscription = {"id": "sub", "performer": "Actress", "download_dir": str(self.videos)}
        app.write_json(app.SUBSCRIPTIONS_FILE, [self.subscription])
        app.write_json(app.SETTINGS_FILE, {"mteam_token": "token", "downloader": {"url": "http://qb", "type": "qbittorrent"}})

    def video(self, name="ABC-123.mp4", identifier="", extra=None, archived=True):
        path = (self.videos / app.normalize_code(name) if archived else self.videos) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        records = app.read_json(app.RECORDS_FILE, {})
        record = records.setdefault("sub", {}).setdefault(app.normalize_code(name), {"code": app.normalize_code(name)})
        if identifier or extra:
            record.setdefault("local_files", {})[str(path)] = {"id": identifier, **(extra or {})}
        app.write_json(app.RECORDS_FILE, records)
        return path

    def detail(self, chinese=1, mediainfo=True):
        return {"name": "ABC-123 Actress", "labelsNew": ["中字"] if chinese == 2 else [],
            "hasChineseSubtitle": chinese == 1, "resolution": "2160p", "videoCodec": "HEVC",
            **({"mediainfo": "Video\nFormat : AVC\nHeight : 1 080 pixels\nWidth : 1 920 pixels"} if mediainfo else {})}

    def matched_downloader(self, pairs):
        return RepairDownloader(
            {info_hash: {"name": path.name, "save_path": str(self.videos), "content_path": str(path)} for info_hash, path, _id in pairs},
            {info_hash: [{"name": path.relative_to(self.videos).as_posix()}] for info_hash, path, _id in pairs},
            {info_hash: (identifier, "https://bt1.manfuz.co/announce") for info_hash, _path, identifier in pairs},
        )

    def run_job(self, downloader=None, path="", code=""):
        queued = app.queue_data_repair("sub", str(path), code)
        request = app.pop_scan_request()
        self.assertEqual(request["action"], "repair_data")
        app.run_data_repair_request(request, downloader or RepairDownloader())
        return app.read_repair_jobs()[queued["job_id"]]

    def saved(self, path):
        return app.read_json(app.RECORDS_FILE, {})["sub"][app.normalize_code(path.name)]["local_files"][str(path)]

    def test_subscription_and_file_repairs_have_separate_log_rounds(self):
        video = self.video("ABC-123 开始.mp4")
        with patch.object(app.MTEAM_POLL_CACHE, "round_id", "previous-check", create=True):
            whole = self.run_job()
            with patch.object(app, "repair_subscription_data", side_effect=app.AppError("模拟修复失败")):
                single = self.run_job(path=video, code="ABC-123")
            self.assertEqual(app.MTEAM_POLL_CACHE.round_id, "previous-check")
        self.assertEqual(whole["state"], "completed")
        self.assertEqual(single["state"], "failed")
        logs = app.get_logs(subscription="Actress")
        for job, scope, outcome_event, outcome in (
            (whole, "整订阅修复", "repair_completed", "完成"),
            (single, "单文件修复 · ABC-123", "repair_failed", "失败"),
        ):
            entries = [entry for entry in logs if entry["round_id"] == f"repair-{job['job_id']}"]
            separators = [entry["message"] for entry in entries if entry["event"] == "run_separator"]
            self.assertEqual(separators, [f"本轮修复开始 · {scope}", f"本轮修复结束 · {scope} · {outcome}"])
            self.assertEqual(entries[1]["event"], "repair_started")
            self.assertEqual(entries[-2]["event"], outcome_event)
            self.assertTrue(all(entry["subscription"] == "Actress" for entry in entries))

    def test_subscription_repair_archives_legacy_video_and_matching_sidecars(self):
        old = self.video("SNIS-872.mp4", "22999", archived=False)
        old.with_suffix(".nfo").write_text("<movie><title>Old title</title></movie>", encoding="utf-8")
        subtitle = old.with_name("SNIS-872.MT.zh-HK.srt")
        subtitle.write_text("captions", encoding="utf-8")
        unrelated = old.with_name("ABC-123.txt")
        unrelated.touch()
        signature = old.stat()
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            job = self.run_job()
        self.assertEqual(job["summary"]["archived"], 1)
        target = self.videos / "SNIS-872" / old.name
        self.assertFalse(old.exists())
        self.assertEqual(target.stat().st_ino, signature.st_ino)
        self.assertTrue(target.with_suffix(".nfo").is_file())
        self.assertTrue(target.with_name(subtitle.name).is_file())
        self.assertTrue(unrelated.is_file())
        self.assertEqual(self.saved(target)["id"], "22999")

    def test_subscription_repair_moves_qbittorrent_data_via_downloader(self):
        old = self.video("SNIS-872.mp4", "22999", archived=False)
        downloader = self.matched_downloader([("one", old, "22999")])
        downloader.tasks["one"].update(complete=True, content_path=str(self.videos))
        calls = []

        def relocate(info_hash, location):
            calls.append((info_hash, location))
            destination = Path(location)
            destination.mkdir()
            new = old.rename(destination / old.name)
            downloader.tasks[info_hash].update(save_path=location, content_path=str(new))
            downloader.files[info_hash] = [{"name": new.name}]

        downloader.set_location = relocate
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            job = self.run_job(downloader)
        self.assertEqual(job["summary"]["archived"], 1)
        self.assertEqual(calls, [("one", str(self.videos / "SNIS-872"))])
        self.assertTrue((self.videos / "SNIS-872" / old.name).is_file())
        self.assertFalse(old.exists())

    def test_single_file_repair_archives_only_the_selected_video(self):
        first = self.video("SNIS-872 A.mp4", "22999", archived=False)
        second = self.video("SNIS-872 B.mp4", "23000", archived=False)
        with patch.object(app, "mteam_detail", return_value=self.detail(2)) as detail:
            job = self.run_job(path=first, code="SNIS-872")
        new = self.videos / "SNIS-872" / first.name
        self.assertEqual(job["summary"]["archived"], 1)
        self.assertEqual(job["archived_path"], str(new))
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual(self.saved(new)["id"], "22999")
        detail.assert_called_once_with("22999", "token", force_refresh=False)

    def test_manual_check_archives_other_numbers_when_one_destination_is_blocked(self):
        good = self.video("SNIS-872.mp4", "22999", archived=False)
        blocked = self.video("DEF-456.mp4", archived=False)
        (self.videos / "DEF-456").touch()
        app.write_json(app.SCHEDULE_FILE, {"last_run_at": "2026-11-21T00:00:00+00:00"})
        downloader = RepairDownloader()
        with patch.object(app, "Downloader", return_value=downloader), \
             patch.object(app, "mteam_search", return_value=[]), patch.object(app, "mteam_detail", return_value=self.detail(2)):
            result = app.run_poll("manual", "sub")
        self.assertEqual(result["state"], "completed", result["message"])
        moved = self.videos / "SNIS-872" / good.name
        self.assertFalse(good.exists())
        self.assertTrue(blocked.exists())
        self.assertEqual(self.saved(moved)["id"], "22999")
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_run_at"], "2026-11-21T00:00:00+00:00")
        self.assertTrue(any("已迁移 1 个，未迁移 1 个" in log["message"] for log in app.get_logs()))

    def test_archive_preserves_both_versions_on_collision(self):
        old = self.video("SNIS-872.mp4", "22999", archived=False)
        destination = self.video("SNIS-872.mp4", "23000")
        destination.write_bytes(b"other")
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            job = self.run_job()
        self.assertEqual(job["summary"]["archive_failed"], 1)
        self.assertEqual(old.read_bytes(), b"video")
        self.assertEqual(destination.read_bytes(), b"other")

    def test_archive_retains_bound_torrent_when_path_mapping_does_not_match(self):
        video = self.video("SNIS-872.mp4", "22999", {"torrent_hash": "bound"}, archived=False)
        downloader = RepairDownloader({"bound": {
            "complete": True, "name": video.name, "save_path": str(self.root / "wrong"),
            "content_path": str(self.root / "wrong" / video.name),
        }}, {"bound": [{"name": video.name}]}, {"bound": ("22999", "https://bt1.manfuz.co/announce")})
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            job = self.run_job(downloader)
        self.assertEqual(job["state"], "completed", job["message"])
        self.assertEqual(job["summary"]["archive_failed"], 1)
        self.assertTrue(video.exists())
        self.assertTrue(any("请检查路径映射" in log["message"] for log in app.get_logs()))
        self.assertEqual(downloader.task_queries, [["bound"]])

    def test_repair_uses_sqlite_hash_without_reading_torrent_file_paths(self):
        first = self.video("ABC-123 one.mp4", "11111")
        second = self.video("ABC-123 two.mp4", "11111")
        info_hash = "a" * 40
        app.index_subscription_videos("sub", app.scan_local_releases(str(self.videos)),
                                      app.read_json(app.RECORDS_FILE, {})["sub"])
        with closing(app.connect_video_database()) as database:
            with database:
                database.execute("UPDATE local_video_files SET torrent_hash=? WHERE subscription_id='sub'", (info_hash.upper(),))
        downloader = RepairDownloader(
            {info_hash: {"name": "different title", "content_path": "/different/location"}},
            ids={info_hash: ("22222", "https://bt1.manfuz.co/announce")},
        )
        with patch.object(app, "mteam_detail", return_value=self.detail(2)) as detail:
            job = self.run_job(downloader)
        self.assertEqual(job["summary"]["corrected"], 2)
        self.assertEqual(downloader.task_queries, [[info_hash]])
        self.assertEqual(downloader.metadata_queries, [info_hash])
        self.assertEqual(downloader.file_queries, [])
        self.assertEqual(detail.call_args.args[0], "22222")
        self.assertEqual(self.saved(first)["torrent_hash"], info_hash)
        self.assertEqual(self.saved(second)["torrent_hash"], info_hash)

    def test_repair_only_uses_path_for_unbound_files_when_a_saved_hash_is_missing(self):
        bound = self.video("ABC-123.mp4", "11111", {"torrent_hash": "a" * 40})
        unbound = self.video("DEF-456.mp4")
        downloader = self.matched_downloader([("wrong", bound, "33333"), ("right", unbound, "22222")])
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            job = self.run_job(downloader)
        self.assertEqual(job["summary"]["refreshed"], 2)
        self.assertEqual(self.saved(bound)["id"], "11111")
        self.assertEqual(self.saved(unbound)["id"], "22222")
        self.assertEqual(downloader.task_queries, [["a" * 40], None])
        self.assertEqual(downloader.file_queries, ["right"])
        self.assertEqual(downloader.metadata_queries, ["right"])

    def test_all_ids_are_corrected_before_details_and_each_id_is_fetched_once(self):
        first = self.video("ABC-123 one.mp4", "11111", {"mediainfo": "old", "subtitle_check": {"state": "not_found"}})
        second = self.video("ABC-123 two.mp4", "33333")
        downloader = self.matched_downloader([("one", first, "22222"), ("two", second, "22222")])
        def fetch(identifier, token, force_refresh=False):
            self.assertEqual(self.saved(first)["id"], "22222")
            self.assertEqual(self.saved(second)["id"], "22222")
            self.assertFalse(force_refresh)
            return self.detail(2)
        with patch.object(app, "mteam_detail", side_effect=fetch) as request, patch.object(app, "mteam_subtitle_download") as subtitles:
            job = self.run_job(downloader)
        self.assertEqual(job["state"], "completed")
        self.assertEqual(job["summary"]["corrected"], 2)
        self.assertEqual(job["summary"]["refreshed"], 2)
        self.assertEqual(downloader.queries, 1)
        self.assertEqual(request.call_count, 1)
        subtitles.assert_not_called()
        self.assertEqual(self.saved(first)["rank"], [1, 2, 1])
        self.assertNotIn("subtitle_check", self.saved(first))
        events = [entry["event"] for entry in app.get_logs() if entry["subscription"] == "Actress"]
        self.assertLess(events.index("repair_started"), events.index("repair_cooldown_check"))
        self.assertLess(events.index("repair_cooldown_check"), events.index("repair_scan_started"))
        self.assertIn("repair_scan_completed", events)
        self.assertIn("repair_matching_started", events)
        self.assertIn("repair_matching_completed", events)

    def test_single_file_without_id_repairs_only_exact_path(self):
        first = self.video("ABC-123 one.mp4")
        second = self.video("ABC-123 two.mp4", "88888", {"mediainfo": "unchanged"})
        previous = copy.deepcopy(self.saved(second))
        downloader = self.matched_downloader([("one", first, "22222"), ("two", second, "33333")])
        with patch.object(app, "mteam_detail", return_value=self.detail(2)) as details:
            job = self.run_job(downloader, first, "ABC-123")
        self.assertEqual(job["summary"]["total"], 1)
        self.assertEqual(self.saved(first)["id"], "22222")
        self.assertEqual(self.saved(second), previous)
        details.assert_called_once_with("22222", "token", force_refresh=False)

    def test_unmatched_existing_file_id_refreshes_and_missing_id_is_skipped(self):
        first = self.video("ABC-123 one.mp4", "22222")
        second = self.video("ABC-123 two.mp4")
        with patch.object(app, "mteam_detail", return_value=self.detail(2)) as details:
            job = self.run_job()
        self.assertEqual(job["summary"]["refreshed"], 1)
        self.assertEqual(job["summary"]["skipped"], 1)
        self.assertEqual(self.saved(first)["id"], "22222")
        details.assert_called_once()
        self.assertIn(str(second), job["outcomes"])

    def test_number_level_or_pending_id_is_not_used(self):
        path = self.video()
        records = app.read_json(app.RECORDS_FILE, {})
        records["sub"]["ABC-123"].update({"mteam_metadata": {"id": "22222"}, "pending": {"id": "33333"}})
        app.write_json(app.RECORDS_FILE, records)
        with patch.object(app, "mteam_detail") as details:
            job = self.run_job()
        self.assertEqual(job["summary"]["skipped"], 1)
        details.assert_not_called()

    def test_untrusted_tracker_or_wrong_file_path_never_overwrites_id(self):
        path = self.video(identifier="22222")
        downloader = self.matched_downloader([("bad", path, "33333"), ("wrong", path, "44444")])
        downloader.ids["bad"] = ("33333", "https://tracker.other/announce")
        downloader.files["wrong"] = [{"name": "elsewhere/ABC-123.mp4"}]
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            self.run_job(downloader)
        self.assertEqual(self.saved(path)["id"], "22222")

    def test_conflicting_ids_keep_old_data_and_skip_details(self):
        path = self.video(identifier="11111", extra={"mediainfo": "old"})
        previous = self.saved(path)
        downloader = self.matched_downloader([("one", path, "22222"), ("two", path, "33333")])
        with patch.object(app, "mteam_detail") as details:
            job = self.run_job(downloader)
        self.assertEqual(self.saved(path), previous)
        self.assertEqual(job["summary"]["skipped"], 1)
        details.assert_not_called()

    def test_downloader_failure_keeps_existing_id_and_refreshes_metadata(self):
        path = self.video(identifier="22222", extra={"mediainfo": "outdated"})
        downloader = RepairDownloader()
        with patch.object(downloader, "list_tasks", side_effect=app.AppError("offline")), patch.object(app, "mteam_detail", return_value=self.detail(2, False)):
            job = self.run_job(downloader)
        self.assertEqual(job["summary"]["refreshed"], 1)
        self.assertTrue(job["errors"])
        self.assertEqual(self.saved(path)["mediainfo"], "")
        self.assertTrue(self.saved(path)["mediainfo_checked"])

    def test_detail_failure_preserves_old_metadata_and_other_files_continue(self):
        first = self.video("ABC-123 one.mp4", "22222", {"mediainfo": "old"})
        self.video("DEF-456.mp4", "33333")
        def fetch(identifier, token, force_refresh=False):
            if identifier == "22222":
                raise app.AppError("detail failed")
            return self.detail(2)
        with patch.object(app, "mteam_detail", side_effect=fetch):
            job = self.run_job()
        self.assertEqual(self.saved(first)["mediainfo"], "old")
        self.assertEqual(job["summary"]["failed"], 1)
        self.assertEqual(job["summary"]["refreshed"], 1)

    def test_same_failed_id_detail_is_not_requested_again_for_sibling_file(self):
        self.video("ABC-123 one.mp4", "22222")
        self.video("ABC-123 two.mp4", "22222")
        with patch.object(app, "mteam_detail", side_effect=app.AppError("detail failed")) as details:
            job = self.run_job()
        self.assertEqual(details.call_count, 1)
        self.assertEqual(job["summary"]["failed"], 2)

    def test_repair_refreshes_bound_id_without_detail_performer_keyword_match(self):
        path = self.video(identifier="22222", extra={"mediainfo": "old"})
        detail = {**self.detail(), "name": "Other performer"}
        with patch.object(app, "mteam_detail", return_value=detail), patch.object(app, "mteam_subtitle_download", return_value={"status": "not_found", "files": []}) as subtitles:
            job = self.run_job()
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(job["summary"]["refreshed"], 1)
        self.assertNotEqual(self.saved(path)["mediainfo"], "old")
        subtitles.assert_called_once()

    def test_external_chinese_missing_subtitles_bypasses_old_cooldown_and_saves_alongside_video(self):
        path = self.video(identifier="22222", extra={"subtitle_check": {"state": "not_found", "checked_epoch": 9999999999}})
        collection = self.root / "subtitles"
        settings = app.get_settings()
        settings["subtitle_collection_dir"] = str(collection)
        app.write_json(app.SETTINGS_FILE, settings)
        subtitle = path.with_name(path.stem + ".MT.zh-HK.srt")
        def download(code, identifier, paths, token):
            self.assertEqual(paths, [path])
            subtitle.write_text("subtitle", encoding="utf-8")
            return {"status": "downloaded", "files": [str(subtitle)], "downloads": 42}
        with patch.object(app, "mteam_detail", return_value=self.detail()), patch.object(app, "mteam_subtitle_download", side_effect=download) as subtitles:
            job = self.run_job()
        subtitles.assert_called_once()
        self.assertEqual(job["summary"]["subtitles_downloaded"], 1)
        self.assertEqual(subtitle.read_text(encoding="utf-8"), "subtitle")
        self.assertFalse(collection.exists())
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("select mteam_id from local_video_files").fetchone()[0], "22222")

    def test_existing_subtitle_is_preserved_and_non_chinese_embedded_skip_queries(self):
        path = self.video(identifier="22222")
        path.with_suffix(".srt").write_text("existing", encoding="utf-8")
        for rank in (1, 2, 0):
            with self.subTest(rank=rank), patch.object(app, "mteam_detail", return_value=self.detail(rank)), patch.object(app, "mteam_subtitle_download") as subtitles:
                if rank != 1:
                    path.with_suffix(".srt").unlink(missing_ok=True)
                self.run_job()
                subtitles.assert_not_called()

    def test_subtitle_failure_does_not_roll_back_refreshed_info(self):
        path = self.video(identifier="22222", extra={"mediainfo": "old"})
        with patch.object(app, "mteam_detail", return_value=self.detail()), patch.object(app, "mteam_subtitle_download", side_effect=app.AppError("offline")):
            job = self.run_job()
        self.assertEqual(job["summary"]["failed"], 1)
        self.assertEqual(job["summary"]["refreshed"], 1)
        self.assertNotEqual(self.saved(path)["mediainfo"], "old")

    def test_enqueue_deduplicates_and_prevents_overlapping_all_and_single(self):
        first = self.video()
        whole = app.queue_data_repair("sub")
        self.assertEqual(app.queue_data_repair("sub")["job_id"], whole["job_id"])
        self.assertEqual(app.queue_data_repair("sub", str(first), "ABC-123")["job_id"], whole["job_id"])
        job = app.read_repair_jobs()[whole["job_id"]]
        job["state"] = "completed"
        app.save_repair_job(job)
        single = app.queue_data_repair("sub", str(first), "ABC-123")
        self.assertEqual(app.queue_data_repair("sub", str(first), "ABC-123")["job_id"], single["job_id"])
        with self.assertRaisesRegex(app.AppError, "单视频修复"):
            app.queue_data_repair("sub")

    def test_mixed_queue_preserves_order_upgrades_legacy_ids_and_cancels_individually(self):
        video = self.video()
        app.write_json(app.REQUEST_FILE, {"trigger": "manual", "created_at": app.now_iso()})
        initial = app.list_task_queue()["items"][0]
        self.assertEqual(initial["scope"], "all")
        self.assertEqual(app.queue_scan()["queue_id"], initial["id"])
        repair = app.queue_data_repair("sub", str(video), "ABC-123")
        check = app.queue_scan(subscription_id="sub")
        updated = app.queue_scan(subscription_id="sub", refresh_existing_info=True)
        self.assertEqual(app.queue_scan(subscription_id="sub")["queue_id"], check["queue_id"])
        items = app.list_task_queue()["items"]
        self.assertEqual([item["id"] for item in items],
                         [initial["id"], repair["job_id"], check["queue_id"], updated["queue_id"]])
        self.assertEqual(items[1]["filename"], video.name)
        self.assertNotIn("path", items[1])
        self.assertEqual(app.get_status()["task_queue_count"], 4)

        status = {"state": "waiting_retry", "run_id": "active", "retry_at": app.time.time() + 300}
        cooldown = {"retry_at": status["retry_at"], "resume": True}
        app.write_json(app.STATUS_FILE, status)
        app.write_json(app.MTEAM_LIMIT_FILE, cooldown)
        result = app.cancel_queued_task(check["queue_id"])
        self.assertEqual(result["status"]["task_queue_count"], 3)
        cancelled = app.cancel_queued_task(repair["job_id"])
        self.assertEqual(cancelled["job"]["state"], "cancelled")
        self.assertEqual(app.read_json(app.STATUS_FILE, {}), status)
        self.assertEqual(app.read_json(app.MTEAM_LIMIT_FILE, {}), cooldown)
        queue = app.list_task_queue()
        self.assertEqual([item["id"] for item in queue["items"]], [initial["id"], updated["queue_id"]])
        self.assertFalse(queue["active"][0]["can_cancel"])
        self.assertEqual(queue["active"][0]["state"], "waiting_retry")
        self.assertTrue(video.is_file())
        self.assertTrue({"check_queue_cancelled", "repair_cancelled"} <= {entry["event"] for entry in app.get_logs()})

    def test_claimed_and_started_repairs_cannot_be_cancelled_and_cancelled_repairs_do_not_recover(self):
        first = app.queue_data_repair("sub")
        request = app.pop_scan_request()
        with self.assertRaises(app.TaskQueueConflict):
            app.cancel_queued_task(first["job_id"])

        job = app.read_repair_jobs()[first["job_id"]]
        job.update(state="running", started_at=app.now_iso(), log_round_started=True)
        app.save_repair_job(job)
        app.recover_data_repairs()
        recovered = app.list_task_queue()["items"][0]
        self.assertEqual(recovered["state"], "resuming")
        self.assertFalse(recovered["can_cancel"])
        self.assertTrue(recovered["can_sort"])
        with self.assertRaises(app.TaskQueueConflict):
            app.cancel_queued_task(first["job_id"])

        job.update(state="completed", phase="completed")
        app.save_repair_job(job)
        second = app.queue_data_repair("sub")
        stale_request = {**request, "job_id": second["job_id"]}
        app.cancel_queued_task(second["job_id"])
        replacement = app.queue_data_repair("sub")
        app.write_json(app.REQUEST_FILE, [stale_request, *app.read_scan_requests()])
        with patch.object(app, "repair_subscription_data") as execute:
            app.run_data_repair_request(stale_request)
        execute.assert_not_called()
        app.recover_data_repairs()
        self.assertEqual([item["id"] for item in app.list_task_queue()["items"]], [replacement["job_id"]])
        self.assertEqual(app.pop_scan_request()["job_id"], replacement["job_id"])

    def test_queue_endpoints_and_cancelling_last_pending_check(self):
        scheduled = {"last_run_at": "2026-11-22T00:00:00+00:00"}
        app.write_json(app.SCHEDULE_FILE, scheduled)
        first = app.queue_scan()
        second = app.queue_scan(subscription_id="sub")
        with patch.dict(os.environ, {"PATH_INFO": "/api/task-queue", "REQUEST_METHOD": "GET"}), \
             patch.object(app, "emit_json") as emit:
            app.handle_request()
            self.assertEqual(emit.call_args.args[0], "200 OK")
            self.assertEqual([item["id"] for item in emit.call_args.args[1]["items"]],
                             [first["queue_id"], second["queue_id"]])
        self.assertEqual(app.pop_scan_request()["queue_id"], first["queue_id"])
        for check, expected in ((first, "409 Conflict"), (second, "200 OK")):
            route = f"/api/task-queue/{check['queue_id']}"
            with patch.dict(os.environ, {"PATH_INFO": route, "REQUEST_METHOD": "DELETE"}), \
                 patch.object(app, "emit_json") as emit:
                app.handle_request()
                self.assertEqual(emit.call_args.args[0], expected)
        self.assertEqual(app.get_status()["state"], "idle")
        self.assertEqual(app.get_status()["task_queue_count"], 0)
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {}), scheduled)
        self.assertEqual(app.read_json(app.STATUS_FILE, {})["state"], "queued")

    def test_reordering_waiting_tasks_preserves_other_queue_slots_and_rejects_stale_order(self):
        first = app.queue_scan()["queue_id"]
        backfill = {"action": "mteam_id_backfill", "job_id": "backfill", "subscription_id": "sub"}
        app.write_json(app.REQUEST_FILE, [*app.read_scan_requests(), backfill])
        video = self.video()
        repair = app.queue_data_repair("sub", str(video), "ABC-123")["job_id"]
        second_video = self.video("DEF-456.mp4")
        resumed = app.queue_data_repair("sub", str(second_video), "DEF-456")
        resumed["started_at"] = app.now_iso()
        app.save_repair_job(resumed)
        last = app.queue_scan(subscription_id="sub")["queue_id"]
        order = [resumed["job_id"], last, first, repair]
        with patch.dict(os.environ, {"PATH_INFO": "/api/task-queue/order", "REQUEST_METHOD": "POST"}), \
             patch.object(app, "read_body", return_value={"order": order}), patch.object(app, "emit_json") as emit:
            app.handle_request()
            emit.assert_called_once_with("200 OK", {"order": order})
        app.recover_data_repairs()
        self.assertEqual([task["id"] for task in app.list_task_queue()["items"]],
                         order)
        self.assertEqual(app.read_scan_requests()[1], backfill)
        self.assertEqual(app.pop_scan_request()["job_id"], resumed["job_id"])
        current = app.read_scan_requests()
        with self.assertRaises(app.TaskQueueConflict):
            app.reorder_queued_tasks({"order": order})
        with self.assertRaises(app.TaskQueueConflict):
            app.reorder_queued_tasks({"order": [first, repair, resumed["job_id"]]})
        with self.assertRaises(app.AppError):
            app.reorder_queued_tasks({"order": [first, first]})
        self.assertEqual(app.read_scan_requests(), current)

    def test_repair_with_priority_retry_is_listed_as_current_and_excluded_from_sort(self):
        repair = app.queue_data_repair("sub")
        check = app.queue_scan()["queue_id"]
        job = app.read_repair_jobs()[repair["job_id"]]
        job.update(started_at=app.now_iso(), phase="waiting_retry")
        app.save_repair_job(job)
        app.write_json(app.MTEAM_LIMIT_FILE, {"repair_job_id": repair["job_id"], "retry_at": app.time.time() + 100})
        queue = app.list_task_queue()
        self.assertEqual([task["id"] for task in queue["items"]], [check])
        current, = queue["active"]
        self.assertEqual((current["id"], current["state"]), (repair["job_id"], "waiting_retry"))
        self.assertFalse(current["can_sort"])
        self.assertFalse(current["can_cancel"])
        with self.assertRaises(app.TaskQueueConflict):
            app.reorder_queued_tasks({"order": [check, repair["job_id"]]})
        self.assertEqual(app.reorder_queued_tasks({"order": [check]}), {"order": [check]})

    def test_queue_history_keeps_recent_completed_checks_and_repairs_after_status_changes(self):
        def completed(status):
            return {**status, "state": "completed", "performer": "Actress"}

        video = self.video()
        with patch.object(app, "_run_poll_once", side_effect=completed):
            scheduled = app.run_poll("scheduled")
            checked = app.run_poll("manual", "sub")
        repair = self.run_job(path=video, code="ABC-123")
        cancelled = app.queue_data_repair("sub")
        app.cancel_queued_task(cancelled["job_id"])
        with patch.object(app, "_run_poll_once", side_effect=lambda status: {**status, "state": "stopped"}):
            stopped = app.run_poll("manual", "sub")
        with patch.object(app, "repair_subscription_data", side_effect=app.AppError("模拟修复失败")):
            failed = self.run_job()
        # History remains available after the current status changes and the old repair job is pruned.
        jobs = app.read_repair_jobs()
        jobs.pop(repair["job_id"])
        app.write_json(app.DATA_ROOT / "repair-jobs.json", jobs)
        history = app.list_task_queue()["completed"]
        self.assertEqual([task["id"] for task in history], [repair["job_id"], checked["run_id"], scheduled["run_id"]])
        self.assertEqual(history[0]["filename"], video.name)
        self.assertEqual(history[1]["performer"], "Actress")
        self.assertEqual(history[2]["trigger"], "scheduled")
        self.assertTrue(all(task["state"] == "completed" and not task["can_cancel"] for task in history))
        self.assertFalse({cancelled["job_id"], stopped["run_id"], failed["job_id"]} & {task["id"] for task in history})

    def test_completed_queue_keeps_legacy_entries_within_24_hours_only(self):
        now = app.datetime.datetime.now(app.datetime.timezone.utc)
        recent = (now - app.datetime.timedelta(hours=23, minutes=59)).isoformat(timespec="seconds")
        expired = (now - app.datetime.timedelta(hours=24, minutes=1)).isoformat(timespec="seconds")
        app.write_json(app.STATUS_FILE, {"state": "completed", "run_id": "legacy-check", "completed_at": recent})
        for identifier, completed_at in (("recent-repair", recent), ("expired-repair", expired)):
            app.save_repair_job({"job_id": identifier, "subscription_id": "sub", "performer": "Actress",
                                 "state": "completed", "completed_at": completed_at})
        with closing(app.connect_log_database()) as connection, connection:
            entry = {"id": "old-check", "state": "completed", "completed_at": expired}
            connection.execute("INSERT INTO completed_queue_tasks VALUES (?, ?, ?)",
                               (entry["id"], expired, json.dumps(entry)))
        with patch.dict(os.environ, {"PATH_INFO": "/api/task-queue", "REQUEST_METHOD": "GET"}), \
             patch.object(app, "emit_json") as emit:
            app.handle_request()
            self.assertEqual(emit.call_args.args[0], "200 OK")
            history = emit.call_args.args[1]["completed"]
        self.assertEqual({task["id"] for task in history}, {"legacy-check", "recent-repair"})

    def test_interrupt_and_recover_preserves_completed_file_and_timer(self):
        first = self.video("ABC-123.mp4", "22222")
        self.video("DEF-456.mp4", "33333")
        app.write_json(app.SCHEDULE_FILE, {"last_run_at": "2026-11-21T00:00:00+00:00"})
        app.write_json(app.STATUS_FILE, {"state": "completed", "trigger": "scheduled"})
        with patch.object(app, "mteam_detail", side_effect=[self.detail(2), app.MTeamRequestInterrupted("stop")]):
            job = self.run_job()
        self.assertEqual(job["state"], "queued")
        self.assertTrue(job["outcomes"][str(first)]["details_done"])
        round_id = f"repair-{job['job_id']}"
        self.assertEqual([entry["message"] for entry in app.get_logs()
                          if entry["round_id"] == round_id and entry["event"] == "run_separator"],
                         ["本轮修复开始 · 整订阅修复"])
        app.recover_data_repairs()
        app.recover_data_repairs()
        self.assertEqual(len(app.read_scan_requests()), 1)
        with patch.object(app, "mteam_detail", return_value=self.detail(2)) as details:
            app.run_data_repair_request(app.pop_scan_request(), RepairDownloader())
        self.assertEqual(details.call_args.args[0], "33333")
        entries = [entry for entry in app.get_logs() if entry["round_id"] == round_id]
        self.assertIn("repair_resumed", [entry["event"] for entry in entries])
        self.assertEqual([entry["message"] for entry in entries if entry["event"] == "run_separator"],
                         ["本轮修复开始 · 整订阅修复", "本轮修复结束 · 整订阅修复 · 完成"])
        self.assertEqual(app.read_json(app.SCHEDULE_FILE, {})["last_run_at"], "2026-11-21T00:00:00+00:00")
        self.assertEqual(app.read_json(app.STATUS_FILE, {})["trigger"], "scheduled")

    def test_rate_limited_request_resumes_current_detail_in_place(self):
        self.video(identifier="22222")
        app.write_json(app.STATUS_FILE, {"state": "completed", "trigger": "scheduled", "message": "last check"})
        body = json.dumps({"code": 0, "data": self.detail(2)}).encode()
        clock = [1000.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(app, "mteam_search", return_value=[]), \
             patch.object(app, "_mteam_request_once", side_effect=[app.MTeamRateLimitError("limited", 900), (body, {})]) as request, \
             patch.object(app.time, "time", side_effect=lambda: clock[0]), patch.object(app.time, "sleep", side_effect=sleep):
            job = self.run_job()
        self.assertEqual(job["state"], "completed")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        self.assertFalse(app.MTEAM_LIMIT_FILE.exists())
        self.assertEqual(app.read_json(app.STATUS_FILE, {})["message"], "last check")

    def test_restart_waits_for_saved_repair_cooldown_before_resuming(self):
        self.video(identifier="22222")
        queued = app.queue_data_repair("sub")
        request = app.pop_scan_request()
        app.write_json(app.MTEAM_LIMIT_FILE, {"repair_job_id": queued["job_id"], "retry_at": 1005.0})
        clock = [1000.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(app.time, "time", side_effect=lambda: clock[0]), patch.object(app.time, "sleep", side_effect=sleep), \
             patch.object(app, "mteam_detail", side_effect=lambda *_args, **_kwargs: self._detail_after_cooldown(clock)) as detail:
            app.run_data_repair_request(request, RepairDownloader())
        self.assertGreaterEqual(clock[0], 1005.0)
        detail.assert_called_once()

    def test_repair_job_exposes_live_rate_limit_countdown(self):
        queued = app.queue_data_repair("sub")
        job = app.read_repair_jobs()[queued["job_id"]]
        job.update({"state": "running", "phase": "details"})
        app.save_repair_job(job)
        retry_at = app.time.time() + 95
        app.write_json(app.MTEAM_LIMIT_FILE, {"repair_job_id": queued["job_id"], "retry_at": retry_at})
        result = app.public_repair_job(job)
        self.assertEqual(result["phase"], "waiting_retry")
        self.assertEqual(result["retry_at"], retry_at)
        self.assertGreater(result["retry_in"], 0)

    def test_global_repair_job_list_includes_terminal_jobs_for_completion_notifications(self):
        queued = app.queue_data_repair("sub")
        job = app.read_repair_jobs()[queued["job_id"]]
        job.update({"state": "completed", "phase": "completed", "completed_at": app.now_iso()})
        app.save_repair_job(job)
        self.assertEqual(app.list_repair_jobs(), [app.public_repair_job(job)])

    def _detail_after_cooldown(self, clock):
        self.assertGreaterEqual(clock[0], 1005.0)
        return self.detail(2)

    def test_outside_scope_file_is_rejected(self):
        outside = self.root / "ABC-123.mp4"
        outside.touch()
        with self.assertRaisesRegex(app.AppError, "订阅目录"):
            app.queue_data_repair("sub", str(outside), "ABC-123")

    def test_cover_url_prefers_image_list_and_falls_back_to_description(self):
        self.assertEqual(app.detail_cover_url({"imageList": ["https://pics.dmm.co.jp/cover.jpg"],
            "descr": "![](https://img.m-team.cc/other.jpg)"}), "https://pics.dmm.co.jp/cover.jpg")
        self.assertEqual(app.detail_cover_url({"imageList": ["javascript:alert(1)"],
            "descr": "![](https://img.m-team.cc/fallback.jpg)"}), "https://img.m-team.cc/fallback.jpg")
        self.assertEqual(app.detail_cover_url({"imageList": ["https://user:secret@example.com/a", None]}), "")
        self.assertEqual(app.detail_image_metadata({"imageList": [
            "https://pics.dmm.co.jp/mono/movie/adult/mida039/mida039pl.jpg",
        ]})["dmm_code"], "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=mida039/")
        self.assertEqual(app.detail_image_metadata({"imageList": [
            "https://pics.dmm.co.jp/digital/video/ssni00208/ssni00208-1.jpg",
        ]})["dmm_code"], "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=ssni208/")

    def test_batch_publishes_each_number_as_soon_as_its_picture_work_finishes(self):
        self.video("ABC-123.mp4", "22222")
        self.video("DEF-456.mp4", "33333")
        image = b"\xff\xd8\xff\xe0test-cover\xff\xd9"
        snapshots = {}

        def detail(identifier, *_args, **_kwargs):
            return {**self.detail(2), "imageList": [f"https://example.com/{identifier}.jpg"]}

        def fetch(url):
            status = app.list_repair_jobs("sub")[0]
            snapshots[url] = status
            if url.endswith("33333.jpg"):
                app.write_json(app.MTEAM_LIMIT_FILE, {"repair_job_id": status["job_id"], "retry_at": app.time.time() + 60})
                limited = app.list_repair_jobs("sub")[0]
                self.assertEqual(limited["phase"], "waiting_retry")
                self.assertEqual(limited["image_progress"], status["image_progress"])
                app.MTEAM_LIMIT_FILE.unlink()
                raise OSError("模拟封面下载失败")
            return ImageResponse((".jpg", image))

        with patch.object(app, "mteam_detail", side_effect=detail), \
             patch.object(app, "mteam_search", return_value=[]), \
             patch.object(app.cover_images, "fetch_image", side_effect=fetch), \
             patch.object(app.cover_images, "crop_poster", return_value=image):
            job = self.run_job()
        first = snapshots["https://example.com/22222.jpg"]
        second = snapshots["https://example.com/33333.jpg"]
        self.assertEqual(first["image_progress"], {"current_code": "ABC-123", "results": {}})
        self.assertEqual(second["image_progress"], {"current_code": "DEF-456", "results": {"ABC-123": 0}})
        self.assertEqual((second["state"], second["completed"], second["total"]), ("running", 1, 2))
        self.assertEqual(job["image_results"]["DEF-456"]["errors"], 1)
        self.assertNotIn("image_progress", app.public_repair_job(job))

    def test_single_video_repair_revalidates_cover_and_gallery_for_that_number(self):
        target = self.video(identifier="22222")
        self.video("DEF-123.mp4", "33333", {"cover_url": "https://example.com/other-cover.jpg"})
        cover_url = "https://example.com/cover.jpg"
        screenshot_url = "https://example.com/screenshot.jpg"
        dmm_code = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc123/"
        detail = {**self.detail(2), "imageList": [cover_url], "dmmCode": dmm_code}
        old = b"\xff\xd8\xff\xe0old-image\xff\xd9"
        new = b"\xff\xd8\xff\xe0new-image\xff\xd9"
        directory = target.parent

        def first_download(url):
            return ImageResponse((".jpg", old), {"url": url, "target": url, "etag": '"v1"'})

        def unchanged(url, validator):
            self.assertEqual((validator["url"], validator["etag"]), (url, '"v1"'))
            return ImageResponse(None, validator)

        with patch.object(app.cover_images, "crop_poster", return_value=old) as crop, \
             patch.object(app, "mteam_detail", return_value=detail) as details, \
             patch.object(app, "mteam_json", return_value={"data": {"picData": screenshot_url}}) as dmm_api:
            with patch.object(app.cover_images, "fetch_image", side_effect=first_download) as fetch:
                self.run_job(path=target, code="ABC-123")
                self.assertEqual([call.args[0] for call in fetch.call_args_list], [cover_url, screenshot_url])
            images = [directory / name for name in ("fanart.jpg", "poster.jpg", "screenshot-1.jpg")]
            stamps = [path.stat().st_mtime_ns for path in images]
            with patch.object(app.cover_images, "fetch_image", side_effect=unchanged) as fetch:
                job = self.run_job(path=target, code="ABC-123")
                self.assertEqual([call.args[0] for call in fetch.call_args_list], [cover_url, screenshot_url])
            self.assertEqual(job["summary"]["covers_downloaded"], 0)
            self.assertEqual(job["summary"]["screenshots_downloaded"], 0)
            self.assertEqual([path.stat().st_mtime_ns for path in images], stamps)
            crop.assert_called_once()
            images[2].write_bytes(new)
            with patch.object(app.cover_images, "fetch_image", side_effect=[ImageResponse((".jpg", old)), ImageResponse((".jpg", old))]) as fetch:
                job = self.run_job(path=target, code="ABC-123")
                self.assertEqual(fetch.call_args_list[1].args, (screenshot_url,))
            self.assertEqual(job["summary"]["covers_downloaded"], 0)
            self.assertEqual(job["summary"]["screenshots_downloaded"], 1)
            self.assertEqual([path.stat().st_mtime_ns for path in images[:2]], stamps[:2])
            self.assertEqual(images[2].read_bytes(), old)
            with patch.object(app.cover_images, "fetch_image", return_value=ImageResponse((".jpg", new))) as fetch:
                job = self.run_job(path=target, code="ABC-123")
                self.assertEqual([call.args[0] for call in fetch.call_args_list], [cover_url, screenshot_url])
            self.assertEqual(job["summary"]["covers_downloaded"], 1)
            self.assertEqual(job["summary"]["screenshots_downloaded"], 1)
            dmm_api.assert_called_once()
            self.assertEqual([call.args[0] for call in details.call_args_list], ["22222"] * 4)
            job = self.run_job(path=target, code="ABC-123")
            self.assertEqual(job["summary"]["image_failed"], 2)
        self.assertEqual((directory / "fanart.jpg").read_bytes(), new)
        self.assertEqual((directory / "screenshot-1.jpg").read_bytes(), new)
        self.assertFalse((directory.parent / "DEF-123" / "fanart.jpg").exists())

    def test_repair_recovers_actresses_from_dmm_info_when_detail_has_empty_cached_screenshot_fields(self):
        target = self.video(identifier="22222", extra={
            "cover_checked": True, "cover_url": "", "dmm_code": "", "screenshot_urls": [],
        })
        dmm_code = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc123/"
        detail = {**self.detail(2), "imageList": [
            "https://pics.dmm.co.jp/mono/movie/adult/abc123/abc123pl.jpg",
        ]}
        response = {"data": {"picData": "", "actressList": ["楓カレン", "新ありな"]}}
        with patch.object(app, "mteam_detail", return_value=detail), \
             patch.object(app, "mteam_json", return_value=response) as dmm_info:
            job = self.run_job(path=target, code="ABC-123")
        self.assertEqual(job["state"], "completed")
        dmm_info.assert_called_once_with("/dmm/dmmInfo", "token", {"dmmCode": dmm_code}, multipart=True)
        self.assertEqual({item["source_name"] for item in app.list_actresses()}, {"楓カレン", "新ありな"})

    def test_repair_refresh_requests_dmm_info_and_stores_actress_list(self):
        target = self.video(identifier="22222")
        dmm_code = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc123/"
        detail = {**self.detail(2), "imageList": [
            "https://pics.dmm.co.jp/mono/movie/adult/abc123/abc123pl.jpg",
        ], "dmmCode": dmm_code}
        dmm_response = {"data": {"picData": "", "actressList": ["楓カレン", "新ありな"]}}
        with patch.object(app, "mteam_detail", return_value=detail), \
             patch.object(app, "mteam_json", return_value=dmm_response) as dmm_api:
            job = self.run_job(path=target, code="ABC-123")
        self.assertEqual(job["state"], "completed")
        dmm_api.assert_called_once_with("/dmm/dmmInfo", "token", {"dmmCode": dmm_code}, multipart=True)
        self.assertEqual({item["source_name"] for item in app.list_actresses()}, {"楓カレン", "新ありな"})

    def test_repair_api_cache_setting_reuses_fresh_responses_and_refreshes_stale_or_disabled(self):
        target = self.video(identifier="22222")
        dmm_code = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc123/"
        detail = {"data": {**self.detail(2), "dmmCode": dmm_code}}
        dmm = {"data": {"picData": "https://example.com/sample.jpg", "actressList": ["测试演员"]}}
        expected_endpoints = ["/torrent/detail", "/dmm/dmmInfo"]
        with patch.object(app, "mteam_json", side_effect=lambda path, *_args, **_kwargs: {
            "/torrent/detail": detail, "/dmm/dmmInfo": dmm,
        }[path]) as request:
            self.assertTrue(app.public_settings()["repair_use_api_cache"])
            self.assertEqual(self.run_job()["summary"]["refreshed"], 1)
            self.assertEqual([call.args[0] for call in request.call_args_list], expected_endpoints)
            self.assertTrue(app.save_settings({"debug_mode": True})["repair_use_api_cache"])
            request.reset_mock()
            self.assertEqual(self.run_job(path=target, code="ABC-123")["summary"]["refreshed"], 1)
            request.assert_not_called()
            headings = [entry["message"].splitlines()[0] for entry in app.get_logs()
                        if entry["event"] == "debug_http_response"]
            for endpoint in expected_endpoints:
                self.assertTrue(any(f"{endpoint} · HTTP 200(缓存)" in heading for heading in headings))
            with closing(app.connect_video_database()) as connection, connection:
                connection.execute("UPDATE mteam_detail_cache SET checked_at=0")
                connection.execute("UPDATE dmm_screenshot_catalog SET checked_at=0")
            self.assertEqual(self.run_job()["summary"]["refreshed"], 1)
            self.assertEqual([call.args[0] for call in request.call_args_list], expected_endpoints)
            request.reset_mock()
            self.assertFalse(app.save_settings({"repair_use_api_cache": False})["repair_use_api_cache"])
            self.assertFalse(app.save_settings({"debug_mode": False})["repair_use_api_cache"])
            self.assertEqual(self.run_job()["summary"]["refreshed"], 1)
            self.assertEqual([call.args[0] for call in request.call_args_list], expected_endpoints)

    def test_repair_saves_distinct_cover_urls_per_file_and_sqlite(self):
        first = self.video("ABC-123 one.mp4", "22222")
        second = self.video("ABC-123 two.mp4", "33333")
        def fetch(identifier, token, force_refresh=False):
            return {**self.detail(2), "imageList": [f"https://example.com/{identifier}.jpg"]}
        with patch.object(app, "mteam_detail", side_effect=fetch):
            self.run_job()
        self.assertEqual(self.saved(first)["cover_url"], "https://example.com/22222.jpg")
        self.assertEqual(self.saved(second)["cover_url"], "https://example.com/33333.jpg")
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertCountEqual(database.execute("select mteam_id, cover_url from local_video_files").fetchall(),
                [("22222", "https://example.com/22222.jpg"), ("33333", "https://example.com/33333.jpg")])

    def test_lazy_cover_fetch_is_cached_and_cannot_escape_file_scope(self):
        path = self.video(identifier="22222")
        detail = {**self.detail(2), "imageList": ["https://example.com/cover.jpg"]}
        with patch.object(app, "mteam_detail", return_value=detail) as fetch, patch.object(app, "mteam_search", return_value=[]):
            first = app.get_subscription_video_cover("sub", "ABC-123", str(path))
            second = app.get_subscription_video_cover("sub", "ABC-123", str(path))
        self.assertEqual(first, second)
        fetch.assert_called_once_with("22222", "token")
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            self.assertEqual(database.execute("select cover_url from local_video_files").fetchone()[0], "https://example.com/cover.jpg")
        with self.assertRaisesRegex(app.AppError, "订阅目录"):
            app.get_subscription_video_cover("sub", "ABC-123", str(self.root / "ABC-123.mp4"))

    def test_cover_migration_preserves_existing_rows(self):
        path = self.video(identifier="22222")
        app.index_subscription_videos("sub", app.scan_local_releases(str(self.videos)), app.read_json(app.RECORDS_FILE, {})["sub"])
        with closing(sqlite3.connect(app.LOCAL_VIDEO_DATABASE)) as database:
            database.execute("ALTER TABLE local_video_files DROP COLUMN cover_url")
            database.commit()
        with closing(app.connect_video_database()) as database:
            self.assertEqual(database.execute("select path, cover_url from local_video_files").fetchall(), [(str(path), "")])

    def test_refresh_clears_removed_cover_and_empty_cover_is_cached(self):
        path = self.video(identifier="22222", extra={"cover_url": "https://example.com/old.jpg", "cover_checked": True})
        with patch.object(app, "mteam_detail", return_value=self.detail(2)):
            self.run_job()
        self.assertEqual(self.saved(path)["cover_url"], "")
        with patch.object(app, "mteam_detail") as fetch:
            self.assertEqual(app.get_subscription_video_cover("sub", "ABC-123", str(path))["cover_url"], "")
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
