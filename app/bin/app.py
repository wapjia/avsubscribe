#!/usr/bin/env python3
"""fnOS M-Team performer subscription and release-upgrade service."""

import datetime
import copy
import errno
import hashlib
import http.client
import io
import json
import os
import posixpath
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import xml.etree.ElementTree as ET
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path

if __package__:
    from . import azure_translator, cover_images, http_debug, mteam_promotions, video_library
else:
    import azure_translator
    import cover_images
    import http_debug
    import mteam_promotions
    import video_library

try:
    import fcntl
except ImportError:
    fcntl = None


APP_NAME = "AVSubscribe"
APP_ROOT = Path(os.environ.get("AVSUB_APP_ROOT", "/var/apps/AVSubscribe/target"))
WEB_ROOT = APP_ROOT / "www"
DATA_ROOT = Path(os.environ.get("TRIM_PKGVAR", os.environ.get("AVSUB_DATA_DIR", "/var/apps/AVSubscribe/var")))
SETTINGS_FILE = DATA_ROOT / "settings.json"
SUBSCRIPTIONS_FILE = DATA_ROOT / "subscriptions.json"
SUBSCRIPTION_ORDER_FILE = DATA_ROOT / "subscription-order.json"
RECORDS_FILE = DATA_ROOT / "records.json"
LOCAL_VIDEO_DATABASE = DATA_ROOT / "local-videos.sqlite3"
LOG_DATABASE_FILE = DATA_ROOT / "activity-log.sqlite3"
STATUS_FILE = DATA_ROOT / "status.json"
SCHEDULE_FILE = DATA_ROOT / "last-scheduled-scan.json"
BACKFILL_STATUS_FILE = DATA_ROOT / "mteam-id-backfill.json"
BACKFILL_STATUS_LOCK_FILE = DATA_ROOT / "mteam-id-backfill.lock"
LOG_FILE = DATA_ROOT / "activity-log.json"
REQUEST_FILE = DATA_ROOT / "request.json"
LOCK_FILE = DATA_ROOT / "scheduler.lock"
DISABLED_FILE = DATA_ROOT / "disabled"
MTEAM_LIMIT_FILE = DATA_ROOT / "mteam-rate-limit.json"
CHECK_STOP_FILE = DATA_ROOT / "check-stop.json"
MTEAM_REQUEST_STATE_FILE = DATA_ROOT / "mteam-request-state.json"
MTEAM_REQUEST_LOCK_FILE = DATA_ROOT / "mteam-request.lock"
LOG_LOCK_FILE = DATA_ROOT / "activity-log.lock"
GITHUB_RELEASES_URL = "https://github.com/wapjia/avsubscribe/releases"
GITHUB_LATEST_RELEASE_URL = GITHUB_RELEASES_URL + "/latest"
GITHUB_RELEASE_API_URL = "https://api.github.com/repos/wapjia/avsubscribe/releases/latest"
GITHUB_RELEASE_CACHE_SECONDS = 15 * 60
GITHUB_RELEASE_RETRY_SECONDS = 5 * 60
GITHUB_RELEASE_TAG = re.compile(r"v([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})")
MTEAM_API_BASE = "https://api.m-team.cc/api"
MTEAM_API_HOST = "api.m-team.cc"
MTEAM_DOWNLOAD_DOMAINS = ("halomt.com", "manfuz.co")
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
QB_SUBSCRIPTION_TAG = "AV订阅-馒头"
QB_SUBSCRIPTION_CATEGORY = "AV订阅"
QB_SUBSCRIPTION_CLASSIFICATION_FILE = "qb-subscription-classification.json"
MTEAM_MIN_REQUEST_INTERVAL = 5.0
MTEAM_DEFAULT_COOLDOWN = 900
MTEAM_DETAIL_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
MTEAM_FREELEECH_TTL_SECONDS = 60
MTEAM_OPTION_REFRESH_INTERVAL = 24 * 60 * 60
MTEAM_ACTRESS_PROFILE_TTL = 30 * 24 * 60 * 60
MTEAM_ACTRESS_PROFILE_MISS_TTL = 7 * 24 * 60 * 60
COVER_INDEX_CLEANUP_INTERVAL = 24 * 60 * 60
LIBRARY_THUMBNAIL_RECIPE = 1
LIBRARY_THUMBNAIL_IDLE_RESWEEP = 15 * 60
MAX_SUBTITLE_BYTES = 32 * 1024 * 1024
MAX_NFO_BYTES = 1024 * 1024
DMM_EMPTY_GALLERY_TTL_SECONDS = 7 * 24 * 60 * 60
DMM_INFO_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
DMM_SCREENSHOT_CDN = "awsimgsrc.dmm.co.jp"
MTEAM_RANK_RECHECK_SECONDS = 24 * 60 * 60
SUBTITLE_CHECK_VERSION = 3
LOCAL_MTEAM_RANK_VERSION = 3
MTEAM_RANK_VERSION = 2
VIDEO_EXTENSIONS = {".3gp", ".avi", ".divx", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".mts", ".ogv", ".rmvb", ".strm", ".ts", ".vob", ".webm", ".wmv"}
SUBTITLE_EXTENSIONS = {".ass", ".idx", ".srt", ".ssa", ".sub", ".sup", ".vtt"}
DEFAULT_SETTINGS = {"mteam_token": "", "downloader": {"type": "qbittorrent", "url": "", "username": "", "password": "", "path_mappings": []}, "poll_interval_minutes": 60, "mteam_request_interval_seconds": 5, "auto_scan": True, "freeleech_only": False, "block_vr_videos": False, "repair_use_api_cache": True, "uncensored_keywords": ["LTX"], "local_multi_disk_wash": False, "cleanup_orphan_sidecars": False, "poster_language_watermark": True, "poster_resolution_watermark": True, "poster_year_watermark": True, "poster_language_watermark_position": "top_left", "poster_resolution_watermark_position": "top_left", "poster_year_watermark_position": "top_left", "poster_watermark_position": "top_left", "log_retention_days": 15, "debug_mode": False, "startup_page": "dashboard"}
STARTUP_PAGES = ("dashboard", "actresses", "local_videos")
SCAN_SCHEDULE_DEFAULTS = {"scan_schedule": "interval", "scan_time": "03:00", "scan_weekday": 0}
SCAN_SCHEDULES = ("interval", "daily", "weekly")
SCAN_TIME_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
FIXED_SCAN_TRIGGERS = {"daily": "scheduled_daily", "weekly": "scheduled_weekly"}
SCHEDULED_SCAN_LABELS = {
    "scheduled": "定时检查", "scheduled_daily": "每天定点检查", "scheduled_weekly": "每周定点检查",
}
CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{2,10})[- _.\u2010-\u2015]+(\d{2,8})(?!\d)", re.IGNORECASE)
FC2_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(FC2)[- _.\u2010-\u2015]?(PPV)[- _.\u2010-\u2015]+(\d{3,8})(?!\d)", re.IGNORECASE)
EPISODE_CODE_RE = re.compile(r"S\d{1,2}E\d{1,3}-\d{3,4}", re.IGNORECASE)
STOP_SCHEDULER = False
MTEAM_THREAD_LOCK = threading.Lock()
QB_SESSION_THREAD_LOCK = threading.Lock()
MTEAM_POLL_CACHE = threading.local()


def is_mteam_download_host(host):
    return any(host == domain or host.endswith("." + domain) for domain in MTEAM_DOWNLOAD_DOMAINS)


def is_mteam_host(host):
    return any(host == domain or host.endswith("." + domain) for domain in ("m-team.cc", "m-team.io"))


class MTeamRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        target = urllib.parse.urlparse(new_url)
        if target.scheme != "https" or target.hostname != MTEAM_API_HOST:
            raise AppError("M-Team 返回了站外或非 HTTPS 跳转，已拒绝访问。")
        return super().redirect_request(request, response, code, message, headers, new_url)


class MTeamDownloadRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        source = urllib.parse.urlparse(request.full_url)
        target = urllib.parse.urlparse(new_url)
        source_is_api = source.hostname == MTEAM_API_HOST or is_mteam_host(source.hostname or "")
        source_is_download = is_mteam_download_host(source.hostname or "")
        target_is_api = target.hostname == MTEAM_API_HOST or is_mteam_host(target.hostname or "")
        target_is_download = is_mteam_download_host(target.hostname or "")
        if target.scheme != "https" or target.username or target.password or target.port or not (
            (source_is_api and (target_is_api or target_is_download)) or (source_is_download and target_is_download)
        ):
            raise AppError(f"M-Team 返回了不受信任的种子下载跳转主机：{target.hostname or '未知'}。")
        safe_headers = {
            key: value for key, value in request.headers.items()
            if key.casefold() not in {"x-api-key", "authorization", "cookie", "content-type"}
        }
        return urllib.request.Request(new_url, headers=safe_headers, method="GET")


MTEAM_OPENER = urllib.request.build_opener(MTeamRedirectHandler())
MTEAM_DOWNLOAD_OPENER = urllib.request.build_opener(MTeamDownloadRedirectHandler())
WEB_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
}


class AppError(Exception):
    pass


class TaskQueueConflict(AppError):
    pass


class MTeamRateLimitError(AppError):
    def __init__(self, message, retry_after=MTEAM_DEFAULT_COOLDOWN, retry_after_provided=False):
        super().__init__(message)
        self.retry_after = max(60, min(int(retry_after), 21600))
        self.retry_after_provided = bool(retry_after_provided)


class MTeamRequestInterrupted(AppError):
    pass


class CheckStopped(Exception):
    """Raised at safe boundaries after a user requests stopping the active check."""


def check_stop_requested(run_id=None):
    if run_id is None:
        run_id = getattr(MTEAM_POLL_CACHE, "run_id", "")
    if not run_id:
        return False
    request = read_json(CHECK_STOP_FILE, {})
    return request.get("run_id") == run_id


def check_requested_stop():
    if check_stop_requested():
        raise CheckStopped("本轮检查已停止，已保存处理进度。")
    if STOP_SCHEDULER and getattr(MTEAM_POLL_CACHE, "run_id", ""):
        raise MTeamRequestInterrupted("后台调度器正在停止，检查将在重启后恢复。")


def request_check_stop(run_id):
    with file_lock():
        status = read_json(STATUS_FILE, {})
        if not run_id or status.get("run_id") != run_id or status.get("state") not in ("running", "waiting_retry"):
            raise AppError("该轮检查已结束或已切换，无法停止。")
        if check_stop_requested(run_id):
            return {"state": "stopping", "run_id": run_id}
        write_json(CHECK_STOP_FILE, {"run_id": run_id, "requested_at": now_iso()})
    log_event("已提交停止请求，当前操作完成后将停止本轮检查。", event="stop_requested", subscription=status.get("performer", ""))
    return {"state": "stopping", "run_id": run_id, "message": "已提交停止请求，当前操作完成后将停止本轮检查。"}


class PerformerMismatchError(AppError):
    pass


class CandidateFilterError(AppError):
    pass


class NonChineseCandidateError(CandidateFilterError):
    pass


class MTeamFreeleechDeferred(AppError):
    pass


class CheckContext:
    """Caches are owned by one check execution, never by a CGI process or another round."""
    def __init__(self):
        self.scans = {}
        self.directory_inventories = {}
        self.task_cache = {}
        self.metrics = {}
        self.stages = {}
        self.wait_seconds = 0.0
        self.pace_seconds = 0.0
        self.generation = 0

    def count(self, name, amount=1):
        self.metrics[name] = self.metrics.get(name, 0) + amount

    def invalidate_directories(self, *paths):
        roots = [os.path.realpath(path) for path in paths if path]
        for key in self.scans.keys() | self.directory_inventories.keys():
            def overlaps(root):
                try:
                    Path(key).relative_to(Path(root))
                    return True
                except ValueError:
                    try:
                        Path(root).relative_to(Path(key))
                        return True
                    except ValueError:
                        return False
            if not roots or any(overlaps(root) for root in roots):
                self.scans.pop(key, None)
                self.directory_inventories.pop(key, None)

    def resume_after_wait(self):
        self.scans.clear()
        self.directory_inventories.clear()
        self.task_cache.clear()
        self.generation += 1

    def report(self, settings, performer):
        if not settings.get("debug_mode"):
            return
        labels = (("sync", "下载器同步"), ("scan", "目录扫描"), ("match", "ID匹配"), ("detail", "详情"),
                  ("search", "搜索"), ("wash", "洗版"), ("index", "索引"), ("subtitle", "字幕处理"),
                  ("artwork", "封面与截图"), ("nfo", "NFO 同步"), ("archive", "影片归档"),
                  ("first_submission", "首次提交前"))
        durations = "，".join(f"{label} {self.stages.get(key, 0):.2f}秒" for key, label in labels)
        counts = (("qb_requests", "qB请求"), ("mteam_requests", "M-Team请求"), ("scan_count", "实际扫描"),
                  ("scan_hits", "扫描缓存命中"), ("task_queries", "任务查询"), ("task_hits", "任务缓存命中"),
                  ("detail_hits", "详情缓存命中"), ("option_hits", "选项缓存命中"), ("file_hits", "种子文件缓存命中"),
                  ("metadata_hits", "注释缓存命中"), ("path_checks", "路径匹配检查"),
                  ("rank_recheck_hits", "分级核对复用"), ("subtitle_list_hits", "字幕列表复用"),
                  ("directory_walks", "递归枚举"), ("index_writes", "索引写入行"))
        summary = "，".join(f"{label} {self.metrics.get(key, 0)}" for key, label in counts)
        log_event(f"性能汇总：{durations}；请求间隔等待 {self.pace_seconds:.2f}秒；限流等待 {self.wait_seconds:.2f}秒；{summary}。阶段可包含子阶段，耗时已扣除限流等待。",
                  level="debug", event="debug_performance", subscription=performer)


def check_context():
    return getattr(MTEAM_POLL_CACHE, "execution", None)


def performance_count(name, amount=1):
    context = check_context()
    if context is not None:
        context.count(name, amount)


def invalidate_local_scans(*paths):
    context = check_context()
    if context is not None:
        context.invalidate_directories(*paths)


def measure_stage(name):
    def decorate(function):
        @wraps(function)
        def measured(*args, **kwargs):
            context = check_context()
            if context is None:
                return function(*args, **kwargs)
            started = time.perf_counter()
            waited = context.wait_seconds
            try:
                return function(*args, **kwargs)
            finally:
                elapsed = max(0.0, time.perf_counter() - started - (context.wait_seconds - waited))
                context.stages[name] = context.stages.get(name, 0.0) + elapsed
        return measured
    return decorate


class DownloadTaskSnapshot(dict):
    """Keep the source JSON alongside the normalized task lookup."""
    def __init__(self, tasks, raw_items):
        super().__init__(tasks)
        self.raw_items = raw_items


class CheckDownloader:
    """Batch tracked hashes and cache snapshots for at most fifteen seconds."""
    def __init__(self, downloader, context, tracked_hashes=()):
        self.downloader = downloader
        self.context = context
        self.tracked_hashes = {str(value).lower() for value in tracked_hashes if value}
        self.known = {}
        self.raw_tasks = {}
        self.fetched = {}
        self.full_at = None
        self.revision = 0

    def __getattr__(self, name):
        return getattr(self.downloader, name)

    @property
    def progress_callback(self):
        return getattr(self.downloader, "progress_callback", None)

    @progress_callback.setter
    def progress_callback(self, value):
        self.downloader.progress_callback = value

    def _fresh(self, timestamp):
        return timestamp is not None and 0 <= time.monotonic() - timestamp < 15

    def snapshot_timestamp(self, hashes):
        return self.full_at if self.full_at is not None else min(self.fetched.get(key, float("-inf")) for key in hashes)

    def _record_task_cache_hit(self, wanted):
        self.context.count("task_hits")
        if self.context.metrics["task_hits"] == 1:
            keys = self.known if wanted is None else sorted(self.known.keys() & wanted)
            log_http_json("qBittorrent", "/api/v2/torrents/info", None, cache_source="本轮内存",
                          cached_data=[self.raw_tasks.get(key, self.known[key]) for key in keys],
                          request_payload=None if wanted is None else {"hashes": "|".join(sorted(wanted))},
                          secrets=self._debug_secrets())

    def _debug_secrets(self):
        return (getattr(self.downloader, "config", {}).get("password"),
                *getattr(self.downloader, "cookies", {}).values())

    def _remember_task_responses(self, tasks):
        self.raw_tasks.update((str(item["hash"]).lower(), item)
                              for item in getattr(tasks, "raw_items", ()) if item.get("hash"))

    def list_tasks(self, hashes=None):
        wanted = None if hashes is None else {str(value).lower() for value in hashes if value}
        if wanted == set():
            return {}
        if self._fresh(self.full_at):
            self._record_task_cache_hit(wanted)
            return copy.deepcopy(self.known if wanted is None else {key: self.known[key] for key in wanted if key in self.known})
        if self.full_at is not None:
            self.invalidate()
        if wanted is None:
            self.context.count("task_queries")
            tasks = self.downloader.list_tasks()
            self.known = {str(key).lower(): value for key, value in tasks.items()}
            self._remember_task_responses(tasks)
            self.full_at = time.monotonic()
            self.fetched = {key: self.full_at for key in self.known}
            self.context.task_cache["tasks"] = self.known
            return copy.deepcopy(self.known)
        missing = {key for key in wanted if not self._fresh(self.fetched.get(key))}
        if not missing:
            self._record_task_cache_hit(wanted)
        else:
            missing.update(key for key in self.tracked_hashes if not self._fresh(self.fetched.get(key)))
            keys = sorted(missing)
            for offset in range(0, len(keys), 100):
                batch = keys[offset:offset + 100]
                self.context.count("task_queries")
                tasks = self.downloader.list_tasks(batch)
                stamp = time.monotonic()
                for key in batch:
                    self.fetched[key] = stamp
                    self.known.pop(key, None)
                    self.raw_tasks.pop(key, None)
                self.known.update({str(key).lower(): value for key, value in tasks.items() if str(key).lower() in batch})
                self._remember_task_responses(tasks)
        return copy.deepcopy({key: self.known[key] for key in wanted if key in self.known})

    def list_task_files(self, info_hash):
        cache = self.context.task_cache.setdefault("id_file_lists", {})
        if info_hash in cache:
            self.context.count("file_hits")
            log_http_json("qBittorrent", "/api/v2/torrents/files", None, cache_source="本轮内存",
                          cached_data=cache[info_hash], request_payload={"hash": info_hash}, secrets=self._debug_secrets())
        else:
            cache[info_hash] = self.downloader.list_task_files(info_hash)
        return copy.deepcopy(cache[info_hash])

    def task_mteam_metadata(self, info_hash):
        cache = self.context.task_cache.setdefault("id_torrent_metadata", {})
        if info_hash in cache:
            self.context.count("metadata_hits")
            properties, trackers = cache[info_hash]
            for endpoint, data in (("/api/v2/torrents/properties", properties), ("/api/v2/torrents/trackers", trackers)):
                log_http_json("qBittorrent", endpoint, None, cache_source="本轮内存", cached_data=data,
                              request_payload={"hash": info_hash}, secrets=self._debug_secrets())
        else:
            cache[info_hash] = self.downloader.task_mteam_metadata(info_hash)
        return copy.deepcopy(cache[info_hash])

    def invalidate(self):
        self.revision += 1
        self.full_at = None
        self.known.clear()
        self.raw_tasks.clear()
        self.fetched.clear()
        self.context.task_cache.clear()

    def _mutate(self, method, *args, directories=(), **kwargs):
        try:
            return getattr(self.downloader, method)(*args, **kwargs)
        finally:
            # A timeout can follow a successful server-side change, so invalidate on errors too.
            self.invalidate()
            self.context.invalidate_directories(*directories)

    def add(self, torrent_data, title, download_dir):
        return self._mutate("add", torrent_data, title, download_dir, directories=(download_dir,))

    def remove(self, info_hash, delete_data=True):
        task = self.known.get(str(info_hash).lower(), {})
        return self._mutate("remove", info_hash, delete_data, directories=(task.get("content_path"), task.get("save_path")))

    def recheck(self, info_hash, download_dir=""):
        task = self.known.get(str(info_hash).lower(), {})
        return self._mutate("recheck", info_hash, download_dir, directories=(download_dir, task.get("content_path"), task.get("save_path")))

    def set_location(self, info_hash, download_dir):
        task = self.known.get(str(info_hash).lower(), {})
        return self._mutate("set_location", info_hash, download_dir, directories=(download_dir, task.get("content_path"), task.get("save_path")))


def check_task_snapshot(downloader, cache):
    if isinstance(downloader, CheckDownloader):
        return downloader.list_tasks()
    if "tasks" not in cache:
        cache["tasks"] = downloader.list_tasks()
    return cache["tasks"]


def repair_tasks_by_hash(downloader, cache, hashes):
    """Cache both hits and misses; the file-matching phase can reuse archive lookups."""
    saved = cache.setdefault("repair_hash_tasks", {})
    pending = sorted(set(hashes) - saved.keys())
    for offset in range(0, len(pending), 100):
        check_requested_stop()
        batch = pending[offset:offset + 100]
        found = {str(key).lower(): task for key, task in downloader.list_tasks(batch).items()}
        saved.update((key, found.get(key)) for key in batch)
    return {key: saved[key] for key in hashes if saved.get(key) is not None}


def wait_for_mteam_request():
    check_requested_stop()
    with MTEAM_THREAD_LOCK, file_lock(MTEAM_REQUEST_LOCK_FILE):
        check_requested_stop()
        cooldown = read_json(MTEAM_LIMIT_FILE, {})
        if cooldown.get("resume") is False and cooldown.get("retry_at"):
            wait_for_check_deadline(cooldown["retry_at"])
        state = read_json(MTEAM_REQUEST_STATE_FILE, {})
        interval = get_settings().get("mteam_request_interval_seconds", MTEAM_MIN_REQUEST_INTERVAL)
        next_request_at = float(state.get("next_request_at", 0) or 0)
        delay = max(0.0, next_request_at - time.time())
        if delay:
            started = time.perf_counter()
            if getattr(MTEAM_POLL_CACHE, "run_id", ""):
                wait_for_check_deadline(next_request_at)
            else:
                time.sleep(delay)
            context = check_context()
            if context is not None:
                context.pace_seconds += time.perf_counter() - started
        write_json(MTEAM_REQUEST_STATE_FILE, {"next_request_at": time.time() + interval})


def wait_for_check_deadline(deadline):
    while True:
        check_requested_stop()
        if STOP_SCHEDULER:
            raise MTeamRequestInterrupted("后台调度器正在停止，当前请求未完成。")
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        time.sleep(min(1, remaining))


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def read_json(path, default, allow_types=()):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except UnicodeDecodeError as error:
        backup = backup_invalid_state_file(path)
        raise AppError(f"应用数据文件 {path.name} 编码无效，原文件已保留{f'，备份为 {backup.name}' if backup else ''}。请修复或恢复备份后重试。") from error
    except OSError as error:
        raise AppError(f"无法读取应用数据文件 {path.name}：{error}") from error
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as error:
        backup = backup_invalid_state_file(path)
        raise AppError(f"应用数据文件 {path.name} 已损坏，原文件已保留{f'，备份为 {backup.name}' if backup else ''}。请修复或恢复备份后重试。") from error
    if not isinstance(value, (type(default), *allow_types)):
        backup = backup_invalid_state_file(path)
        raise AppError(f"应用数据文件 {path.name} 的格式不正确，原文件已保留{f'，备份为 {backup.name}' if backup else ''}。请修复或恢复备份后重试。")
    return value


def backup_invalid_state_file(path):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f"{path.name}.corrupt-{stamp}-{os.getpid()}")
    try:
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)
        print(f"AVSubscribe: invalid state file {path}; preserved copy at {backup}", file=sys.stderr)
        return backup
    except OSError as error:
        print(f"AVSubscribe: invalid state file {path}; backup failed: {error}", file=sys.stderr)
        return None


def write_json(path, value):
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_ROOT, 0o700)
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(temporary, 0o600)
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def ensure_video_columns(connection, table, definitions):
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if all(name in columns for name, _declaration in definitions):
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for name, declaration in definitions:
            if name not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def connect_video_database():
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_ROOT, 0o700)
    connection = sqlite3.connect(LOCAL_VIDEO_DATABASE, timeout=10)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS local_videos (
            subscription_id TEXT NOT NULL,
            code TEXT NOT NULL,
            rank_json TEXT NOT NULL,
            rank_source TEXT NOT NULL,
            rank_title TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (subscription_id, code)
        );
        CREATE TABLE IF NOT EXISTS local_video_files (
            subscription_id TEXT NOT NULL,
            code TEXT NOT NULL,
            path TEXT NOT NULL,
            name TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            PRIMARY KEY (subscription_id, code, path),
            FOREIGN KEY (subscription_id, code) REFERENCES local_videos(subscription_id, code) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS local_video_files_by_code ON local_video_files(code);
        CREATE TABLE IF NOT EXISTS local_video_covers (
            directory TEXT NOT NULL,
            code TEXT NOT NULL,
            source_id TEXT NOT NULL,
            source_url TEXT NOT NULL,
            filename TEXT NOT NULL,
            dmm_code TEXT NOT NULL DEFAULT '',
            poster_filename TEXT NOT NULL DEFAULT '',
            poster_cover_mtime_ns INTEGER NOT NULL DEFAULT 0,
            poster_crop_version INTEGER NOT NULL DEFAULT 0,
            http_validator_json TEXT NOT NULL DEFAULT '',
            preferred_source_url TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (directory, code)
        );
        CREATE TABLE IF NOT EXISTS local_video_screenshots (
            directory TEXT NOT NULL,
            code TEXT NOT NULL,
            position INTEGER NOT NULL,
            source_url TEXT NOT NULL,
            filename TEXT NOT NULL,
            large_checked INTEGER NOT NULL DEFAULT 0,
            http_validator_json TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (directory, code, position)
        );
        CREATE TABLE IF NOT EXISTS dmm_screenshot_catalog (
            dmm_code TEXT PRIMARY KEY,
            urls_json TEXT NOT NULL,
            checked_at REAL NOT NULL,
            base_info_json TEXT,
            series TEXT NOT NULL DEFAULT '',
            text_data TEXT NOT NULL DEFAULT '',
            title TEXT,
            base_info_zh_json TEXT,
            series_zh TEXT,
            text_data_zh TEXT,
            title_zh TEXT,
            response_json TEXT,
            hashtag_translation_version INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS mteam_detail_cache (
            mteam_id TEXT PRIMARY KEY,
            response_json TEXT NOT NULL,
            checked_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mteam_option_cache (
            endpoint TEXT PRIMARY KEY,
            response_json TEXT NOT NULL,
            checked_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS actresses (
            source_name TEXT PRIMARY KEY,
            chinese_name TEXT NOT NULL DEFAULT '',
            canonical_name TEXT NOT NULL DEFAULT '',
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            profile_json TEXT NOT NULL DEFAULT '',
            profile_checked_at REAL NOT NULL DEFAULT 0
        );
    """)
    ensure_video_columns(connection, "local_videos", (("added_at", "TEXT NOT NULL DEFAULT ''"),))
    ensure_video_columns(connection, "local_video_files", (
        ("mteam_id", "TEXT NOT NULL DEFAULT ''"),
        ("torrent_hash", "TEXT NOT NULL DEFAULT ''"),
        ("rank_json", "TEXT NOT NULL DEFAULT '[0,0,0]'"),
        ("rank_source", "TEXT NOT NULL DEFAULT ''"),
        ("rank_title", "TEXT NOT NULL DEFAULT ''"),
        ("subtitle", "TEXT NOT NULL DEFAULT ''"),
        ("cover_url", "TEXT NOT NULL DEFAULT ''"),
        ("library_dmm_code", "TEXT NOT NULL DEFAULT ''"),
        ("nfo_title", "TEXT NOT NULL DEFAULT ''"),
        ("nfo_original_title", "TEXT NOT NULL DEFAULT ''"),
        ("nfo_date", "TEXT"),
    ))
    ensure_video_columns(connection, "local_video_screenshots", (
        ("large_checked", "INTEGER NOT NULL DEFAULT 0"),
        ("http_validator_json", "TEXT NOT NULL DEFAULT ''"),
    ))
    ensure_video_columns(connection, "local_video_covers", (
        ("dmm_code", "TEXT NOT NULL DEFAULT ''"),
        ("poster_filename", "TEXT NOT NULL DEFAULT ''"),
        ("poster_cover_mtime_ns", "INTEGER NOT NULL DEFAULT 0"),
        ("poster_crop_version", "INTEGER NOT NULL DEFAULT 0"),
        ("http_validator_json", "TEXT NOT NULL DEFAULT ''"),
        ("preferred_source_url", "TEXT NOT NULL DEFAULT ''"),
    ))
    ensure_video_columns(connection, "dmm_screenshot_catalog", (
        ("base_info_json", "TEXT"), ("series", "TEXT NOT NULL DEFAULT ''"), ("text_data", "TEXT NOT NULL DEFAULT ''"),
        ("base_info_zh_json", "TEXT"), ("series_zh", "TEXT"), ("text_data_zh", "TEXT"),
        ("title", "TEXT"), ("title_zh", "TEXT"),
        ("response_json", "TEXT"),
        ("release_date", "TEXT NOT NULL DEFAULT ''"),
        ("hashtag_translation_version", "INTEGER NOT NULL DEFAULT 0"),
    ))
    ensure_video_columns(connection, "actresses", (
        ("canonical_name", "TEXT NOT NULL DEFAULT ''"),
        ("profile_json", "TEXT NOT NULL DEFAULT ''"),
        ("profile_checked_at", "REAL NOT NULL DEFAULT 0"),
    ))
    if connection.execute("PRAGMA user_version").fetchone()[0] < 2:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] < 2:
                for response_json, base_info, checked_at in connection.execute(
                    """SELECT response_json, base_info_json, checked_at FROM dmm_screenshot_catalog
                       WHERE response_json IS NOT NULL OR base_info_json IS NOT NULL ORDER BY checked_at"""
                ):
                    try:
                        response = json.loads(response_json) if response_json is not None else None
                    except (ValueError, RecursionError):
                        response = None
                    insert_cached_dmm_actresses(connection, response, base_info, checked_at)
                connection.execute("PRAGMA user_version = 2")
    if connection.execute("PRAGMA user_version").fetchone()[0] < 3:
        try:
            records_by_subscription = read_json(RECORDS_FILE, {})
        except AppError:
            records_by_subscription = {}
        if not isinstance(records_by_subscription, dict):
            records_by_subscription = {}
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] < 3:
                for subscription_id, subscription_records in records_by_subscription.items():
                    if not isinstance(subscription_records, dict):
                        continue
                    for code, record in subscription_records.items():
                        files = record.get("local_files") if isinstance(record, dict) else None
                        if not isinstance(files, dict):
                            continue
                        indexed = connection.execute(
                            "SELECT path FROM local_video_files WHERE subscription_id=? AND code=?",
                            (subscription_id, code),
                        ).fetchall()
                        indexed_by_path = {os.path.normcase(os.path.realpath(row[0])): row[0] for row in indexed}
                        for path, metadata in files.items():
                            info_hash = str((metadata or {}).get("torrent_hash", "")).strip().lower() if isinstance(metadata, dict) else ""
                            indexed_path = indexed_by_path.get(os.path.normcase(os.path.realpath(path)))
                            if indexed_path and re.fullmatch(r"[0-9a-f]{40,64}", info_hash):
                                connection.execute(
                                    """UPDATE local_video_files SET torrent_hash=?
                                       WHERE subscription_id=? AND code=? AND path=? AND torrent_hash=''""",
                                    (info_hash, subscription_id, code, indexed_path),
                                )
                connection.execute("PRAGMA user_version = 3")
    if connection.execute("PRAGMA user_version").fetchone()[0] < 4:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] < 4:
                connection.execute("UPDATE local_videos SET added_at=updated_at WHERE added_at=''")
                catalog = connection.execute(
                    "SELECT dmm_code, response_json, base_info_json FROM dmm_screenshot_catalog WHERE release_date=''"
                )
                connection.executemany("UPDATE dmm_screenshot_catalog SET release_date=? WHERE dmm_code=?",
                                       ((video_library.cached_release_date(raw, base), code) for code, raw, base in catalog))
                connection.execute("CREATE INDEX IF NOT EXISTS library_nfo_backfill ON local_video_files(subscription_id, code, path) WHERE nfo_date IS NULL")
                connection.execute("PRAGMA user_version = 4")
    os.chmod(LOCAL_VIDEO_DATABASE, 0o600)
    return connection


def upsert_dmm_actresses(connection, actress_list, *, update_seen=True):
    with connection:
        return insert_dmm_actresses(connection, actress_list, time.time(), update_seen=update_seen)


def insert_dmm_actresses(connection, actress_list, discovered_at, *, update_seen=True):
    if not isinstance(actress_list, list):
        return 0
    names = list(dict.fromkeys(
        value.strip() for value in actress_list
        if isinstance(value, str) and value.strip() and len(value.strip()) <= 120
        and not re.search(r"[\x00-\x1f\x7f]", value.strip())
    ))
    if not names:
        return 0
    conflict = "DO UPDATE SET last_seen=max(actresses.last_seen, excluded.last_seen)" if update_seen else "DO NOTHING"
    connection.executemany(
        f"""INSERT INTO actresses(source_name, chinese_name, first_seen, last_seen) VALUES (?, '', ?, ?)
            ON CONFLICT(source_name) {conflict}""",
        [(name, discovered_at, discovered_at) for name in names],
    )
    return len(names)


def insert_cached_dmm_actresses(connection, response, base_info, checked_at):
    data = result_data(response) if isinstance(response, dict) else None
    names = data.get("actressList") if isinstance(data, dict) else None
    return (insert_dmm_actresses(connection, names, checked_at, update_seen=False)
            or insert_dmm_actresses(connection, dmm_cast_names(base_info), checked_at, update_seen=False))


ACTRESS_FIELDS = "source_name, chinese_name, canonical_name, first_seen, last_seen, profile_json, profile_checked_at"
ACTRESS_GROUP = "COALESCE(NULLIF(canonical_name, ''), source_name)"


def actress_list_item(row, now):
    source_name, chinese_name, canonical_name, first_seen, last_seen, profile, checked_at = row
    return {"source_name": source_name, "chinese_name": chinese_name, "canonical_name": canonical_name,
            "first_seen": first_seen, "last_seen": last_seen,
            "profile": json.loads(profile) if profile else None,
            "profile_pending": actress_profile_due(profile, checked_at, now)}


def list_actresses():
    now = time.time()
    with closing(connect_video_database()) as connection:
        return [
            actress_list_item(row, now) for row in connection.execute(
                f"SELECT {ACTRESS_FIELDS} FROM actresses ORDER BY source_name COLLATE NOCASE"
            )
        ]


def actress_name_options():
    with closing(connect_video_database()) as connection:
        return [
            {"source_name": source, "chinese_name": chinese, "canonical_name": canonical}
            for source, chinese, canonical in connection.execute(
                "SELECT source_name, chinese_name, canonical_name FROM actresses ORDER BY source_name COLLATE NOCASE"
            )
        ]


def actress_search_text(value):
    return unicodedata.normalize("NFKC", value).casefold()


def actress_page(keyword="", limit=50, after=None):
    try:
        limit = int(limit)
        if not 1 <= limit <= 100:
            raise ValueError()
        cursor = json.loads(after) if after is not None else [None, None, None]
        if after is not None and (
            not isinstance(cursor, list) or len(cursor) != 3 or type(cursor[0]) is not int
            or cursor[0] not in (0, 1) or not all(isinstance(value, str) and len(value) <= 500 for value in cursor[1:])
        ):
            raise ValueError()
    except (TypeError, ValueError, RecursionError) as error:
        raise AppError("女优列表分页参数无效。") from error
    terms = actress_search_text(keyword).split()
    if len(keyword) > 500 or len(terms) > 20:
        raise AppError("女优搜索关键字过长。")

    fields = ["group_name",
              "COALESCE(MAX(CASE WHEN source_name = group_name THEN has_chinese END), 0) AS has_chinese"]
    for index in range(len(terms)):
        fields.append(
            f"MAX(instr(name_key(source_name), ?) > 0 OR instr(name_key(chinese_name), ?) > 0 "
            f"OR instr(name_key(group_name), ?) > 0) AS match_{index}"
        )
    matches = " AND ".join(f"match_{index}" for index in range(len(terms))) or "1"
    filters = f"""WITH grouped AS (
        SELECT {', '.join(fields)} FROM (
            SELECT source_name, chinese_name, {ACTRESS_GROUP} AS group_name,
                   length(trim(chinese_name)) > 0 AS has_chinese FROM actresses
        ) GROUP BY group_name
    ), matched AS (
        SELECT group_name, has_chinese, name_key(group_name) AS sort_name FROM grouped WHERE {matches}
    )"""
    parameters = [term for term in terms for _ in range(3)]
    with closing(connect_video_database()) as connection:
        connection.create_function("name_key", 1, actress_search_text, deterministic=True)
        connection.execute("BEGIN")
        total = connection.execute("SELECT COUNT(DISTINCT " + ACTRESS_GROUP + ") FROM actresses").fetchone()[0]
        count = connection.execute(filters + " SELECT COUNT(*) FROM matched", parameters).fetchone()[0] if terms else total
        page = connection.execute(
            filters + """ SELECT has_chinese, sort_name, group_name FROM matched
                WHERE ? IS NULL OR (has_chinese, sort_name, group_name) > (?, ?, ?)
                ORDER BY has_chinese, sort_name, group_name LIMIT ?""",
            [*parameters, cursor[0], *cursor, limit + 1],
        ).fetchall()
        groups = {name: [] for _, _, name in page[:limit]}
        if groups:
            now = time.time()
            placeholders = ",".join("?" for _ in groups)
            rows = connection.execute(
                f"SELECT {ACTRESS_GROUP}, {ACTRESS_FIELDS} FROM actresses "
                f"WHERE {ACTRESS_GROUP} IN ({placeholders}) ORDER BY source_name COLLATE NOCASE, source_name",
                tuple(groups),
            )
            for name, *row in rows:
                groups[name].append(actress_list_item(row, now))
        return {"items": [{"name": name, "members": rows} for name, rows in groups.items()],
                "total": total, "matched": count,
                "next_cursor": json.dumps(page[limit - 1], ensure_ascii=False) if len(page) > limit else None}


def actress_profile_due(profile, checked_at, now):
    ttl = MTEAM_ACTRESS_PROFILE_TTL if profile else MTEAM_ACTRESS_PROFILE_MISS_TTL
    return not checked_at or not 0 <= now - checked_at < ttl


def showcase_name_key(name):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name).casefold()).translate(str.maketrans("亜亞", "亚亚"))


def showcase_profile(entry):
    identifier = str(entry.get("id", ""))
    if not re.fullmatch(r"[0-9]+", identifier):
        raise AppError("M-Team 女优资料缺少有效的展示 ID。")
    note = entry.get("note")
    if isinstance(note, str):
        try:
            note = json.loads(note)
        except (ValueError, RecursionError):
            note = None
    note = note if isinstance(note, dict) else {}

    def text(value):
        return value.strip()[:160] if isinstance(value, str) else ""

    def number(value, minimum, maximum):
        value = str(value)
        return value if re.fullmatch(r"[0-9]{1,4}", value) and minimum <= int(value) <= maximum else ""

    def avatar_url():
        for key in ("pic", "pic1", "pic2"):
            path = text(entry.get(key))
            if path.startswith(MTEAM_API_BASE + "/upload/"):
                path = path.removeprefix(MTEAM_API_BASE + "/upload/")
            if re.fullmatch(r"showcase/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:jpe?g|png|webp|gif)", path, re.IGNORECASE):
                return f"{MTEAM_API_BASE}/upload/{path}"
        return ""

    size = note.get("size") if isinstance(note.get("size"), dict) else {}
    active = note.get("active") if isinstance(note.get("active"), dict) else {}
    birthday = text(note.get("birthday"))
    return {
        "showcase_id": identifier,
        "name": text(entry.get("cntitle")),
        "romanized_name": text(entry.get("entitle")),
        "reading": text(note.get("reading")),
        "birthday": birthday if re.fullmatch(r"\d{4}-\d{2}-\d{2}", birthday) else "",
        "height_cm": number(size.get("height"), 1, 300),
        "origin": text(note.get("origin")),
        "blood_type": text(note.get("blood")),
        "active_start": number(active.get("start"), 1900, 9999),
        "active_end": number(active.get("end"), 1900, 9999),
        "avatar_url": avatar_url(),
    }


def subscription_actress_index(connection):
    matches_by_name = {}
    profiles_by_source = {}
    for source, chinese, canonical, profile, checked_at in connection.execute(
        "SELECT source_name, chinese_name, canonical_name, profile_json, profile_checked_at FROM actresses"
    ):
        if not canonical:
            profiles_by_source[source] = (chinese, profile, checked_at)
        for name in (source, chinese):
            if name and (key := showcase_name_key(name)):
                matches_by_name.setdefault(key, set()).add(canonical or source)
    return matches_by_name, profiles_by_source


def get_subscription_actress_profile(subscription_id):
    subscription = next((item for item in list_subscriptions() if item["id"] == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    performer = subscription["performer"]
    with closing(connect_video_database()) as connection:
        names, _ = subscription_actress_index(connection)
    matches = names.get(showcase_name_key(performer), ())
    if len(matches) > 1:
        return {"profile": None, "profile_pending": False, "chinese_name": ""}
    source_name = next(iter(matches), performer)
    return get_actress_profile({"source_name": source_name}, allow_new=not matches, include_chinese_name=True)


def get_actress_profile(payload, *, allow_new=False, include_chinese_name=False):
    if not isinstance(payload, dict) or not isinstance(source_name := payload.get("source_name"), str):
        raise AppError("女优原名无效。")

    def profile_result():
        value = {"profile": json.loads(profile) if profile else None, "profile_pending": pending}
        if include_chinese_name:
            value["chinese_name"] = chinese_name
        return value

    with closing(connect_video_database()) as connection:
        row = connection.execute("SELECT canonical_name FROM actresses WHERE source_name=?", (source_name,)).fetchone()
        if row is None and not allow_new:
            raise AppError("找不到该女优。")
        if row is not None:
            source_name = row[0] or source_name
        chinese_name, profile, checked_at = connection.execute(
            "SELECT chinese_name, profile_json, profile_checked_at FROM actresses WHERE source_name=?", (source_name,),
        ).fetchone() or ("", "", 0)
        pending = actress_profile_due(profile, checked_at, time.time())
        if not pending:
            return profile_result()
        aliases = [row[0] for row in connection.execute(
            "SELECT source_name FROM actresses WHERE canonical_name=? ORDER BY source_name", (source_name,),
        )]
    names = {showcase_name_key(name) for name in (source_name, chinese_name, *aliases) if name}
    token = get_settings().get("mteam_token")
    if not token:
        return profile_result()
    fetched = None
    japanese_variant = source_name.translate(str.maketrans("亚亞", "亜亜"))
    keywords = list(dict.fromkeys(name for name in (source_name, japanese_variant, *aliases, chinese_name) if name))[:2]
    for keyword in keywords:
        response = mteam_json("/dmm/showcase/search", token, {"keyword": keyword, "pageNumber": 1, "pageSize": 20})
        result = result_data(response)
        if not isinstance(result, list):
            raise AppError("M-Team 女优搜索结果结构无法识别。")
        exact = {}
        for entry in result:
            if not isinstance(entry, dict) or not str(entry.get("id", "")).isdigit():
                continue
            for field in ("cntitle", "entitle"):
                name = entry.get(field)
                if isinstance(name, str) and (key := showcase_name_key(name)) in names:
                    exact.setdefault(key, {})[str(entry["id"])] = entry
        for name in (source_name, chinese_name, *aliases):
            matches = exact.get(showcase_name_key(name), {}) if name else {}
            if matches:
                if len(matches) == 1:
                    fetched = showcase_profile(next(iter(matches.values())))
                break
        if fetched:
            break
    if fetched:
        profile = json.dumps(fetched, ensure_ascii=False, separators=(",", ":"))
    if row is not None or fetched:
        with closing(connect_video_database()) as connection, connection:
            checked_at = time.time()
            if row is None:
                if fetched["name"] and showcase_name_key(fetched["name"]) == showcase_name_key(source_name):
                    source_name = fetched["name"]
                insert_dmm_actresses(connection, [source_name], checked_at, update_seen=False)
            connection.execute(
                "UPDATE actresses SET profile_json=?, profile_checked_at=? WHERE source_name=? AND canonical_name=''",
                (profile, checked_at, source_name),
            )
    pending = False
    return profile_result()


def save_actress_translation(payload, *, create=False):
    if not isinstance(payload, dict):
        raise AppError("女优译名请求无效。")
    source_name = payload.get("source_name")
    chinese_name = payload.get("chinese_name", "")
    if (not isinstance(source_name, str) or not source_name.strip() or len(source_name.strip()) > 120
            or re.search(r"[\x00-\x1f\x7f]", source_name.strip())):
        raise AppError("女优原名无效。")
    if (not isinstance(chinese_name, str) or len(chinese_name.strip()) > 120
            or re.search(r"[\x00-\x1f\x7f]", chinese_name.strip())):
        raise AppError("女优中文名须为单行文字，最多 120 个字符。")
    source_name = source_name.strip()
    chinese_name = chinese_name.strip()
    connection = connect_video_database()
    try:
        with connection:
            if create:
                created_at = time.time()
                cursor = connection.execute(
                    """INSERT INTO actresses(source_name, chinese_name, first_seen, last_seen)
                       VALUES (?, ?, ?, ?) ON CONFLICT(source_name) DO NOTHING""",
                    (source_name, chinese_name, created_at, created_at),
                )
            else:
                cursor = connection.execute(
                    "UPDATE actresses SET chinese_name=? WHERE source_name=?",
                    (chinese_name, source_name),
                )
        if not cursor.rowcount:
            raise AppError("该原名已存在，请在列表中编辑。" if create else "找不到该女优。")
    finally:
        connection.close()
    return {"source_name": source_name, "chinese_name": chinese_name}


def merge_actress_name(payload):
    if not isinstance(payload, dict):
        raise AppError("女优名字归并请求无效。")
    source_name = payload.get("source_name")
    canonical_name = payload.get("canonical_name", "")
    if (not isinstance(source_name, str) or not source_name.strip() or len(source_name.strip()) > 120
            or re.search(r"[\x00-\x1f\x7f]", source_name.strip())):
        raise AppError("女优原名无效。")
    if (not isinstance(canonical_name, str) or len(canonical_name.strip()) > 120
            or re.search(r"[\x00-\x1f\x7f]", canonical_name.strip())):
        raise AppError("归并目标无效。")
    source_name = source_name.strip()
    canonical_name = canonical_name.strip()
    if source_name == canonical_name:
        raise AppError("不能将女优归并到自身。")
    connection = connect_video_database()
    try:
        with connection:
            source = connection.execute(
                "SELECT chinese_name, canonical_name FROM actresses WHERE source_name=?", (source_name,),
            ).fetchone()
            if not source:
                raise AppError("找不到要归并的女优原名。")
            if canonical_name:
                target = connection.execute(
                    "SELECT chinese_name, canonical_name FROM actresses WHERE source_name=?", (canonical_name,),
                ).fetchone()
                if not target:
                    raise AppError("找不到归并目标女优。")
                if target[1]:
                    raise AppError("归并目标已是别名，请选择独立女优。")
                if source[1] and source[1] == canonical_name:
                    raise AppError("该名字已经归属于目标女优。")
                if not target[0] and source[0]:
                    connection.execute(
                        "UPDATE actresses SET chinese_name=? WHERE source_name=?", (source[0], canonical_name),
                    )
                connection.execute(
                    "UPDATE actresses SET canonical_name=? WHERE canonical_name=?", (canonical_name, source_name),
                )
                connection.execute(
                    "UPDATE actresses SET canonical_name=? WHERE source_name=?", (canonical_name, source_name),
                )
            else:
                if not source[1]:
                    raise AppError("该女优已经是独立名称。")
                connection.execute("UPDATE actresses SET canonical_name='' WHERE source_name=?", (source_name,))
    finally:
        connection.close()
    return {"source_name": source_name, "canonical_name": canonical_name}


def get_actress_translations(connection):
    entries = {
        source_name: {"chinese_name": chinese_name, "canonical_name": canonical_name}
        for source_name, chinese_name, canonical_name in connection.execute(
            "SELECT source_name, chinese_name, canonical_name FROM actresses"
        )
    }
    groups = {}
    for source_name, entry in entries.items():
        canonical = entry["canonical_name"] or source_name
        groups.setdefault(canonical, []).append(source_name)
    translations = {}
    for canonical, members in groups.items():
        translation = entries.get(canonical, {}).get("chinese_name", "")
        if not translation:
            translation = next((entries[name]["chinese_name"] for name in sorted(members)
                                if entries[name]["chinese_name"]), "")
        if translation:
            translations.update({name: translation for name in members})
    return translations


def sync_video_database(subscription_id, indexed_rows, known_subscriptions):
    connection = connect_video_database()
    try:
        with connection:
            # Take a write lock before comparing with the existing index.
            connection.execute("BEGIN IMMEDIATE")
            changes = connection.total_changes
            known_ids = sorted(known_subscriptions)
            if known_ids:
                placeholders = ",".join("?" for _ in known_ids)
                connection.execute(f"DELETE FROM local_videos WHERE subscription_id NOT IN ({placeholders})", known_ids)
            saved_rows = {code: (rank, source, title) for code, rank, source, title in connection.execute(
                "SELECT code, rank_json, rank_source, rank_title FROM local_videos WHERE subscription_id=?", (subscription_id,),
            )}
            saved_files = {(code, path): data for code, path, *data in connection.execute(
                """SELECT code, path, name, size, mtime_ns, mteam_id, torrent_hash, rank_json, rank_source, rank_title, subtitle, cover_url,
                          library_dmm_code, nfo_title, nfo_original_title, nfo_date
                   FROM local_video_files WHERE subscription_id=?""", (subscription_id,),
            )}
            for row in indexed_rows:
                code = row["code"]
                group = (json.dumps(row["rank"]), row["rank_source"], row["rank_title"])
                if saved_rows.pop(code, None) != group:
                    connection.execute(
                        """INSERT INTO local_videos(subscription_id, code, rank_json, rank_source, rank_title, updated_at, added_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(subscription_id, code) DO UPDATE SET
                           rank_json=excluded.rank_json, rank_source=excluded.rank_source,
                           rank_title=excluded.rank_title, updated_at=excluded.updated_at""",
                        (subscription_id, code, *group, row["updated_at"], row["updated_at"]),
                    )
                for item in row["files"]:
                    path = item["path"]
                    previous_file = saved_files.get((code, path), [])
                    torrent_hash = str(item.get("torrent_hash") or (previous_file[4] if len(previous_file) > 4 else "") or "")
                    data = [item["name"], item["size"], item["mtime_ns"], item.get("mteam_id", ""),
                            torrent_hash,
                            json.dumps(item.get("rank", [0, 0, 0])), item.get("rank_source", ""),
                            item.get("rank_title", ""), item.get("subtitle", ""), item.get("cover_url", ""),
                            item.get("library_dmm_code", ""), item.get("nfo_title", ""),
                            item.get("nfo_original_title", ""), item.get("nfo_date", "")]
                    if saved_files.pop((code, path), None) != data:
                        connection.execute(
                            """INSERT INTO local_video_files(subscription_id, code, path, name, size, mtime_ns, mteam_id,
                               torrent_hash, rank_json, rank_source, rank_title, subtitle, cover_url,
                               library_dmm_code, nfo_title, nfo_original_title, nfo_date)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                               ON CONFLICT(subscription_id, code, path) DO UPDATE SET name=excluded.name, size=excluded.size,
                               mtime_ns=excluded.mtime_ns, mteam_id=excluded.mteam_id, torrent_hash=excluded.torrent_hash,
                               rank_json=excluded.rank_json,
                               rank_source=excluded.rank_source, rank_title=excluded.rank_title,
                               subtitle=excluded.subtitle, cover_url=excluded.cover_url,
                               library_dmm_code=excluded.library_dmm_code, nfo_title=excluded.nfo_title,
                               nfo_original_title=excluded.nfo_original_title, nfo_date=excluded.nfo_date""",
                            (subscription_id, code, path, *data),
                        )
            connection.executemany("DELETE FROM local_video_files WHERE subscription_id=? AND code=? AND path=?",
                                   ((subscription_id, code, path) for code, path in saved_files))
            connection.executemany("DELETE FROM local_videos WHERE subscription_id=? AND code=?",
                                   ((subscription_id, code) for code in saved_rows))
            performance_count("index_writes", connection.total_changes - changes)
    finally:
        connection.close()


def find_indexed_local_releases(code, exclude_subscription_id):
    connection = connect_video_database()
    try:
        rows = connection.execute(
            """SELECT f.subscription_id, f.path, f.size, f.mtime_ns, f.rank_json
               FROM local_video_files AS f
               WHERE f.code = ? AND f.subscription_id != ?""",
            (code, exclude_subscription_id),
        ).fetchall()
        valid = []
        stale = []
        for subscription_id, value, saved_size, saved_mtime, rank_json in rows:
            path = Path(value)
            try:
                if path.is_symlink() or path.suffix.casefold() not in VIDEO_EXTENSIONS:
                    stale.append((subscription_id, value))
                    continue
                path.resolve(strict=True)
            except OSError:
                stale.append((subscription_id, value))
                continue
            try:
                stat = path.stat()
                rank = json.loads(rank_json)
                valid.append({
                    "subscription_id": subscription_id,
                    "path": str(path),
                    "rank": rank if isinstance(rank, list) else [0, 0, 0],
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "stale_metadata": stat.st_size != saved_size or stat.st_mtime_ns != saved_mtime,
                })
            except (OSError, ValueError, TypeError):
                stale.append((subscription_id, value))
        if stale:
            with connection:
                connection.executemany(
                    "DELETE FROM local_video_files WHERE subscription_id = ? AND code = ? AND path = ?",
                    [(subscription_id, code, value) for subscription_id, value in stale],
                )
        return valid
    finally:
        connection.close()


def find_indexed_local_release(code, exclude_subscription_id, target_dir):
    target_root = Path(target_dir).resolve()
    valid = []
    for item in find_indexed_local_releases(code, exclude_subscription_id):
        try:
            Path(item["path"]).resolve(strict=True).relative_to(target_root)
        except ValueError:
            valid.append(item)
        except OSError:
            continue
    return max(valid, key=lambda item: (local_wash_rank(item["rank"]), item["mtime_ns"])) if valid else None


def delete_video_database_subscription(subscription_id):
    connection = connect_video_database()
    try:
        with connection:
            connection.execute("DELETE FROM local_videos WHERE subscription_id = ?", (subscription_id,))
    finally:
        connection.close()


def log_event(message, level="info", event="status", subscription=""):
    round_id = getattr(MTEAM_POLL_CACHE, "round_id", "")
    limit = http_debug.MAX_MESSAGE if event == "debug_http_response" else 2000
    entry = {"time": now_iso(), "level": level, "event": event, "subscription": subscription, "message": str(message)[:limit], "round_id": round_id}
    connection = connect_log_database()
    try:
        with connection:
            connection.execute(
                "INSERT INTO activity_logs(time, level, event, subscription, message, round_id) VALUES (?, ?, ?, ?, ?, ?)",
                (entry["time"], entry["level"], entry["event"], entry["subscription"], entry["message"], entry["round_id"]),
            )
            prune_activity_logs(connection)
    finally:
        connection.close()


def log_debug(settings, message, subscription=""):
    if settings.get("debug_mode", False):
        log_event(message, level="debug", event="debug_decision", subscription=subscription)


def normalize_mapped_path(value):
    text = str(value or "").strip().replace("\\", "/")
    return posixpath.normpath(text) if text else ""


def migrate_qb_subscription_task_classification(downloader, records, subscriptions):
    """Classify legacy subscription torrents once, without touching unrelated tasks."""
    if getattr(downloader, "config", {}).get("type") != "qbittorrent":
        return None
    identity = hashlib.sha256(json.dumps(
        [getattr(downloader, "base", ""), downloader.config.get("username", "")],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    state_path = DATA_ROOT / QB_SUBSCRIPTION_CLASSIFICATION_FILE
    lock_path = state_path.with_suffix(".lock")
    with file_lock(lock_path):
        try:
            state = read_json(state_path, {})
        except AppError:
            state = {}
        completed = state.get("completed", {}) if isinstance(state, dict) else {}
        if identity in completed:
            return {"already_migrated": True, "categorized": 0, "tagged": 0}

        downloader.ensure_subscription_category()
        tasks = downloader.list_tasks()
        referenced_hashes = set()
        for subscription_records in (records or {}).values():
            if not isinstance(subscription_records, dict):
                continue
            for item in subscription_records.values():
                if not isinstance(item, dict):
                    continue
                for release in (item.get("current"), item.get("pending")):
                    if isinstance(release, dict) and release.get("hash"):
                        referenced_hashes.add(str(release["hash"]).strip().lower())

        roots = {}
        for subscription in subscriptions or ():
            root = normalize_mapped_path(subscription.get("download_dir", ""))
            if root:
                roots.setdefault(root, []).append(subscription)

        selected = set()
        for raw_hash, task in (tasks or {}).items():
            info_hash = str(raw_hash).strip().lower()
            tags = {tag.strip() for tag in str(task.get("tags") or "").split(",") if tag.strip()}
            if QB_SUBSCRIPTION_TAG in tags or info_hash in referenced_hashes:
                selected.add(info_hash)
                continue
            # Older app-created downloads can predate both the tag and durable hash records.
            # Infer ownership only when the save path maps to exactly one subscription.
            code = normalize_code(task.get("name", ""))
            save_path = normalize_mapped_path(task.get("save_path", ""))
            if not code or not save_path:
                continue
            owner_ids = set()
            for root, owners in roots.items():
                if save_path in (root, normalize_mapped_path(posixpath.join(root, code))):
                    owner_ids.update(str(owner.get("id", "")) for owner in owners if owner.get("id"))
            if len(owner_ids) == 1:
                selected.add(info_hash)

        tags_to_add, categories_to_set = [], []
        for info_hash in sorted(selected):
            task = tasks.get(info_hash, {})
            tags = {tag.strip() for tag in str(task.get("tags") or "").split(",") if tag.strip()}
            if QB_SUBSCRIPTION_TAG not in tags:
                tags_to_add.append(info_hash)
            if str(task.get("category") or "") != QB_SUBSCRIPTION_CATEGORY:
                categories_to_set.append(info_hash)
        for offset in range(0, len(tags_to_add), 100):
            check_requested_stop()
            downloader.add_task_tags(tags_to_add[offset:offset + 100], [QB_SUBSCRIPTION_TAG])
        for offset in range(0, len(categories_to_set), 100):
            check_requested_stop()
            downloader.set_task_category(categories_to_set[offset:offset + 100], QB_SUBSCRIPTION_CATEGORY)

        state = state if isinstance(state, dict) else {}
        completed = state.get("completed", {})
        completed = completed if isinstance(completed, dict) else {}
        completed[identity] = {
            "completed_at": now_iso(),
            "tasks": len(selected),
            "tagged": len(tags_to_add),
            "categorized": len(categories_to_set),
        }
        state["completed"] = completed
        write_json(state_path, state)
        return {
            "already_migrated": False,
            "tasks": len(selected),
            "tagged": len(tags_to_add),
            "categorized": len(categories_to_set),
        }


def log_http_json(service, endpoint, status, raw=None, *, elapsed=None, cache_source="", cached_data=None, request_payload=None,
                  secrets=(), code="", settings=None, subscription=None):
    if not raw and not cache_source:
        return
    try:
        if raw:
            prefix = raw[:128]
            if isinstance(prefix, bytes):
                prefix = prefix.decode("utf-8-sig", errors="replace")
            if not prefix.lstrip().startswith(("{", "[")):
                return
        settings = get_settings() if settings is None else settings
        if not settings.get("debug_mode"):
            return
        endpoint, _, query = endpoint.partition("?")
        number, body = code, ""
        protected = (settings.get("mteam_token"), settings.get("azure_key"), settings.get("downloader", {}).get("password"), *secrets)
        if raw:
            preview = http_debug.response_preview(raw, endpoint, protected, normalize_code, code)
            if preview is None:
                return
            number, body = preview
        elif cached_data is not None:
            number, body = http_debug.response_data_preview(cached_data, endpoint, protected, normalize_code, code)
        if cache_source and status is None:
            status = 200
        origin = f"HTTP {status}" + ("(缓存)" if cache_source else "")
        title = f"{service} {endpoint} · {origin}" + (f" · {number}" if number else "")
        if elapsed is not None:
            duration = f"{elapsed * 1000:.0f} ms" if elapsed < 1 else f"{elapsed:.2f} 秒"
            title += f" · 耗时 {duration}"
        try:
            parameters = http_debug.request_preview(endpoint, query, request_payload, protected)
        except (TypeError, ValueError, RecursionError):
            parameters = ""
        if parameters:
            title += "\n请求参数：" + parameters
        maximum = http_debug.MAX_MESSAGE - len(title) - 1
        suffix = "\n…（响应过长，已截断）"
        if len(body) > maximum:
            body = body[:maximum - len(suffix)] + suffix
        log_event(title + ("\n" + body if body else ""), level="debug", event="debug_http_response",
                  subscription=getattr(MTEAM_POLL_CACHE, "performer", "") if subscription is None else subscription)
    except (AppError, OSError, ValueError, RecursionError, sqlite3.Error):
        pass


def log_http_error_json(service, endpoint, error, started, *, secrets=(), request_payload=None,
                        request_data=None, content_type=None):
    if error.fp is None:
        return
    elapsed = time.perf_counter() - started
    try:
        settings = get_settings()
        if settings.get("debug_mode"):
            read_started = time.perf_counter()
            body = error.read(1024 * 1024)
            elapsed += time.perf_counter() - read_started
            if request_data and len(request_data) <= 64 * 1024:
                try:
                    if content_type == "application/json":
                        request_payload = json.loads(request_data)
                    elif content_type == "application/x-www-form-urlencoded":
                        request_payload = http_debug.query_parameters(request_data.decode("ascii"))
                except (ValueError, RecursionError):
                    pass
            log_http_json(service, endpoint, error.code, body, elapsed=elapsed,
                          request_payload=request_payload, secrets=secrets, settings=settings)
    except (AppError, OSError, ValueError, http.client.HTTPException):
        pass


def log_poll_separator(phase, trigger, subscription_id=""):
    trigger_name = "手动检查" if trigger == "manual" else SCHEDULED_SCAN_LABELS.get(trigger, str(trigger))
    performer = ""
    if subscription_id:
        try:
            performer = next((item["performer"] for item in list_subscriptions() if item.get("id") == subscription_id), "")
        except AppError:
            pass
    log_event(f"本轮检查{phase} · {trigger_name}", event="run_separator", subscription=performer)


def log_poll_round_separator(phase, trigger, subscription_id="", round_id=""):
    previous_round_id = getattr(MTEAM_POLL_CACHE, "round_id", "")
    if round_id:
        MTEAM_POLL_CACHE.round_id = round_id
    if subscription_id:
        log_poll_separator(phase, trigger, subscription_id)
        MTEAM_POLL_CACHE.round_id = previous_round_id
        return
    try:
        subscriptions = list_subscriptions()
    except AppError:
        subscriptions = []
    if not subscriptions:
        log_poll_separator(phase, trigger)
        MTEAM_POLL_CACHE.round_id = previous_round_id
        return
    for subscription in subscriptions:
        log_poll_separator(phase, trigger, subscription.get("id", ""))
    MTEAM_POLL_CACHE.round_id = previous_round_id


def connect_log_database():
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_ROOT, 0o700)
    connection = sqlite3.connect(LOG_DATABASE_FILE, timeout=10)
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT NOT NULL,
            level TEXT NOT NULL,
            event TEXT NOT NULL,
            subscription TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            round_id TEXT NOT NULL DEFAULT ''
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS activity_logs_subscription_id ON activity_logs(subscription, id)")
    connection.execute("CREATE INDEX IF NOT EXISTS activity_logs_time ON activity_logs(time)")
    connection.execute("CREATE TABLE IF NOT EXISTS activity_log_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS completed_queue_tasks (
            id TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL,
            entry_json TEXT NOT NULL
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS completed_queue_tasks_time ON completed_queue_tasks(completed_at)")
    connection.commit()
    try:
        imported = connection.execute("SELECT 1 FROM activity_log_meta WHERE key = 'legacy_json_imported'").fetchone()
        if not imported:
            connection.execute("BEGIN IMMEDIATE")
            try:
                imported = connection.execute("SELECT 1 FROM activity_log_meta WHERE key = 'legacy_json_imported'").fetchone()
                if not imported:
                    try:
                        entries = read_json(LOG_FILE, [])
                    except AppError:
                        entries = []
                    connection.executemany(
                        "INSERT INTO activity_logs(time, level, event, subscription, message, round_id) VALUES (?, ?, ?, ?, ?, ?)",
                        [(str(item.get("time", "")), str(item.get("level", "info")), str(item.get("event", "status")), str(item.get("subscription", "")), str(item.get("message", ""))[:2000], str(item.get("round_id", ""))) for item in entries if isinstance(item, dict)],
                    )
                    connection.execute("INSERT INTO activity_log_meta(key, value) VALUES ('legacy_json_imported', '1')")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        os.chmod(LOG_DATABASE_FILE, 0o600)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


_last_log_prune = 0.0
_log_prune_lock = threading.Lock()


def prune_activity_logs(connection=None, force=False):
    global _last_log_prune
    now = time.monotonic()
    if not force and now - _last_log_prune < 600:
        return 0
    with _log_prune_lock:
        now = time.monotonic()
        if not force and now - _last_log_prune < 600:
            return 0
        own_connection = connection is None
        connection = connect_log_database() if own_connection else connection
        try:
            retention_days = get_settings().get("log_retention_days", 15)
            cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=retention_days)).isoformat(timespec="seconds")
            cursor = connection.execute("DELETE FROM activity_logs WHERE time < ?", (cutoff,))
            if own_connection:
                connection.commit()
            _last_log_prune = now
            return cursor.rowcount
        finally:
            if own_connection:
                connection.close()


LOG_CATEGORY_SQL = """CASE
    WHEN event = 'debug_http_response' THEN '接口响应'
    WHEN event GLOB 'repair_archive_*' THEN '归档'
    WHEN event GLOB 'repair_*' THEN '修复'
    WHEN event = 'debug_artwork' OR event = 'local_artwork_sync_started' THEN '本地资料'
    WHEN event GLOB 'debug_*' THEN '排查'
    WHEN event GLOB 'subtitle_*' THEN '字幕'
    WHEN event GLOB 'local_cover_*' THEN '封面'
    WHEN event GLOB 'local_screenshot_*' THEN '截图'
    WHEN event = 'local_nfo_sync' THEN 'NFO'
    WHEN event = 'dmm_actress_sync' THEN '女优资料'
    WHEN event = 'dmm_translation_failed' THEN '翻译'
    WHEN event GLOB 'local_scan_*' OR event GLOB 'local_video_*' OR event GLOB 'local_wash_*' OR event = 'orphan_sidecars_cleaned' THEN '本地'
    WHEN event GLOB 'mteam_*' THEN 'M-Team'
    WHEN event GLOB 'downloader_*' OR event GLOB 'existing_task_*' OR event GLOB 'duplicate_task*' THEN '下载器'
    WHEN event GLOB 'retry_*' OR event = 'waiting_retry' OR event GLOB '*rate_limited*' THEN '等待'
    WHEN event GLOB 'scheduler_*' OR event = 'state_error' THEN '系统'
    WHEN event = 'release' THEN '资源'
    WHEN event IN ('started', 'completed', 'failed', 'queued', 'check_queue_cancelled', 'subscription_started', 'subscription_completed', 'subscription_failed', 'request_interrupted') THEN '检查'
    ELSE '状态'
END"""


def get_logs(limit=500, after_id=None, before_id=None, keyword="", category="", subscription=None):
    limit = max(1, min(int(limit), 500))
    keyword = str(keyword or "").strip()
    category = str(category or "").strip()
    if len(keyword) > 500:
        raise AppError("日志搜索关键字过长。")
    if len(category) > 40:
        raise AppError("日志类型无效。")
    terms = keyword.split()
    if len(terms) > 20:
        raise AppError("日志搜索关键字最多支持 20 个词。")
    connection = connect_log_database()
    try:
        with connection:
            prune_activity_logs(connection)
        where = []
        parameters = []
        if after_id is not None:
            try:
                after_id = max(0, int(after_id))
            except (TypeError, ValueError):
                raise AppError("日志增量游标无效。")
            where.append("id > ?")
            parameters.append(after_id)
        elif before_id is not None:
            try:
                before_id = max(0, int(before_id))
            except (TypeError, ValueError):
                raise AppError("日志分页游标无效。")
            where.append("id < ?")
            parameters.append(before_id)
        if subscription is not None:
            subscription = str(subscription)
            if len(subscription) > 120:
                raise AppError("日志订阅范围无效。")
            where.append("subscription = ?")
            parameters.append(subscription)
        if category:
            where.append(f"(event = 'run_separator' OR ({LOG_CATEGORY_SQL}) = ?)")
            parameters.append(category)
        for term in terms:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append(f"(subscription LIKE ? ESCAPE '\\' COLLATE NOCASE OR event LIKE ? ESCAPE '\\' COLLATE NOCASE OR message LIKE ? ESCAPE '\\' COLLATE NOCASE OR ({LOG_CATEGORY_SQL}) LIKE ? ESCAPE '\\' COLLATE NOCASE)")
            pattern = f"%{escaped}%"
            parameters.extend((pattern, pattern, pattern, pattern))
        predicate = f"WHERE {' AND '.join(where)}" if where else ""
        if after_id is not None:
            rows = connection.execute(
                f"SELECT id, time, level, event, subscription, message, round_id FROM activity_logs {predicate} ORDER BY id ASC LIMIT ?",
                (*parameters, limit),
            ).fetchall()
        elif before_id is not None:
            rows = connection.execute(
                f"SELECT id, time, level, event, subscription, message, round_id FROM activity_logs {predicate} ORDER BY id DESC LIMIT ?",
                (*parameters, limit),
            ).fetchall()[::-1]
        else:
            rows = connection.execute(
                f"SELECT id, time, level, event, subscription, message, round_id FROM activity_logs {predicate} ORDER BY id DESC LIMIT ?",
                (*parameters, limit),
            ).fetchall()[::-1]
        return [dict(zip(("id", "time", "level", "event", "subscription", "message", "round_id"), row)) for row in rows]
    finally:
        connection.close()


def clear_logs(subscription=None):
    if subscription is not None:
        subscription = str(subscription).strip()
        if not subscription or len(subscription) > 120:
            raise AppError("日志清理的女优名称无效。")
    connection = connect_log_database()
    try:
        with connection:
            if subscription is None:
                deleted = connection.execute("SELECT COUNT(*) FROM activity_logs").fetchone()[0]
                connection.execute("DELETE FROM activity_logs")
            else:
                cursor = connection.execute("DELETE FROM activity_logs WHERE subscription = ?", (subscription,))
                deleted = cursor.rowcount
        return {"deleted": deleted}
    finally:
        connection.close()


@contextmanager
def file_lock(lock_path=None):
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    with (lock_path or LOCK_FILE).open("a+b") as stream:
        if fcntl:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def fetch_github_release_version():
    failures = []
    for url, method in ((GITHUB_LATEST_RELEASE_URL, "HEAD"), (GITHUB_RELEASE_API_URL, "GET")):
        host = urllib.parse.urlsplit(url).hostname
        request = urllib.request.Request(
            f"{url}?check={time.time_ns()}", method=method,
            headers={"User-Agent": APP_NAME, "Cache-Control": "no-cache"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                if method == "HEAD":
                    final_url = urllib.parse.urlsplit(response.geturl())._replace(query="", fragment="").geturl()
                    tag = final_url.removeprefix(GITHUB_RELEASES_URL + "/tag/")
                else:
                    payload = json.loads(response.read(256 * 1024))
                    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
                        raise ValueError("Unexpected release response")
                    tag = str(payload.get("tag_name", ""))
            if match := GITHUB_RELEASE_TAG.fullmatch(tag):
                return match[1], ""
            failures.append(f"{host} 未返回正式版本")
        except urllib.error.HTTPError as error:
            failures.append(f"{host} HTTP {error.code}")
            error.close()
        except (OSError, ValueError, http.client.HTTPException) as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            if isinstance(reason, TimeoutError):
                failures.append(f"{host} 请求超时")
            elif isinstance(reason, socket.gaierror):
                failures.append(f"{host} DNS 解析失败")
            elif isinstance(reason, ssl.SSLError):
                failures.append(f"{host} TLS 连接失败")
            elif isinstance(reason, ValueError):
                failures.append(f"{host} 响应无法识别")
            else:
                failures.append(f"{host} 连接失败")
    return "", "；".join(failures)


def get_app_update(*, force=False):
    cache_file = DATA_ROOT / "app-update.json"
    with file_lock(DATA_ROOT / "app-update.lock"):
        try:
            cached = read_json(cache_file, {})
        except AppError:
            cached = {}
        version = cached.get("version", "")
        unavailable = cached.get("unavailable", False)
        detail = cached.get("detail", "")
        next_check = cached.get("next_check", 0)
        # Expire caches written with the former six-hour lifetime on upgrade.
        valid_cache = isinstance(next_check, (int, float)) and 0 < next_check - time.time() <= GITHUB_RELEASE_CACHE_SECONDS
        if force or not valid_cache:
            latest, detail = fetch_github_release_version()
            version = latest or version
            unavailable = not latest
            interval = GITHUB_RELEASE_RETRY_SECONDS if unavailable else GITHUB_RELEASE_CACHE_SECONDS
            write_json(cache_file, {"version": version, "unavailable": unavailable, "detail": detail,
                                    "next_check": time.time() + interval})
        result = {"version": version, "unavailable": unavailable}
        if unavailable and detail:
            result["detail"] = detail
        return result


def valid_scan_schedule(settings):
    mode, scan_time, weekday = (settings[key] for key in SCAN_SCHEDULE_DEFAULTS)
    return (mode in SCAN_SCHEDULES and isinstance(scan_time, str) and SCAN_TIME_RE.fullmatch(scan_time)
            and type(weekday) is int and 0 <= weekday <= 6)


def active_fixed_schedule(settings):
    mode = settings["scan_schedule"]
    if not settings["auto_scan"] or mode == "interval":
        return None
    return mode, settings["scan_time"], settings["scan_weekday"] if mode == "weekly" else None


def get_settings():
    settings = read_json(SETTINGS_FILE, {})
    downloader = {**DEFAULT_SETTINGS["downloader"], **settings.get("downloader", {})}
    # Older releases allowed Transmission; normalize persisted settings on upgrade.
    downloader["type"] = "qbittorrent"
    positions = {"top_left", "top_right", "bottom_left", "bottom_right"}
    legacy_position = settings.get("poster_watermark_position")
    if legacy_position not in positions:
        legacy_position = DEFAULT_SETTINGS["poster_watermark_position"]
    for key in ("poster_language_watermark_position", "poster_resolution_watermark_position",
                "poster_year_watermark_position"):
        if settings.get(key) not in positions:
            settings[key] = legacy_position
    settings.pop("cover_dir", None)
    if settings.get("startup_page") not in STARTUP_PAGES:
        settings["startup_page"] = DEFAULT_SETTINGS["startup_page"]
    result = {**DEFAULT_SETTINGS, **SCAN_SCHEDULE_DEFAULTS, "azure_key": "", "azure_region": "",
              **settings, "downloader": downloader}
    if not valid_scan_schedule(result):
        result.update(SCAN_SCHEDULE_DEFAULTS)
    return result


def normalize_path_mappings(value):
    if not isinstance(value, list) or len(value) > 50:
        raise AppError("路径映射必须是列表，最多可添加 50 条。")
    mappings = []
    local_paths = set()
    for index, mapping in enumerate(value, 1):
        if not isinstance(mapping, dict):
            raise AppError(f"第 {index} 条路径映射格式无效。")
        local = str(mapping.get("local", "")).strip()
        remote = str(mapping.get("remote", "")).strip()
        if not local and not remote:
            continue
        if not local.startswith("/") or not remote.startswith("/"):
            raise AppError(f"第 {index} 条路径映射必须填写以 / 开头的绝对路径。")
        if any(ord(char) < 32 or ord(char) == 127 for char in local + remote):
            raise AppError(f"第 {index} 条路径映射包含无效字符。")
        local = posixpath.normpath(local)
        remote = posixpath.normpath(remote)
        if local == "/" or remote == "/":
            raise AppError(f"第 {index} 条路径映射不能映射文件系统根目录。")
        if local in local_paths:
            raise AppError(f"本地路径重复：{local}")
        local_paths.add(local)
        mappings.append({"local": local, "remote": remote})
    return mappings


def map_path_prefix(path, mappings, source_key, target_key):
    if not isinstance(path, str) or not path.startswith("/"):
        return path
    normalized = posixpath.normpath(path)
    matches = [mapping for mapping in mappings if normalized == mapping[source_key] or normalized.startswith(mapping[source_key] + "/")]
    if not matches:
        return path
    selected = max(matches, key=lambda mapping: len(mapping[source_key]))
    suffix = normalized[len(selected[source_key]):].lstrip("/")
    return posixpath.join(selected[target_key], suffix) if suffix else selected[target_key]


def normalize_uncensored_keywords(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 30:
        raise AppError("无码破解识别关键字至少需要 1 条，最多可添加 30 条。")
    keywords = []
    for item in value:
        if not isinstance(item, str):
            raise AppError("无码破解识别关键字格式无效。")
        keyword = " ".join(item.split())
        if not keyword:
            continue
        if len(keyword) > 200:
            raise AppError("每条无码破解识别关键字不能超过 200 个字符。")
        if keyword.casefold() not in {saved.casefold() for saved in keywords}:
            keywords.append(keyword)
    if not keywords:
        raise AppError("无码破解识别关键字至少需要 1 条。")
    return keywords


def save_settings(payload):
    settings = get_settings()
    scan_schedule = {key: payload.get(key, settings[key]) for key in SCAN_SCHEDULE_DEFAULTS}
    if not valid_scan_schedule(scan_schedule):
        raise AppError("自动检查计划无效，请选择检查方式、24 小时时间和星期。")
    startup_page = payload.get("startup_page", settings["startup_page"])
    if startup_page not in STARTUP_PAGES:
        raise AppError("默认启动页无效。")
    token = payload.get("mteam_token", settings.get("mteam_token", ""))
    if payload.get("clear_mteam_token"):
        token = ""
    elif not token:
        token = settings.get("mteam_token", "")
    if not isinstance(token, str) or len(token.strip()) > 4096 or any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise AppError("M-Team 令牌格式无效。")
    azure_key = payload.get("azure_key", "")
    if not isinstance(azure_key, str) or (azure_key.strip() and not re.fullmatch(r"[!-~]{1,512}", azure_key.strip())):
        raise AppError("Azure 密钥格式无效。")
    azure_key = "" if payload.get("clear_azure_key") else (azure_key.strip() or settings["azure_key"])
    azure_region = payload.get("azure_region", settings["azure_region"])
    if not isinstance(azure_region, str) or (azure_region.strip() and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", azure_region.strip())):
        raise AppError("Azure 区域格式无效。")
    downloader = payload.get("downloader", settings["downloader"])
    if not isinstance(downloader, dict):
        raise AppError("下载器设置无效。")
    kind = downloader.get("type", "qbittorrent")
    if kind != "qbittorrent":
        raise AppError("下载器类型仅支持 qBittorrent。")
    url = str(downloader.get("url", "")).strip().rstrip("/")
    if url:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise AppError("下载器地址必须是有效的 HTTP 或 HTTPS 地址。")
    path_mappings = normalize_path_mappings(downloader.get("path_mappings", settings["downloader"].get("path_mappings", [])))
    interval = payload.get("poll_interval_minutes", settings["poll_interval_minutes"])
    if isinstance(interval, bool) or not isinstance(interval, int) or not 5 <= interval <= 1440:
        raise AppError("轮询间隔须为 5 到 1440 分钟。")
    request_interval = payload.get("mteam_request_interval_seconds", settings.get("mteam_request_interval_seconds", MTEAM_MIN_REQUEST_INTERVAL))
    if isinstance(request_interval, bool) or not isinstance(request_interval, int) or not 1 <= request_interval <= 60:
        raise AppError("M-Team 请求间隔须为 1 到 60 秒。")
    uncensored_keywords = normalize_uncensored_keywords(
        payload.get("uncensored_keywords", settings.get("uncensored_keywords", ["LTX"])),
    )
    log_retention_days = payload.get("log_retention_days", settings.get("log_retention_days", 15))
    if isinstance(log_retention_days, bool) or not isinstance(log_retention_days, int) or not 1 <= log_retention_days <= 365:
        raise AppError("日志保存时间须为 1 到 365 天。")
    result = {
        "mteam_token": token.strip(),
        "azure_key": azure_key,
        "azure_region": azure_region.strip().lower(),
        "downloader": {
            "type": kind,
            "url": url,
            "username": str(downloader.get("username", "")).strip(),
            "password": str(downloader.get("password", "")) or settings["downloader"].get("password", ""),
            "path_mappings": path_mappings,
        },
        "poll_interval_minutes": interval,
        "mteam_request_interval_seconds": request_interval,
        "auto_scan": bool(payload.get("auto_scan", settings["auto_scan"])),
        **scan_schedule,
        "freeleech_only": bool(payload.get("freeleech_only", settings.get("freeleech_only", False))),
        "block_vr_videos": bool(payload.get("block_vr_videos", settings["block_vr_videos"])),
        "repair_use_api_cache": bool(payload.get("repair_use_api_cache", settings["repair_use_api_cache"])),
        "uncensored_keywords": uncensored_keywords,
        "local_multi_disk_wash": bool(payload.get("local_multi_disk_wash", settings.get("local_multi_disk_wash", False))),
        "cleanup_orphan_sidecars": bool(payload.get("cleanup_orphan_sidecars", settings.get("cleanup_orphan_sidecars", False))),
        "poster_language_watermark": bool(payload.get("poster_language_watermark", settings.get("poster_language_watermark", True))),
        "poster_resolution_watermark": bool(payload.get("poster_resolution_watermark", settings.get("poster_resolution_watermark", True))),
        "poster_year_watermark": bool(payload.get("poster_year_watermark", settings.get("poster_year_watermark", True))),
        "poster_language_watermark_position": str(payload.get(
            "poster_language_watermark_position",
            payload.get("poster_watermark_position", settings.get("poster_language_watermark_position", "top_left")),
        )),
        "poster_resolution_watermark_position": str(payload.get(
            "poster_resolution_watermark_position",
            payload.get("poster_watermark_position", settings.get("poster_resolution_watermark_position", "top_left")),
        )),
        "poster_year_watermark_position": str(payload.get(
            "poster_year_watermark_position",
            payload.get("poster_watermark_position", settings.get("poster_year_watermark_position", "top_left")),
        )),
        "poster_watermark_position": str(payload.get(
            "poster_watermark_position", settings.get("poster_watermark_position", "top_left"),
        )),
        "log_retention_days": log_retention_days,
        "startup_page": startup_page,
        "debug_mode": bool(payload.get("debug_mode", settings.get("debug_mode", False))),
    }
    if any(result[key] not in {"top_left", "top_right", "bottom_left", "bottom_right"} for key in (
        "poster_language_watermark_position", "poster_resolution_watermark_position",
        "poster_year_watermark_position",
    )):
        raise AppError("海报水印位置无效。")
    poster_setting_keys = (
        "poster_language_watermark", "poster_resolution_watermark", "poster_year_watermark",
        "poster_language_watermark_position", "poster_resolution_watermark_position",
        "poster_year_watermark_position",
    )
    if any(settings.get(key, DEFAULT_SETTINGS[key]) != result[key] for key in poster_setting_keys):
        with closing(connect_video_database()) as connection:
            with connection:
                connection.execute("UPDATE local_video_covers SET poster_crop_version=0")
    # Preserve the former export directory so orphan cleanup leaves existing copies alone.
    if settings.get("subtitle_collection_dir"):
        result["subtitle_collection_dir"] = settings["subtitle_collection_dir"]
    with file_lock():
        current = get_settings()
        result["fixed_schedule_since"] = (
            time.time() if active_fixed_schedule(current) != active_fixed_schedule(result)
            else current.get("fixed_schedule_since", 0)
        )
        write_json(SETTINGS_FILE, result)
    prune_activity_logs(force=True)
    return public_settings(result)


def public_settings(settings=None):
    settings = settings or get_settings()
    client = settings["downloader"]
    return {
        "mteam_token_configured": bool(settings.get("mteam_token")),
        "azure_key_configured": bool(settings.get("azure_key")),
        "azure_region": settings.get("azure_region", ""),
        "startup_page": settings.get("startup_page", DEFAULT_SETTINGS["startup_page"]),
        "downloader": {"type": client.get("type", "qbittorrent"), "url": client.get("url", ""), "username": client.get("username", ""), "password_configured": bool(client.get("password")), "path_mappings": client.get("path_mappings", [])},
        "poll_interval_minutes": settings.get("poll_interval_minutes", 60),
        "mteam_request_interval_seconds": settings.get("mteam_request_interval_seconds", MTEAM_MIN_REQUEST_INTERVAL),
        "auto_scan": settings.get("auto_scan", True),
        **{key: settings.get(key, default) for key, default in SCAN_SCHEDULE_DEFAULTS.items()},
        "freeleech_only": settings.get("freeleech_only", False),
        "block_vr_videos": settings.get("block_vr_videos", DEFAULT_SETTINGS["block_vr_videos"]),
        "repair_use_api_cache": settings.get("repair_use_api_cache", DEFAULT_SETTINGS["repair_use_api_cache"]),
        "uncensored_keywords": settings.get("uncensored_keywords", ["LTX"]),
        "local_multi_disk_wash": settings.get("local_multi_disk_wash", False),
        "cleanup_orphan_sidecars": settings.get("cleanup_orphan_sidecars", False),
        "poster_language_watermark": settings.get("poster_language_watermark", True),
        "poster_resolution_watermark": settings.get("poster_resolution_watermark", True),
        "poster_year_watermark": settings.get("poster_year_watermark", True),
        "poster_watermark_position": settings.get("poster_watermark_position", "top_left"),
        "poster_language_watermark_position": settings.get("poster_language_watermark_position", "top_left"),
        "poster_resolution_watermark_position": settings.get("poster_resolution_watermark_position", "top_left"),
        "poster_year_watermark_position": settings.get("poster_year_watermark_position", "top_left"),
        "log_retention_days": settings.get("log_retention_days", 15),
        "debug_mode": settings.get("debug_mode", False),
    }


def normalize_code(value):
    text = str(value or "")
    if re.search(r"(?<![A-Za-z0-9])S\d{1,2}E\d{1,3}(?![A-Za-z0-9])", text, re.IGNORECASE):
        return ""
    special = FC2_CODE_RE.search(text)
    if special:
        return f"{special.group(1).upper()}-{special.group(2).upper()}-{special.group(3)}"
    for match in CODE_RE.finditer(text):
        prefix, number = match.groups()
        if not any(char.isalpha() for char in prefix) or re.fullmatch(r"S\d{1,2}", prefix, re.IGNORECASE):
            continue
        if number in {"480", "576", "720", "1080", "1440", "2160", "4320"} and re.match(r"[pi](?![A-Za-z])", text[match.end():], re.IGNORECASE):
            continue
        return f"{prefix.upper()}-{number}"
    return ""


def release_download_directory(download_dir, code):
    if not download_dir or not code or normalize_code(code) != code:
        return download_dir
    root = Path(download_dir)
    directory = root / code
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise AppError(f"番号目录不可用：{directory}。")
    return posixpath.join(download_dir, code) if download_dir.startswith("/") else str(directory)


def read_video_metadata(video_path, nfo_directory_cache=None, nfo_metadata_cache=None):
    video_path = Path(video_path)
    nfo_directory_cache = nfo_directory_cache if nfo_directory_cache is not None else {}
    nfo_metadata_cache = nfo_metadata_cache if nfo_metadata_cache is not None else {}
    candidates = [video_path.with_suffix(".nfo"), video_path.parent / f"{video_path.parent.name}.nfo"]
    directory_key = str(video_path.parent)
    if directory_key not in nfo_directory_cache:
        try:
            nfo_directory_cache[directory_key] = sorted(video_path.parent.glob("*.nfo"))
        except OSError:
            nfo_directory_cache[directory_key] = []
    siblings = nfo_directory_cache[directory_key]
    if len(siblings) == 1:
        candidates.append(siblings[0])
    nfo = next((candidate for candidate in candidates if candidate.is_file()), None)
    if nfo is None:
        return {}
    try:
        stat = nfo.stat()
        if stat.st_size > MAX_NFO_BYTES:
            return {}
        cache_key = str(nfo)
        signature = (stat.st_mtime_ns, stat.st_size)
        cached = nfo_metadata_cache.get(cache_key)
        if cached and cached[0] == signature:
            return dict(cached[1])
        raw = nfo.read_text(encoding="utf-8", errors="replace")
        root = ET.fromstring(raw)
    except OSError:
        return {}
    except ET.ParseError:
        def match(pattern):
            found = re.search(pattern, raw, re.IGNORECASE | re.MULTILINE)
            return found.group(1).strip() if found else ""
        metadata = {
            "width": count_value(match(r"^\s*width\s*[:=]\s*(\d+)")),
            "height": count_value(match(r"^\s*height\s*[:=]\s*(\d+)")),
            "resolution": match(r"^\s*resolution\s*[:=]\s*([^\r\n]+)"),
            "codec": match(r"^\s*(?:video\s+)?codec\s*[:=]\s*([^\r\n]+)"),
            "language": match(r"^\s*(?:audio\s+|subtitle\s+)?language\s*[:=]\s*([^\r\n]+)"),
            "title": match(r"^\s*title\s*[:=]\s*([^\r\n]+)"),
            "original_title": match(r"^\s*originaltitle\s*[:=]\s*([^\r\n]+)"),
            "release_date": video_library.release_date(
                match(r"^\s*(?:premiered|releasedate)\s*[:=]\s*([^\r\n]+)"),
                match(r"^\s*year\s*[:=]\s*([^\r\n]+)"),
            ),
            "identifier_text": " ".join(filter(None, (
                match(r"^\s*title\s*[:=]\s*([^\r\n]+)"),
                match(r"^\s*originaltitle\s*[:=]\s*([^\r\n]+)"),
                match(r"^\s*id\s*[:=]\s*([^\r\n]+)"),
            ))),
        }
        nfo_metadata_cache[cache_key] = (signature, metadata)
        return dict(metadata)
    values = {}
    for element in root.iter():
        tag = str(element.tag).rsplit("}", 1)[-1].casefold()
        value = " ".join((element.text or "").split())
        if tag and value:
            values.setdefault(tag, []).append(value)
    def first(*keys):
        return next((value for key in keys for value in values.get(key, []) if value), "")
    metadata = {
        "width": count_value(first("width")),
        "height": count_value(first("height")),
        "resolution": first("resolution", "videoresolution"),
        "codec": " ".join(values.get("codec", []) + values.get("videocodec", [])),
        "language": " ".join(values.get("language", []) + values.get("audiolanguage", []) + values.get("subtitlelanguage", [])),
        "title": first("title"),
        "original_title": first("originaltitle"),
        "release_date": video_library.release_date(first("premiered"), first("releasedate"), first("year")),
        "identifier_text": " ".join(values.get("title", []) + values.get("originaltitle", []) + values.get("id", []) + values.get("uniqueid", [])),
    }
    nfo_metadata_cache[cache_key] = (signature, metadata)
    return dict(metadata)


def mediainfo_video_stream(value):
    metadata = {"width": 0, "height": 0, "codec": ""}
    in_video = False
    codec_values = []
    for raw_line in str(value or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        section = line.rstrip(":").casefold()
        if re.match(r"^(?:video(?:\s+#?\d+)?|视频(?:\s*#?\d+)?)$", section):
            in_video = True
            continue
        if re.match(r"^(?:general|audio(?:\s+#?\d+)?|text(?:\s+#?\d+)?|menu|常规|音频|字幕|文本|菜单)(?:\s*#?\d+)?$", section):
            in_video = False
            continue
        if not in_video or ":" not in line:
            continue
        key, item = (part.strip() for part in line.split(":", 1))
        normalized_key = re.sub(r"[^a-z]", "", key.casefold())
        if key in ("宽度", "Width") or normalized_key in {"width", "widthpixels"}:
            metadata["width"] = count_value(item)
        elif key in ("高度", "Height") or normalized_key in {"height", "heightpixels"}:
            metadata["height"] = count_value(item)
        elif normalized_key in {"format", "formatinfo", "formatprofile", "codecid", "codec"} or key in ("格式", "格式信息", "编码 ID"):
            codec_values.append(item)
    metadata["codec"] = " ".join(codec_values)
    return metadata


def apply_mediainfo_rank(rank, mediainfo):
    adjusted = list(rank or (0, 0, 0))
    if len(adjusted) < 3:
        adjusted.extend([0] * (3 - len(adjusted)))
    stream = mediainfo_video_stream(mediainfo)
    if stream["height"]:
        adjusted[0] = 2 if stream["height"] >= 2160 else 1 if stream["height"] >= 1080 else 0
    if stream["codec"]:
        adjusted[2] = release_rank("", {"codec": stream["codec"]})[2]
    return adjusted


def release_rank(title, metadata=None, *, require_chinese_evidence=False):
    metadata = metadata or {}
    label_sources = [metadata.get(key) for key in ("labelsNew", "labels", "labelList", "label_list", "tags") if metadata.get(key)]
    def metadata_text(value):
        if isinstance(value, dict):
            return " ".join(metadata_text(item) for key, item in value.items() if str(key).casefold() in {
                "name", "label", "labelname", "label_name", "tag", "value", "text", "title", "code",
                "description", "desc", "tooltip", "tip", "titletext", "title_text", "hovertext", "hover_text",
                "data", "items", "labels", "list", "tags",
            })
        if isinstance(value, (list, tuple, set)):
            return " ".join(metadata_text(item) for item in value)
        return str(value or "")
    def label_name(value):
        if not isinstance(value, dict):
            return str(value or "").strip()
        return " ".join(str(value.get(key, "")).strip() for key in ("name", "label", "labelName", "label_name", "tag", "text", "value") if value.get(key) not in (None, ""))
    labels_new_items = []
    def collect_labels(value, target):
        if isinstance(value, dict):
            if any(key in value for key in ("name", "label", "labelName", "label_name", "tag", "text", "title")):
                target.append(value)
            for key in ("data", "items", "labels", "list", "tags"):
                if key in value:
                    collect_labels(value[key], target)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect_labels(item, target)
        elif value not in (None, ""):
            target.append(value)
    collect_labels(metadata.get("labelsNew", []), labels_new_items)
    embedded_label = any("中字" in label_name(item) for item in labels_new_items)
    labels = " ".join(metadata_text(value) for value in label_sources)
    tooltip_text = " ".join(metadata_text(value) for key, value in metadata.items() if str(key).casefold() in {
        "tooltip", "tip", "titletext", "title_text", "hovertext", "hover_text", "labeltooltip", "label_tooltip",
    })
    resolution_keys = ("resolution", "videoResolution", "video_resolution", "definition", "quality", "standard", "standardName", "standard_name", "standardTag", "standard_tag")
    codec_keys = ("codec", "videoCodec", "video_codec", "videoCodecName", "video_codec_name", "videoEncoding", "video_encoding", "encoding")
    resolution_tags = " ".join(metadata_text(metadata.get(key)) for key in resolution_keys)
    codec_tags = " ".join(metadata_text(metadata.get(key)) for key in codec_keys)
    subtitle_tags = " ".join(metadata_text(metadata.get(key)) for key in (
        "smallDescr", "subtitle", "subtitleType", "subtitle_type", "subtitleLanguage",
        "subtitle_language", "language", "description", "descr", "audioInfo", "audio_info",
        "processing", "processingType", "processing_type", "processingName",
        "processing_name", "mediaInfo", "media_info",
    ))
    has_resolution_metadata = bool(count_value(metadata.get("height", 0)) or any(metadata.get(key) not in (None, "", 0, [], {}) for key in resolution_keys))
    has_codec_metadata = any(metadata.get(key) not in (None, "", 0, [], {}) for key in codec_keys)
    text = " ".join((
        "" if has_resolution_metadata else str(title or ""),
        resolution_tags, codec_tags,
        str(metadata.get("resolution", "")), str(metadata.get("codec", "")),
        str(metadata.get("language", "")), str(metadata.get("audio_language", "")),
        str(metadata.get("subtitle_language", "")), subtitle_tags,
        str(labels), tooltip_text,
    )).casefold()
    height = count_value(metadata.get("height", 0))
    if height:
        resolution = 2 if height >= 2160 else 1 if height >= 1080 else 0
    elif has_resolution_metadata:
        resolution = 2 if re.search(r"(?:2160\s*p?|4\s*k|uhd|3840\s*[x×]\s*2160)", resolution_tags, re.IGNORECASE) else 1 if re.search(r"1080\s*p?|fhd|1920\s*[x×]\s*1080", resolution_tags, re.IGNORECASE) else 0
    else:
        resolution = 2 if re.search(r"(?:2160\s*p?|4\s*k|uhd|3840\s*[x×]\s*2160)", text) else 1 if re.search(r"1080\s*p?|fhd|1920\s*[x×]\s*1080", text) else 0
    has_chinese_subtitle = metadata.get("hasChineseSubtitle") is True or str(metadata.get("hasChineseSubtitle", "")).casefold() in {"1", "true", "yes"}
    if "labelsNew" in metadata or "hasChineseSubtitle" in metadata:
        chinese = 2 if embedded_label else 1 if has_chinese_subtitle else 0
    else:
        language_text = text
        if require_chinese_evidence:
            language_text = re.sub(r"(?:非|无|無)\s*(?:中文字幕|中文|中字)|(?:no|non)[\s-]+chinese", "", language_text)
        subtitle_marker = "(?:中文|中字)" if require_chinese_evidence else "(?:中文|中字|字幕)"
        embedded_chinese = bool(re.search(rf"[内內](?:嵌|封)\s*{subtitle_marker}|{subtitle_marker}\s*[内內]嵌|(?:国语|國語|普通话|普通話)\s*(?:配音|音轨|音軌)|中配|国配|國配|mandarin\s+(?:audio|dub)|chinese\s+(?:audio|dub)", language_text))
        subtitles_pattern = r"中文|中字|简中|繁中|chinese|\b(?:chs|cht|chi|zho|zh)\b"
        subtitle_chinese = bool(re.search(subtitles_pattern if require_chinese_evidence else subtitles_pattern + "|字幕", language_text))
        chinese = 2 if embedded_chinese else 1 if subtitle_chinese or metadata.get("subtitle_available") else 0
    codec_text = codec_tags.casefold() if has_codec_metadata else text
    codec = 2 if re.search(r"x\.?265|h\.?265|hevc", codec_text) else 1 if re.search(r"x\.?264|h\.?264|avc", codec_text) else 0
    return resolution, chinese, codec


def explicit_resolution_rank(resolution, height=0):
    height = count_value(height)
    if height:
        return 2 if height >= 2160 else 1 if height >= 1080 else 0
    text = str(resolution or "").casefold().replace(" ", "")
    if not text:
        return None
    if re.search(r"4k|2160|uhd|3840[x×]2160", text):
        return 2
    if re.search(r"1080|fhd|1920[x×]1080", text):
        return 1
    if re.search(r"(?:720|576|480)p?|hd|sd", text):
        return 0
    return None


def local_directory_inventory(download_dir):
    root = Path(download_dir)
    if not root.is_dir():
        raise AppError(f"订阅目录不存在或应用用户无法访问：{root}")
    context = check_context()
    key = os.path.realpath(root)
    if context is not None and key in context.directory_inventories:
        return context.directory_inventories[key]
    inventory = []
    walk_errors = []
    performance_count("directory_walks")
    for current, directories, filenames in os.walk(root, onerror=walk_errors.append, followlinks=False):
        check_requested_stop()
        directory = Path(current)
        linked = {name for name in directories if (directory / name).is_symlink()}
        directories[:] = [name for name in directories if name not in linked]
        inventory.append((directory, filenames, bool(linked)))
    if walk_errors:
        error = walk_errors[0]
        raise AppError(f"应用用户无权完整读取订阅目录 {root}：{error}")
    if context is not None:
        context.directory_inventories[key] = inventory
    return inventory


def list_local_video_files(download_dir):
    return [directory / name for directory, names, _linked in local_directory_inventory(download_dir)
            for name in names if Path(name).suffix.casefold() in VIDEO_EXTENSIONS]


def cleanup_orphan_sidecars(download_dir, excluded_dirs=()):
    root = Path(download_dir)
    if not root.is_dir():
        raise AppError(f"订阅目录不存在或应用用户无法访问：{root}")
    videos_by_directory = {}
    sidecars_by_directory = {}
    artwork_by_directory = {}
    protected_artwork = set()
    empty_candidates = set()
    excluded = {Path(value).resolve() for value in excluded_dirs if value}

    def video_path(path):
        # qBittorrent can append .!qB while a video is being downloaded.
        media_path = path.with_suffix("") if path.suffix.casefold() == ".!qb" else path
        return media_path if media_path.suffix.casefold() in VIDEO_EXTENSIONS else None

    for directory, filenames, linked_directories in local_directory_inventory(download_dir):
        if excluded and any(directory.resolve().is_relative_to(value) for value in excluded):
            protected_artwork.add(directory)
            continue
        if linked_directories:
            protected_artwork.add(directory)
        elif directory != root and not filenames:
            empty_candidates.add(directory)
        for filename in filenames:
            path = directory / filename
            media_path = video_path(path)
            if media_path is not None:
                videos_by_directory.setdefault(directory, []).append(media_path)
                protected_artwork.add(directory)
                continue
            if path.is_symlink():
                protected_artwork.add(directory)
                continue
            suffix = path.suffix.casefold()
            if suffix == ".nfo" or suffix in SUBTITLE_EXTENSIONS:
                sidecars_by_directory.setdefault(directory, []).append(path)
            elif suffix == ".jpeg" or suffix in cover_images.IMAGE_TYPES:
                artwork_by_directory.setdefault(directory, []).append(path)
            else:
                protected_artwork.add(directory)
    video_ancestors = {parent for directory in videos_by_directory for parent in directory.parents}
    protected_artwork.update(parent for directory in tuple(protected_artwork) for parent in directory.parents)
    for directory, paths in artwork_by_directory.items():
        if any(parent != root and parent in videos_by_directory for parent in directory.parents):
            continue
        if directory != root and directory not in protected_artwork:
            sidecars_by_directory.setdefault(directory, []).extend(paths)

    resolved_root = root.resolve()
    removed = []
    for directory, sidecars in sidecars_by_directory.items():
        check_requested_stop()
        # A parent folder can contain the NFO or artwork for a nested release.
        if directory in video_ancestors:
            continue
        try:
            if directory.resolve() != resolved_root / directory.relative_to(root):
                continue
            current_videos = [video_path(entry) for entry in directory.iterdir()]
            current_videos = [path for path in current_videos if path is not None]
            if directory not in videos_by_directory and current_videos:
                continue
        except FileNotFoundError:
            continue
        except OSError as error:
            raise AppError(f"无法核对配套文件目录 {directory}：{error}") from error
        videos = current_videos
        video_stems = {video.stem.casefold() for video in videos}
        video_codes = {normalize_code(video.stem) for video in videos} - {""}
        for sidecar in sidecars:
            stem = sidecar.stem.casefold()
            code = normalize_code(sidecar.stem)
            paired = stem in video_stems or (code and code in video_codes)
            if not paired:
                paired = any(
                    stem.startswith(tuple(video_stem + separator for separator in (".", "_", "-", " ", "[")))
                    for video_stem in video_stems
                )
            if paired:
                continue
            try:
                if not stat.S_ISREG(sidecar.lstat().st_mode):
                    continue
                sidecar.unlink()
                removed.append(str(sidecar))
                if directory != root:
                    empty_candidates.add(directory)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise AppError(f"清理孤立配套文件失败：{sidecar}：{error}") from error

    removed_directories = []
    for directory in sorted(empty_candidates, key=lambda path: (-len(path.parts), path)):
        check_requested_stop()
        try:
            if not directory.is_relative_to(root) or directory.resolve(strict=True) != resolved_root / directory.relative_to(root):
                continue
            # rmdir also checks emptiness if something was added after the scan.
            directory.rmdir()
        except OSError:
            continue
        removed_directories.append(str(directory))
    return removed, removed_directories


@measure_stage("scan")
def scan_local_releases(download_dir, *, sidecar_entries=None):
    context = check_context()
    key = os.path.realpath(download_dir)
    if sidecar_entries is None and context is not None and key in context.scans:
        context.count("scan_hits")
        return copy.deepcopy(context.scans[key])
    performance_count("scan_count")
    matches = _scan_local_releases_uncached(download_dir, sidecar_entries=sidecar_entries)
    if context is not None:
        context.scans[key] = copy.deepcopy(matches)
    return matches


def _scan_local_releases_uncached(download_dir, *, sidecar_entries=None):
    root = Path(download_dir)
    matches = {}
    nfo_directory_cache = {}
    nfo_metadata_cache = {}
    subtitle_directory_cache = {}
    if sidecar_entries is None:
        files = list_local_video_files(download_dir)
    else:
        files = []
        for directory, names, _linked in local_directory_inventory(download_dir):
            paths = [directory / name for name in names]
            video_paths = [path for path in paths if path.suffix.casefold() in VIDEO_EXTENSIONS]
            if not video_paths:
                continue
            files.extend(video_paths)
            nfo_directory_cache[str(directory)] = sorted(path for path in paths if path.match("*.nfo"))
            entries = []
            for path in paths:
                suffix = path.suffix.casefold()
                if suffix != ".nfo" and suffix not in SUBTITLE_EXTENSIONS:
                    continue
                try:
                    if stat.S_ISREG(path.lstat().st_mode):
                        entries.append(path)
                except OSError:
                    continue
            sidecar_entries[directory] = entries
            subtitle_directory_cache[directory] = [path for path in entries if path.suffix.casefold() in SUBTITLE_EXTENSIONS]
    for path in files:
        check_requested_stop()
        code = normalize_code(path.stem)
        metadata = read_video_metadata(path, nfo_directory_cache, nfo_metadata_cache)
        if not code:
            code = normalize_code(metadata.get("identifier_text", ""))
        if not code:
            for parent in path.parents:
                if parent == root.parent:
                    break
                code = normalize_code(parent.name)
                if code:
                    break
        if code:
            title = " ".join((path.parent.name, path.name))
            try:
                video_stem = path.stem.casefold()
                if path.parent not in subtitle_directory_cache:
                    subtitle_directory_cache[path.parent] = [
                        item for item in path.parent.iterdir()
                        if item.is_file() and not item.is_symlink() and item.suffix.casefold() in SUBTITLE_EXTENSIONS
                    ]
                subtitle_files = subtitle_directory_cache[path.parent]
                metadata["subtitle_available"] = any(
                    item.stem.casefold() == video_stem
                    or normalize_code(item.stem) == code
                    or item.stem.casefold().startswith(tuple(video_stem + separator for separator in (".", "_", "-", " ", "[")))
                    for item in subtitle_files
                )
            except OSError:
                metadata["subtitle_available"] = False
            matches.setdefault(code, []).append({"path": str(path), "title": title, "metadata": metadata, "rank": list(release_rank("", metadata))})
    return matches


def find_local_releases(download_dir, code):
    context = check_context()
    if context is not None:
        cached = context.scans.get(os.path.realpath(download_dir))
        if cached is not None:
            context.count("scan_hits")
            return copy.deepcopy(cached.get(code, []))
    return scan_local_releases(download_dir).get(code, [])


def local_video_sidecars(video_path):
    video_path = Path(video_path)
    video_stem = video_path.stem.casefold()
    sidecars = []
    try:
        for item in video_path.parent.iterdir():
            if not item.is_file() or item.is_symlink():
                continue
            suffix = item.suffix.casefold()
            if suffix == ".nfo" and item.stem.casefold() == video_stem:
                sidecars.append(item)
            elif suffix in SUBTITLE_EXTENSIONS:
                stem = item.stem.casefold()
                if stem == video_stem or stem.startswith(tuple(video_stem + separator for separator in (".", "_", "-", " ", "["))):
                    sidecars.append(item)
    except OSError:
        return []
    return sidecars


def matching_video_sidecars(video_path, directory_entries):
    video_path = Path(video_path)
    video_stem = video_path.stem.casefold()
    sidecars = []
    for item in directory_entries:
        suffix = item.suffix.casefold()
        if suffix == ".nfo" and item.stem.casefold() == video_stem:
            sidecars.append(item)
        elif suffix in SUBTITLE_EXTENSIONS:
            stem = item.stem.casefold()
            if stem == video_stem or stem.startswith(tuple(video_stem + separator for separator in (".", "_", "-", " ", "["))):
                sidecars.append(item)
    return sidecars


def remove_local_releases(paths, download_dir, code, allowed_dirs=None):
    invalidate_local_scans(*(allowed_dirs or [download_dir]))
    roots = [Path(value).resolve() for value in (allowed_dirs or [download_dir])]
    videos = []
    for value in paths:
        path = Path(value)
        try:
            resolved = path.resolve()
            inside_roots = False
            for root in roots:
                try:
                    resolved.relative_to(root)
                    inside_roots = True
                    break
                except ValueError:
                    pass
            if not inside_roots:
                raise ValueError("outside configured directories")
        except (OSError, ValueError) as error:
            raise AppError("旧版文件路径不在订阅目录中，已拒绝删除。") from error
        if path.is_symlink() or path.suffix.casefold() not in VIDEO_EXTENSIONS:
            raise AppError("旧版路径不是受支持的视频文件，已拒绝删除。")
        if path.exists() and normalize_code(path.stem) != code and not any(normalize_code(parent.name) == code for parent in path.parents):
            raise AppError("旧版文件番号不匹配，已拒绝删除。")
        videos.append(path)
    files_to_remove = list(dict.fromkeys([*videos, *(sidecar for path in videos for sidecar in local_video_sidecars(path))]))
    for path in files_to_remove:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            raise AppError(f"删除旧版视频或其字幕/NFO失败：{error}") from error


def count_value(value):
    match = re.search(r"\d[\d,]*", str(value or "").replace(" ", ""))
    return int(match.group().replace(",", "")) if match else 0


def _mteam_request_once(path, token, payload=None, method=None, limit=MAX_RESPONSE_BYTES, form=False, multipart=False):
    if not path.startswith("/") or ".." in Path(path).parts:
        raise AppError("M-Team API 路径无效。")
    url = f"{MTEAM_API_BASE}{path}"
    if urllib.parse.urlparse(url).hostname != MTEAM_API_HOST:
        raise AppError("M-Team API 地址无效。")
    headers = {"Accept": "application/json, application/octet-stream, */*", "User-Agent": "AVSubscribe/1.0", "x-api-key": token}
    data = None
    if payload is not None:
        if multipart:
            boundary = "----AVSubscribe" + uuid.uuid4().hex
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            body = bytearray()
            for name, value in payload.items():
                body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode("ascii"))
                body.extend(str(value).encode("utf-8") + b"\r\n")
            body.extend(f"--{boundary}--\r\n".encode("ascii"))
            data = bytes(body)
        elif form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urllib.parse.urlencode(payload).encode("ascii")
        else:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method or ("POST" if data else "GET"))
    wait_for_mteam_request()
    performance_count("mteam_requests")
    started = time.perf_counter()
    try:
        with MTEAM_OPENER.open(request, timeout=30) as response:
            body = response.read(limit + 1)
            elapsed = time.perf_counter() - started
            metadata = {"status": response.status, "content_type": response.headers.get_content_type(), "content_disposition": response.headers.get("Content-Disposition", ""), "url": response.geturl()}
    except urllib.error.HTTPError as error:
        log_http_error_json("M-Team", path, error, started, secrets=(token,), request_payload=payload)
        if error.code in (401, 403):
            raise AppError("M-Team 令牌无效或无权访问影片区。") from error
        if error.code == 429:
            retry_after = error.headers.get("Retry-After", "") if error.headers else ""
            try:
                retry_after = int(retry_after)
            except (TypeError, ValueError):
                retry_after = MTEAM_DEFAULT_COOLDOWN
            raise MTeamRateLimitError("M-Team 请求过于频繁，已暂停本轮请求。", retry_after, retry_after_provided=True) from error
        raise AppError(f"M-Team API 请求失败 (HTTP {error.code})。") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise AppError("连接 M-Team API 失败，请检查 NAS 网络。") from error
    if len(body) > limit:
        raise AppError("M-Team 返回内容超过允许大小。")
    log_http_json("M-Team", path, metadata["status"], body, elapsed=elapsed, secrets=(token,), request_payload=payload)
    return body, metadata


def wait_for_mteam_retry(error, request_label, attempt):
    consecutive, retry_after = rate_limit_retry_delay(error, {"consecutive_rate_limits": attempt - 1})
    retry_at = time.time() + retry_after
    performer = getattr(MTEAM_POLL_CACHE, "performer", "")
    try:
        status = read_json(STATUS_FILE, {})
    except AppError:
        status = {}
    state = {
        "retry_at": retry_at,
        "resume": True,
        "run_id": getattr(MTEAM_POLL_CACHE, "run_id", ""),
        "retry_after": retry_after,
        "consecutive_rate_limits": consecutive,
        "message": str(error),
        "request": request_label,
        "round_id": getattr(MTEAM_POLL_CACHE, "round_id", ""),
        "trigger": status.get("trigger", "scheduled"),
        "subscription_id": status.get("subscription_id", ""),
        "refresh_existing_info": bool(status.get("refresh_existing_info", False)),
        "completed_subscription_ids": sorted(getattr(MTEAM_POLL_CACHE, "completed_subscription_ids", set())),
        "limited_performer": performer,
    }
    repair_job_id = getattr(MTEAM_POLL_CACHE, "repair_job_id", None)
    if repair_job_id:
        state["repair_job_id"] = repair_job_id
    write_json(MTEAM_LIMIT_FILE, state)
    if not repair_job_id and status.get("state") in ("running", "waiting_retry"):
        status.update({"state": "waiting_retry", "retry_at": retry_at, "retry_in": retry_after, "completed_at": "", "message": f"M-Team 请求被限流，等待 {retry_after} 秒后继续重试当前请求。"})
        write_json(STATUS_FILE, status)
    log_event(f"M-Team 限流，第 {consecutive} 次；等待 {retry_after} 秒后继续重试当前请求：{request_label}。", event="retry_waiting", subscription=performer)
    wait_started = time.perf_counter()
    try:
        wait_for_check_deadline(retry_at)
    finally:
        context = check_context()
        if context is not None:
            context.wait_seconds += time.perf_counter() - wait_started
    context = check_context()
    if context is not None:
        context.resume_after_wait()
        downloader = getattr(MTEAM_POLL_CACHE, "downloader", None)
        if isinstance(downloader, CheckDownloader):
            downloader.invalidate()
    try:
        status = read_json(STATUS_FILE, {})
    except AppError:
        status = {}
    if not repair_job_id and status.get("state") == "waiting_retry":
        status.update({"state": "running", "retry_at": 0, "retry_in": 0, "message": "限流冷却结束，正在继续重试当前请求。"})
        write_json(STATUS_FILE, status)
    log_event(f"限流冷却结束，继续重试当前请求：{request_label}。", event="retry_resuming", subscription=performer)


def mteam_request(path, token, payload=None, method=None, limit=MAX_RESPONSE_BYTES, form=False, multipart=False):
    attempt = 0
    while True:
        try:
            result = _mteam_request_once(path, token, payload, method, limit, form, multipart)
            if attempt and getattr(MTEAM_POLL_CACHE, "active", None) is not None:
                MTEAM_LIMIT_FILE.unlink(missing_ok=True)
            return result
        except MTeamRateLimitError as error:
            if getattr(MTEAM_POLL_CACHE, "active", None) is None:
                raise
            attempt += 1
            wait_for_mteam_retry(error, path, attempt)


def _mteam_json_once(path, token, payload=None, method="POST", form=False, multipart=False):
    data, _ = mteam_request(path, token, payload, method=method, limit=4 * 1024 * 1024, form=form, multipart=multipart)
    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AppError("M-Team API 返回了无效 JSON。") from error
    if not isinstance(result, dict):
        raise AppError("M-Team API 返回结构无法识别。")
    code = result.get("code")
    if code not in (None, 0, 200, "0", "200"):
        message = str(result.get("message", "")).replace(token, "[已隐藏]")
        if re.search(r"请求过于频繁|請求過於頻繁|rate.?limit|too many requests", message, re.IGNORECASE):
            retry_after = mteam_retry_after(result)
            raise MTeamRateLimitError(
                "M-Team 提示请求过于频繁，已暂停本轮请求。",
                retry_after or MTEAM_DEFAULT_COOLDOWN,
                retry_after_provided=retry_after is not None,
            )
        raise AppError(message or f"M-Team API 错误 ({code})。")
    return result


def mteam_json(path, token, payload=None, method="POST", form=False, multipart=False):
    attempt = 0
    while True:
        try:
            result = _mteam_json_once(path, token, payload, method, form, multipart)
            if attempt and getattr(MTEAM_POLL_CACHE, "active", None) is not None:
                MTEAM_LIMIT_FILE.unlink(missing_ok=True)
            return result
        except MTeamRateLimitError as error:
            if getattr(MTEAM_POLL_CACHE, "active", None) is None:
                raise
            attempt += 1
            wait_for_mteam_retry(error, path, attempt)


def mteam_retry_after(result):
    retry_keys = {"retryafter", "retryafterseconds", "retryseconds", "retryin"}
    pending = [result]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                normalized_key = re.sub(r"[^a-z]", "", str(key).casefold())
                if normalized_key in retry_keys:
                    try:
                        seconds = int(float(item))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if seconds > 1_000_000_000:
                        seconds -= int(time.time())
                    if seconds > 0:
                        return max(60, min(seconds, 21600))
                elif isinstance(item, (dict, list)):
                    pending.append(item)
        elif isinstance(value, list):
            pending.extend(item for item in value if isinstance(item, (dict, list)))
    return None


def rate_limit_retry_delay(error, previous_limit):
    consecutive = max(0, int(previous_limit.get("consecutive_rate_limits", 0) or 0)) + 1
    base = error.retry_after if error.retry_after_provided else MTEAM_DEFAULT_COOLDOWN
    delay = min(21600, max(base, MTEAM_DEFAULT_COOLDOWN) * (2 ** min(consecutive - 1, 5)))
    return consecutive, delay


def result_data(result):
    value = result.get("data")
    if isinstance(value, dict) and "data" in value:
        return value["data"]
    return value


@measure_stage("detail")
def mteam_detail(identifier, token, force_refresh=False):
    cache = getattr(MTEAM_POLL_CACHE, "active", None)
    cache_key = str(identifier)
    if not force_refresh and cache is not None and cache_key in cache["details"]:
        detail, response = cache["details"][cache_key]
        performance_count("detail_hits")
        log_http_json("M-Team", "/torrent/detail", None, cache_source="本轮内存", cached_data=response,
                      request_payload={"id": identifier}, secrets=(token,),
                      code=f"M-Team ID {cache_key}" if cache_key.isdigit() else "")
        return dict(detail)
    if not force_refresh:
        started = time.perf_counter()
        connection = connect_video_database()
        try:
            row = connection.execute(
                "SELECT response_json, checked_at FROM mteam_detail_cache WHERE mteam_id=?", (cache_key,),
            ).fetchone()
            if row and time.time() - row[1] < MTEAM_DETAIL_CACHE_TTL_SECONDS:
                response = json.loads(row[0])
                detail = mteam_detail_data(response)
                if cache is not None:
                    cache["details"][cache_key] = dict(detail), response
                performance_count("detail_persistent_hits")
                log_http_json("M-Team", "/torrent/detail", None, row[0], cache_source="SQLite",
                              elapsed=time.perf_counter() - started, secrets=(token,), request_payload={"id": identifier})
                return detail
        finally:
            connection.close()
    result = mteam_json("/torrent/detail", token, {"id": identifier}, multipart=True)
    detail = mteam_detail_data(result)
    if cache is not None:
        cache["details"][cache_key] = dict(detail), result
    connection = connect_video_database()
    try:
        with connection:
            connection.execute(
                """INSERT INTO mteam_detail_cache(mteam_id, response_json, checked_at) VALUES (?, ?, ?)
                   ON CONFLICT(mteam_id) DO UPDATE SET response_json=excluded.response_json, checked_at=excluded.checked_at""",
                (cache_key, json.dumps(result, ensure_ascii=False, separators=(",", ":")), time.time()),
            )
    finally:
        connection.close()
    return detail


def mteam_detail_data(response):
    detail = result_data(response)
    if isinstance(detail, dict):
        for key in ("torrent", "detail", "item"):
            if isinstance(detail.get(key), dict):
                return detail[key]
        return detail
    raise AppError("M-Team 影片详情结果结构无法识别。")


def parse_mteam_options(response):
    data = result_data(response)
    items = data if isinstance(data, list) else next((data.get(key) for key in ("data", "records", "items", "results", "list") if isinstance(data, dict) and isinstance(data.get(key), list)), [])
    output = {}
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        names = [item.get(key) for key in ("name", "nameCn", "nameZh", "nameEn", "label", "value") if item.get(key) not in (None, "")]
        if names:
            output[str(item["id"])] = " ".join(str(name) for name in names)
    return output


def mteam_option_map(endpoint, token, required_ids=()):
    cache = getattr(MTEAM_POLL_CACHE, "active", None)
    required = {str(identifier) for identifier in required_ids} - {"0"}
    is_subtitle_dictionary = endpoint == "/subtitle/langs"
    parse_options = parse_mteam_subtitle_languages if is_subtitle_dictionary else parse_mteam_options
    started = time.perf_counter()
    entry = cache["options"].get(endpoint) if cache is not None else None
    source = "本轮内存" if entry is not None else "SQLite"
    if entry is None:
        with closing(connect_video_database()) as connection:
            row = connection.execute(
                "SELECT response_json, checked_at FROM mteam_option_cache WHERE endpoint=?", (endpoint,),
            ).fetchone()
        if row:
            try:
                response = json.loads(row[0])
                options = parse_options(response) if isinstance(response, dict) else {}
                if options:
                    entry = options, response, row[1]
            except (ValueError, RecursionError):
                pass
    if entry is not None:
        options, response, checked_at = entry
        age = time.time() - checked_at
        if required <= options.keys() or 0 <= age < MTEAM_OPTION_REFRESH_INTERVAL:
            performance_count("option_hits")
            if cache is None or endpoint not in cache.setdefault("options_logged", set()):
                log_http_json("M-Team", endpoint, None, cache_source=source, cached_data=response,
                              elapsed=time.perf_counter() - started, secrets=(token,))
                if cache is not None:
                    cache["options_logged"].add(endpoint)
            if cache is not None:
                cache["options"][endpoint] = entry
            return dict(options)
    try:
        response = mteam_json(endpoint, token) if is_subtitle_dictionary else mteam_json(endpoint, token, {})
        options = parse_options(response)
        if not options and entry is not None:
            raise AppError("M-Team 选项字典为空。")
    except (MTeamRateLimitError, MTeamRequestInterrupted):
        raise
    except AppError:
        if entry is None:
            raise
        options, response, _ = entry
        performance_count("option_hits")
        log_http_json("M-Team", endpoint, None, cache_source=source, cached_data=response, secrets=(token,))
        if cache is not None:
            cache.setdefault("options_logged", set()).add(endpoint)
    checked_at = time.time()
    if options:
        with closing(connect_video_database()) as connection, connection:
            connection.execute(
                """INSERT INTO mteam_option_cache(endpoint, response_json, checked_at) VALUES (?, ?, ?)
                   ON CONFLICT(endpoint) DO UPDATE SET response_json=excluded.response_json, checked_at=excluded.checked_at""",
                (endpoint, json.dumps(response, ensure_ascii=False, separators=(",", ":")), checked_at),
            )
    if cache is not None:
        cache["options"][endpoint] = options, response, checked_at
    return dict(options)


def mteam_search_item_id(item):
    return item.get("id", item.get("torrentId", item.get("torrent_id")))


class MTeamSearchPromotions:
    def __init__(self, keyword, items, *, uncensored_only=False):
        self.keyword = keyword
        self.uncensored_only = uncensored_only
        self.received_at = time.time()
        self.received_monotonic = time.monotonic()
        context = check_context()
        self.generation = context.generation if context is not None else 0
        self.offers = {
            str(identifier): {key: item.get(key) for key in ("status", "category", "team")}
            for item in items
            if isinstance(item, dict) and (identifier := mteam_search_item_id(item)) is not None
        }

    def needs_refresh(self, identifier):
        context = check_context()
        if context is not None and self.generation != context.generation:
            return True
        if time.monotonic() - self.received_monotonic > MTEAM_FREELEECH_TTL_SECONDS:
            return True
        now = time.time()
        expiries = mteam_promotions.freeleech_expiries(self.offers.get(identifier, {}), now)
        return bool(expiries and self.received_at < max(expiries) <= now)


def mteam_search_page(keyword, token, *, uncensored_only=False):
    payload = {
        "mode": "adult", "categories": [], "visible": 1, "pageNumber": 1, "pageSize": 100,
        "sortDirection": "DESC", "sortField": "CREATED_DATE", "keyword": keyword,
    }
    if uncensored_only:
        payload["labelsNew"] = ["AI破解"]
    result = mteam_json("/torrent/search", token, payload)
    data = result_data(result)
    items = data if isinstance(data, list) else next((data.get(key) for key in ("data", "records", "items", "results", "list") if isinstance(data, dict) and isinstance(data.get(key), list)), None)
    if items is None:
        raise AppError("M-Team 影片搜索结果结构无法识别。")
    return items, MTeamSearchPromotions(keyword, items, uncensored_only=uncensored_only)


@measure_stage("search")
def mteam_search(keyword, token, refresh_existing_info=False, refresh_codes=None, *, uncensored_only=False):
    refresh_codes = set(refresh_codes or ())
    items, promotions = mteam_search_page(keyword, token, uncensored_only=uncensored_only)
    standard_ids = {str(item["standard"]) for item in items if isinstance(item, dict) and str(item.get("standard", "")).isdigit()}
    codec_ids = {str(item["videoCodec"]) for item in items if isinstance(item, dict) and str(item.get("videoCodec", "")).isdigit()}
    standard_map = mteam_option_map("/torrent/standardList", token, standard_ids) if standard_ids else {}
    codec_map = mteam_option_map("/torrent/videoCodecList", token, codec_ids) if codec_ids else {}
    output = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name", item.get("title", "")))
        code = normalize_code(title)
        identifier = mteam_search_item_id(item)
        if not code or identifier is None:
            continue
        metadata = {
            "labelsNew": item.get("labelsNew") or item.get("labels") or item.get("labelList") or item.get("label_list") or item.get("tags", []),
            "labels": item.get("labels", []),
            "labelList": item.get("labelList", item.get("label_list", [])),
            "smallDescr": item.get("smallDescr", ""),
            "subtitle": item.get("subtitle", ""),
            "subtitleType": item.get("subtitleType", item.get("subtitle_type", "")),
            "hasChineseSubtitle": item.get("hasChineseSubtitle", False),
            "description": item.get("description", item.get("descr", "")),
            "tooltip": item.get("tooltip", item.get("labelTooltip", item.get("label_tooltip", ""))),
            "audioInfo": item.get("audioInfo", item.get("audio_info", "")),
            "resolution": next((item.get(key) for key in ("resolution", "videoResolution", "video_resolution", "definition", "quality") if item.get(key)), ""),
            "videoCodec": next((item.get(key) for key in ("videoCodec", "video_codec", "videoEncoding", "video_encoding", "codec") if item.get(key)), ""),
            "standard": item.get("standard", ""),
            "standardTag": item.get("standardTag", item.get("standard_tag", [])),
        }
        detail = {}
        if refresh_existing_info and code in refresh_codes:
            language_marker = json.dumps((metadata["labelsNew"], metadata["subtitleType"], metadata["smallDescr"]), ensure_ascii=False)
            has_language = "hasChineseSubtitle" in item or re.search(r"中字|中文|字幕|subtitle", language_marker, re.IGNORECASE)
            has_resolution = any(metadata.get(key) not in (None, "", 0) for key in ("resolution", "standard", "height"))
            has_codec = metadata.get("videoCodec") not in (None, "", 0)
            if not (has_resolution and has_codec and has_language):
                try:
                    detail = mteam_detail(identifier, token, force_refresh=True)
                except MTeamRateLimitError:
                    raise
                except AppError:
                    detail = {}
                for key in (
                    "labels", "labelsNew", "labelList", "label_list", "tags", "smallDescr", "subtitle", "subtitleType", "subtitle_type",
                    "subtitleLanguage", "subtitle_language", "language", "description", "descr",
                    "tooltip", "labelTooltip", "label_tooltip",
                    "audioInfo", "audio_info", "hasChineseSubtitle", "standard", "videoCodec",
                    "resolution", "videoResolution", "video_resolution", "definition", "quality", "height",
                    "video_codec", "videoEncoding", "video_encoding", "codec",
                ):
                    if detail.get(key) not in (None, "", [], {}, 0):
                        metadata[key] = detail[key]
                if str(metadata.get("standard", "")).isdigit() and str(metadata["standard"]) not in standard_map:
                    standard_map.update(mteam_option_map("/torrent/standardList", token, (metadata["standard"],)))
                if str(metadata.get("videoCodec", "")).isdigit() and str(metadata["videoCodec"]) not in codec_map:
                    codec_map.update(mteam_option_map("/torrent/videoCodecList", token, (metadata["videoCodec"],)))
        if str(metadata["standard"]).isdigit():
            metadata["standardName"] = standard_map.get(str(metadata["standard"]), "")
        if str(metadata["videoCodec"]).isdigit():
            metadata["videoCodecName"] = codec_map.get(str(metadata["videoCodec"]), "")
        language_marker = json.dumps((metadata["labelsNew"], metadata["subtitleType"], metadata["smallDescr"]), ensure_ascii=False)
        has_language = "hasChineseSubtitle" in metadata or re.search(r"中字|中文|字幕|subtitle", language_marker, re.IGNORECASE)
        metadata_complete = bool(
            (metadata.get("resolution") or metadata.get("standardName") or metadata.get("standard") or metadata.get("height"))
            and (metadata.get("videoCodecName") or metadata.get("videoCodec") or metadata.get("video_codec") or metadata.get("codec"))
            and has_language
        )
        summary_rank = release_rank(
            " ".join((title, str(metadata.get("smallDescr", "")), str(metadata.get("subtitle", "")))),
            {"labelsNew": metadata.get("labelsNew", []), "hasChineseSubtitle": metadata.get("hasChineseSubtitle", False)},
        )
        structured_resolution = explicit_resolution_rank(
            metadata.get("resolution") or metadata.get("standardName") or metadata.get("standard", ""),
            metadata.get("height", 0),
        )
        structured_codec = release_rank("", {"videoCodec": metadata.get("videoCodecName") or metadata.get("videoCodec") or metadata.get("video_codec") or metadata.get("codec", "")})[2]
        summary_conflict = (
            (structured_resolution is not None and summary_rank[0] > structured_resolution)
            or (structured_codec > 0 and summary_rank[2] > structured_codec)
        )
        candidate_rank = list(release_rank(title, metadata))
        if summary_conflict:
            candidate_rank = [max(left, right) for left, right in zip(candidate_rank, summary_rank)]
            metadata_complete = False
        output.append({
            "id": str(identifier), "code": code, "title": title,
            "subtitle": str(metadata.get("smallDescr") or metadata.get("subtitle") or ""),
            "small_descr": str(metadata.get("smallDescr") or ""),
            "labels_new": metadata.get("labelsNew", []),
            "resolution": str(metadata.get("resolution") or metadata.get("standardName") or metadata.get("standard") or ""),
            "video_codec": str(metadata.get("videoCodecName") or metadata.get("videoCodec") or metadata.get("video_codec") or metadata.get("codec") or ""),
            "rank": candidate_rank, "metadata_complete": bool(metadata_complete),
            "seeders": count_value(item.get("seeders", item.get("seed", item.get("seedersCount", 0)))),
            "created": str(item.get("createdDate", item.get("createdAt", ""))),
            "_search_promotions": promotions,
        })
    return output


def candidate_metadata(candidate):
    subtitle = candidate.get("subtitle", "")
    return {
        "id": candidate["id"],
        "title": candidate["title"],
        "subtitle": subtitle,
        "subtitle_checked": bool(candidate.get("subtitle_checked", subtitle)),
        "rank": candidate["rank"],
        "resolution": candidate.get("resolution", ""),
        "video_codec": candidate.get("video_codec", ""),
        "mediainfo": str(candidate.get("mediainfo", "") or ""),
        "mediainfo_checked": bool(candidate.get("mediainfo_checked", bool(candidate.get("mediainfo")))),
        "cover_url": str(candidate.get("cover_url", "") or ""),
        "cover_checked": bool(candidate.get("cover_checked", bool(candidate.get("cover_url")))),
        "cover_source_mteam_id": candidate.get("cover_source_mteam_id", ""),
        "screenshot_source_mteam_id": candidate.get("screenshot_source_mteam_id", ""),
        "dmm_detail_checked": bool(candidate.get("dmm_detail_checked", False)),
        **({"screenshot_urls": candidate["screenshot_urls"]} if "screenshot_urls" in candidate else {}),
        **({"dmm_code": candidate["dmm_code"]} if "dmm_code" in candidate else {}),
        "metadata_complete": bool(candidate.get("metadata_complete", False)),
        "mteam_rank_version": MTEAM_RANK_VERSION,
    }


def metadata_is_complete(metadata):
    return bool(metadata and metadata.get("metadata_complete") and metadata.get("mteam_rank_version") == MTEAM_RANK_VERSION)


def detail_mediainfo(detail):
    return str(next((detail.get(key) for key in ("mediainfo", "mediaInfo", "media_info") if detail.get(key)), "") or "")


def valid_detail_image_urls(candidates):
    urls = []
    seen = set()
    for value in candidates:
        if not isinstance(value, str):
            continue
        try:
            url = value.strip()
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme in ("https", "http") and parsed.hostname and parsed.username is None and parsed.password is None and not any(ord(char) <= 32 or ord(char) == 127 for char in url) and url not in seen:
                urls.append(url)
                seen.add(url)
        except ValueError:
            continue
    return urls


def detail_description_images(detail):
    description = str(detail.get("descr") or detail.get("description") or "")
    images = re.finditer(
        r'!\[[^\]]*\]\((https?://[^\s)]+)\)|\[img(?:=[^\]]*)?\]\s*(https?://[^\s\[]+)\s*\[/img\]|<img\b[^>]*?\ssrc\s*=\s*["\'](https?://[^"\']+)["\']',
        description, re.IGNORECASE,
    )
    return valid_detail_image_urls(next(url for url in match.groups() if url) for match in images)


def detail_cover_url(detail):
    value = detail.get("imageList")
    images = valid_detail_image_urls(value) if isinstance(value, list) else []
    if not images:
        images = detail_description_images(detail)
    return images[0] if images else ""


def dmm_screenshot_base(cover_url):
    if not isinstance(cover_url, str):
        return ""
    try:
        parsed = urllib.parse.urlsplit(cover_url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ("pics.dmm.co.jp", "pics.dmm.com") or parsed.username is not None or parsed.password is not None:
        return ""
    match = re.fullmatch(r"/(digital/video|mono/movie/adult)/([a-z0-9_]+)/\2p[ls]\.(?:jpe?g|webp|png)", parsed.path, re.IGNORECASE)
    if match is None:
        return ""
    collection, product = match.groups()
    if collection.lower() == "mono/movie/adult":
        digital_id = re.fullmatch(r"([a-z]+)(\d{1,5})", product)
        if digital_id is None:
            return ""
        prefix, number = digital_id.groups()
        product = prefix.lower() + number.zfill(5)
    return f"https://{parsed.hostname}/digital/video/{product}/{product}"


def detail_screenshot_urls(detail, cover):
    def image_key(url):
        parsed = urllib.parse.urlsplit(url)
        return parsed.hostname, parsed.path

    lists = [detail.get(key) for key in ("screenshotList", "screenshots", "sampleImageList", "imageList")]
    images = valid_detail_image_urls(url for values in lists if isinstance(values, list) for url in values)
    cover_key = image_key(cover)
    base = dmm_screenshot_base(cover)
    shots = [url for url in images if image_key(url) != cover_key and (not base or dmm_screenshot_base(url) != base)]
    if shots:
        return shots
    description_images = [url for url in detail_description_images(detail) if image_key(url) != cover_key]
    if base:
        # General description images may be release proofs. Use numbered DMM samples for this cover.
        return [url for url in description_images if re.fullmatch(re.escape(base) + r"-\d+\.(?:jpe?g|png|webp)(?:\?.*)?", url, re.IGNORECASE)]
    return description_images


def infer_dmm_code_from_cover(cover):
    try:
        parsed = urllib.parse.urlsplit(cover)
    except ValueError:
        return ""
    if parsed.hostname not in ("pics.dmm.co.jp", "pics.dmm.com"):
        return ""
    mono = re.fullmatch(r"/mono/movie/adult/([a-z0-9]+)/\1pl\.(?:jpe?g|png|webp)", parsed.path, re.IGNORECASE)
    if mono:
        product = mono[1].lower()
    else:
        digital = re.fullmatch(r"/digital/video/([a-z]+)(\d+)/\1\2(?:-\d+)?\.(?:jpe?g|png|webp)", parsed.path, re.IGNORECASE)
        if not digital:
            return ""
        prefix, digits = digital.groups()
        product = prefix.lower() + (digits.lstrip("0") or "0").zfill(3)
    return f"https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={product}/"


def detail_image_metadata(detail):
    cover = detail_cover_url(detail)
    dmm_code = detail.get("dmmCode") or detail.get("dmm_code")
    dmm_code = dmm_code.strip() if isinstance(dmm_code, str) else ""
    if not dmm_code:
        dmm_code = infer_dmm_code_from_cover(cover)
    return {
        "cover_url": cover, "cover_checked": True, "screenshot_urls": detail_screenshot_urls(detail, cover),
        "dmm_code": dmm_code, "dmm_detail_checked": True,
        "cover_source_mteam_id": "", "screenshot_source_mteam_id": "",
    }


def enrich_candidate_from_detail(candidate, token, detail=None):
    detail = detail if detail is not None else mteam_detail(candidate["id"], token)
    metadata = dict(detail)
    if "labelsNew" not in metadata and "labels" in metadata:
        metadata["labelsNew"] = metadata["labels"]
    resolution = next((metadata.get(key) for key in ("resolution", "videoResolution", "video_resolution", "definition", "quality", "standardName", "standard_name", "standard", "height") if metadata.get(key) not in (None, "", 0)), "")
    codec = next((metadata.get(key) for key in ("videoCodecName", "video_codec_name", "videoCodec", "video_codec", "videoEncoding", "video_encoding", "codec") if metadata.get(key) not in (None, "", 0)), "")
    standard_map = {}
    codec_map = {}
    if str(resolution).isdigit():
        standard_map = mteam_option_map("/torrent/standardList", token, (resolution,))
        resolution = standard_map.get(str(resolution), resolution)
    if str(codec).isdigit():
        codec_map = mteam_option_map("/torrent/videoCodecList", token, (codec,))
        codec = codec_map.get(str(codec), codec)
    mediainfo = detail_mediainfo(metadata)
    media_stream = mediainfo_video_stream(mediainfo)
    if media_stream["height"]:
        metadata["height"] = media_stream["height"]
        resolution = f"{media_stream['height']}p"
    if media_stream["codec"]:
        codec = media_stream["codec"]
    language_keys = ("labelsNew", "labels", "smallDescr", "subtitle", "subtitleType", "subtitle_type", "subtitleLanguage", "subtitle_language", "language", "description", "descr", "hasChineseSubtitle")
    has_language = any(key in metadata for key in language_keys)
    metadata_complete = bool(resolution and codec and has_language)
    rank = list(release_rank(candidate["title"], {**metadata, "resolution": resolution or candidate.get("resolution", ""), "videoCodec": codec or candidate.get("video_codec", "")}))
    detail_resolution_rank = explicit_resolution_rank(resolution, metadata.get("height", 0))
    if detail_resolution_rank is not None:
        rank[0] = detail_resolution_rank
    previous_rank = candidate.get("rank", [0, 0, 0])
    if not resolution:
        rank[0] = previous_rank[0]
    if not has_language:
        rank[1] = previous_rank[1]
    if not codec:
        rank[2] = previous_rank[2]
    return {
        **candidate,
        "subtitle": str(next((detail.get(key) for key in ("smallDescr", "small_descr", "subtitle", "subTitle") if detail.get(key)), candidate.get("subtitle", "")) or ""),
        "resolution": str(resolution or candidate.get("resolution", "")),
        "video_codec": str(codec or candidate.get("video_codec", "")),
        "rank": rank,
        "metadata_complete": metadata_complete,
        "mediainfo": mediainfo,
        "mediainfo_checked": True,
        **detail_image_metadata(detail),
        "_mteam_detail": detail,
    }


def detail_contains_performer(detail, performer):
    expected = normalized_performer_name(performer)
    if not expected:
        return False
    accepted_names = {expected}
    connection = connect_video_database()
    try:
        actress_rows = connection.execute(
            "SELECT source_name, chinese_name, canonical_name FROM actresses"
        ).fetchall()
    finally:
        connection.close()
    selected_groups = set()
    for source_name, chinese_name, canonical_name in actress_rows:
        canonical = canonical_name or source_name
        if expected in {normalized_performer_name(source_name), normalized_performer_name(chinese_name), normalized_performer_name(canonical)}:
            selected_groups.add(canonical)
            accepted_names.update(
                normalized_performer_name(value)
                for value in (source_name, chinese_name, canonical)
                if value
            )
    if selected_groups:
        for source_name, chinese_name, canonical_name in actress_rows:
            if (canonical_name or source_name) in selected_groups:
                accepted_names.update(
                    normalized_performer_name(value)
                    for value in (source_name, chinese_name)
                    if value
                )
    values = []

    def collect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                values.append(str(key))
                collect(child)
        elif isinstance(value, (list, tuple, set)):
            for child in value:
                collect(child)
        elif value is not None:
            values.append(str(value))

    collect(detail)
    haystack = "".join(char for char in unicodedata.normalize("NFKC", " ".join(values)).casefold() if char.isalnum())
    return any(name in haystack for name in accepted_names)


def normalized_performer_name(performer):
    return "".join(char for char in unicodedata.normalize("NFKC", str(performer)).casefold() if char.isalnum())


def find_download_value(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("url", "downloadUrl", "download_url", "token", "downloadToken", "credential", "dlToken"):
            if value.get(key):
                return str(value[key])
    return ""


def mteam_download_url(value):
    if value.startswith(("https://", "http://")):
        parsed = urllib.parse.urlparse(value)
        allowed_host = parsed.hostname == MTEAM_API_HOST or is_mteam_host(parsed.hostname or "") or is_mteam_download_host(parsed.hostname or "")
        if parsed.scheme != "https" or not allowed_host or parsed.username or parsed.password or parsed.port:
            raise AppError(f"M-Team 返回了不受信任的种子下载主机：{parsed.hostname or '未知'}。")
        return value
    if value.startswith("/api/"):
        return f"https://{MTEAM_API_HOST}{value}"
    if value.startswith("/"):
        return f"{MTEAM_API_BASE}{value}"
    if value.startswith("api/"):
        return f"https://{MTEAM_API_HOST}/{value}"
    if "torrent/" in value:
        return f"{MTEAM_API_BASE}/torrent/{value.split('torrent/', 1)[-1].lstrip('/')}"
    return f"{MTEAM_API_BASE}/torrent/download?token={urllib.parse.quote(value, safe='%')}"


def _mteam_download_request_once(url, limit=MAX_RESPONSE_BYTES):
    if not url.startswith("https://"):
        raise AppError("M-Team 返回了无效的种子下载地址。")
    request = urllib.request.Request(url, headers={
        "Accept": "application/x-bittorrent, application/octet-stream, application/json, */*",
        "User-Agent": "AVSubscribe/1.0",
    }, method="GET")
    wait_for_mteam_request()
    started = time.perf_counter()
    try:
        with MTEAM_DOWNLOAD_OPENER.open(request, timeout=30) as response:
            body = response.read(limit + 1)
            elapsed = time.perf_counter() - started
            metadata = {"status": response.status, "content_type": response.headers.get_content_type(), "content_disposition": response.headers.get("Content-Disposition", ""), "url": response.geturl()}
    except urllib.error.HTTPError as error:
        log_http_error_json("M-Team", "/torrent/download", error, started)
        if error.code in (401, 403):
            raise AppError("M-Team 种子下载授权无效或已过期。") from error
        if error.code == 429:
            retry_after = error.headers.get("Retry-After", "") if error.headers else ""
            try:
                retry_after = int(retry_after)
            except (TypeError, ValueError):
                retry_after = MTEAM_DEFAULT_COOLDOWN
            raise MTeamRateLimitError("M-Team 种子下载请求过于频繁，已暂停本轮请求。", retry_after, retry_after_provided=True) from error
        raise AppError(f"M-Team 种子下载失败 (HTTP {error.code})。") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise AppError("连接 M-Team 种子下载节点失败，请检查 NAS 网络。") from error
    if len(body) > limit:
        raise AppError("M-Team 种子文件超过允许大小。")
    log_http_json("M-Team", "/torrent/download", metadata["status"], body, elapsed=elapsed)
    return body, metadata


def mteam_download_request(url, limit=MAX_RESPONSE_BYTES):
    attempt = 0
    while True:
        try:
            result = _mteam_download_request_once(url, limit)
            if attempt and getattr(MTEAM_POLL_CACHE, "active", None) is not None:
                MTEAM_LIMIT_FILE.unlink(missing_ok=True)
            return result
        except MTeamRateLimitError as error:
            if getattr(MTEAM_POLL_CACHE, "active", None) is None:
                raise
            attempt += 1
            wait_for_mteam_retry(error, "种子文件下载", attempt)


def fetch_torrent(torrent_id, token):
    link = result_data(mteam_json("/torrent/genDlToken", token, {"id": str(torrent_id)}, form=True))
    value = find_download_value(link)
    if not value:
        raise AppError("M-Team 未返回有效的种子下载链接。")
    data, metadata = mteam_download_request(mteam_download_url(value))
    if metadata["content_type"] == "application/json" or data.lstrip().startswith(b"{"):
        try:
            error = json.loads(data.decode("utf-8", errors="replace"))
            message = str(error.get("message", "")) if isinstance(error, dict) else ""
        except json.JSONDecodeError:
            message = ""
        raise AppError("M-Team 种子下载失败" + (f"：{message}" if message else "。"))
    if not data.startswith(b"d"):
        raise AppError("M-Team 下载响应不是有效种子文件。")
    return data


def mteam_subtitle_items(result):
    data = result_data(result)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "records", "items", "results", "list"):
            if isinstance(data.get(key), list):
                return data[key]
    raise AppError("M-Team 字幕搜索结果结构无法识别。")


def parse_mteam_subtitle_languages(response):
    data = result_data(response)
    languages = {}
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            identifier = item.get("id", item.get("value", item.get("langId")))
            label = item.get("langName", item.get("name", item.get("label", item.get("text", item.get("lang", "")))))
            if identifier is not None and label:
                languages[str(identifier)] = str(label)
    elif isinstance(data, dict):
        for identifier, item in data.items():
            if isinstance(item, dict):
                label = item.get("langName", item.get("name", item.get("label", item.get("text", ""))))
                identifier = item.get("id", item.get("value", identifier))
            else:
                label = item
            if label:
                languages[str(identifier)] = str(label)
    return languages


def mteam_subtitle_language_map(token, required_ids=()):
    return mteam_option_map("/subtitle/langs", token, required_ids)


def mteam_subtitle_count(value):
    if isinstance(value, int):
        return value
    match = re.search(r"\d[\d,]*", str(value or "").replace(" ", ""))
    return int(match.group().replace(",", "")) if match else 0


def mteam_subtitle_language_value(item):
    value = item.get("lang", item.get("langId", item.get("language", "")))
    if isinstance(value, dict):
        return value.get("name", value.get("label", value.get("id", "")))
    return value


def mteam_subtitle_language(item, languages):
    value = mteam_subtitle_language_value(item)
    label = str(languages.get(str(value), value) or "").strip()
    normalized = unicodedata.normalize("NFKC", label).casefold()
    if not any(marker in normalized for marker in ("chinese", "中文", "汉语", "漢語", "mandarin", "繁体", "繁體", "简体", "簡體", "zh-hk", "zh-tw", "zh-cn", "zh-hans", "zh-hant", "\bchi\b", "\bzho\b")):
        return ""
    if "简体" in normalized or "簡體" in normalized or "simplified" in normalized or "zh-cn" in normalized or "zh-hans" in normalized:
        return "zh-CN"
    if "繁体" in normalized or "繁體" in normalized or "traditional" in normalized or any(tag in normalized for tag in ("zh-hk", "zh-tw", "zh-hant")):
        return "zh-HK"
    return "zh-HK"


def mteam_subtitle_extension(metadata, data=b""):
    disposition = str(metadata.get("content_disposition", ""))
    match = re.search(r"filename\*?=(?:UTF-8''|\")?([^;\"]+)", disposition, re.IGNORECASE)
    extension = Path(urllib.parse.unquote(match.group(1).strip().strip('"'))).suffix.casefold() if match else ""
    if extension in SUBTITLE_EXTENSIONS:
        return extension
    media_type = str(metadata.get("content_type", "")).casefold().split(";", 1)[0].strip()
    extension = {"application/x-subrip": ".srt", "text/srt": ".srt", "text/x-ssa": ".ssa", "text/x-ass": ".ass", "text/vtt": ".vtt"}.get(media_type, "")
    if extension:
        return extension
    return ".srt" if data.lstrip().startswith((b"1\n", b"1\r\n", b"WEBVTT", b"[Script Info]")) else ""


@measure_stage("subtitle")
def mteam_subtitle_download(code, torrent_id, video_paths, token):
    settings = get_settings()
    cache = getattr(MTEAM_POLL_CACHE, "active", None)
    listings = cache.setdefault("subtitle_lists", {}) if cache is not None else {}
    identifier = str(torrent_id)
    if identifier not in listings:
        response = mteam_json(
            f"/subtitle/list?id={urllib.parse.quote(identifier, safe='')}", token, method="POST",
        )
        listings[identifier] = mteam_subtitle_items(response), response
    else:
        performance_count("subtitle_list_hits")
        log_http_json("M-Team", "/subtitle/list", None, cache_source="本轮内存", cached_data=listings[identifier][1],
                      request_payload={"id": identifier}, secrets=(token,), code=code, settings=settings)
    results, _ = listings[identifier]
    language_ids = {
        value for item in results
        if isinstance(item, dict) and (value := str(mteam_subtitle_language_value(item))).isdigit()
    }
    languages = mteam_subtitle_language_map(token, language_ids) if language_ids else {}
    candidates = []
    unknown_languages = 0
    foreign_ids = 0
    for item in results:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        linked_torrent_id = next((item.get(key) for key in ("torrentId", "torrent_id", "torrentID", "videoId", "video_id", "resourceId", "resource_id", "mteamId", "mteam_id", "movieId", "movie_id") if item.get(key) not in (None, "")), None)
        if isinstance(linked_torrent_id, dict):
            linked_torrent_id = linked_torrent_id.get("id", linked_torrent_id.get("torrentId"))
        if linked_torrent_id is not None and str(linked_torrent_id) != str(torrent_id):
            foreign_ids += 1
            continue
        language = mteam_subtitle_language(item, languages)
        if language:
            candidates.append((mteam_subtitle_count(item.get("hits", item.get("downloads", item.get("downloadCount", 0)))), item, language))
        else:
            unknown_languages += 1
    log_debug(
        settings,
        f"M-Team 字幕列表 id={torrent_id}（{code}）：返回 {len(results)} 条，识别中文字幕 {len(candidates)} 条，排除其他影片 ID {foreign_ids} 条，无法识别语言 {unknown_languages} 条。",
    )
    if not candidates:
        return {"status": "not_found", "files": []}
    _downloads, chosen, language = max(candidates, key=lambda row: row[0])
    link = result_data(mteam_json(f"/subtitle/genlink?id={urllib.parse.quote(str(chosen['id']), safe='')}", token, method="POST"))
    if isinstance(link, dict):
        link = link.get("credential", link.get("token", ""))
    if not isinstance(link, str) or not link:
        raise AppError("M-Team 没有返回有效的字幕下载凭据。")
    data, metadata = mteam_request(f"/subtitle/dlV2?credential={urllib.parse.quote(link, safe='%')}", token, limit=MAX_SUBTITLE_BYTES)
    archive = io.BytesIO(data)
    if zipfile.is_zipfile(archive):
        try:
            with zipfile.ZipFile(archive) as source:
                accepted = []
                total_size = 0
                for member in source.infolist():
                    name = member.filename.replace("\\", "/")
                    path = Path(name)
                    if path.is_absolute() or ".." in path.parts or (len(name) > 1 and name[1] == ":"):
                        raise AppError("M-Team 字幕压缩包包含越界路径。")
                    if member.is_dir():
                        continue
                    if (member.external_attr >> 16) & 0o170000 == 0o120000:
                        raise AppError("M-Team 字幕压缩包包含符号链接。")
                    if path.suffix.casefold() in SUBTITLE_EXTENSIONS:
                        if member.file_size > MAX_SUBTITLE_BYTES:
                            raise AppError("M-Team 字幕文件超过允许大小。")
                        total_size += member.file_size
                        if total_size > MAX_SUBTITLE_BYTES:
                            raise AppError("M-Team 字幕压缩包解压体积超过限制。")
                        accepted.append(member)
                if not accepted:
                    raise AppError("M-Team 字幕压缩包内没有支持的字幕文件。")
                data = source.read(accepted[0])
                extension = Path(accepted[0].filename).suffix.casefold()
        except zipfile.BadZipFile as error:
            raise AppError("M-Team 字幕压缩包无效。") from error
    else:
        if metadata.get("content_type") == "application/json" or data.lstrip().startswith(b"{"):
            raise AppError("M-Team 字幕下载接口返回 JSON，而不是字幕文件。")
        extension = mteam_subtitle_extension(metadata, data)
    if extension not in SUBTITLE_EXTENSIONS or not data or len(data) > MAX_SUBTITLE_BYTES:
        raise AppError("M-Team 返回的内容不是有效字幕文件。")
    saved = []
    for video in video_paths:
        video = Path(video)
        target = video.with_name(f"{video.stem}.MT.{language}{extension}")
        if target.parent.resolve() != video.parent.resolve():
            raise AppError("字幕文件名无效。")
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        invalidate_local_scans(str(video.parent))
        try:
            temporary.write_bytes(data)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        saved.append(str(target))
    return {"status": "downloaded", "id": str(chosen["id"]), "downloads": _downloads, "language": language, "files": saved}


def bencode_end(data, start):
    marker = data[start:start + 1]
    if marker == b"i":
        return data.index(b"e", start) + 1
    if marker in (b"l", b"d"):
        position = start + 1
        while data[position:position + 1] != b"e":
            position = bencode_end(data, position)
        return position + 1
    colon = data.index(b":", start)
    length = int(data[start:colon])
    return colon + 1 + length


def torrent_info_hash(data):
    if not data.startswith(b"d"):
        raise AppError("种子文件格式无效。")
    position = 1
    while data[position:position + 1] != b"e":
        key_end = bencode_end(data, position)
        colon = data.index(b":", position)
        key = data[colon + 1:key_end]
        value_start = key_end
        value_end = bencode_end(data, value_start)
        if key == b"info":
            return hashlib.sha1(data[value_start:value_end]).hexdigest()
        position = value_end
    raise AppError("种子文件缺少 info 区块。")


def read_response_body(response, limit):
    reader = getattr(response, "read1", None) or response.read
    chunks = []
    size = 0
    while size <= limit:
        chunk = reader(min(64 * 1024, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise AppError("下载器响应超过允许大小。")
    return b"".join(chunks)


class Downloader:
    def __init__(self, config):
        self.config = config
        self.base = config.get("url", "").rstrip("/")
        if not self.base:
            raise AppError("请先配置下载器 Web API 地址。")
        self.cookies = {}
        self._qb_authenticated = False
        session_identity = json.dumps([self.base, config.get("username", ""), config.get("password", "")], ensure_ascii=False)
        session_key = hashlib.sha256(session_identity.encode("utf-8")).hexdigest()
        self._session_file = DATA_ROOT / f"qb-session-{session_key}.json"
        self._session_lock = DATA_ROOT / f"qb-session-{session_key}.lock"
        self.progress_callback = None
        self._subscription_category_ready = False

    def _progress(self, message, event):
        if self.progress_callback:
            self.progress_callback(message, event)

    def _url(self, path):
        return self.base + path

    def _to_downloader_path(self, path):
        return map_path_prefix(path, self.config.get("path_mappings", []), "local", "remote")

    def _to_local_path(self, path):
        return map_path_prefix(path, self.config.get("path_mappings", []), "remote", "local")

    def _request(self, path, data=None, headers=None, method=None, content_type=None, accept_status=(), _retry_auth=True):
        performance_count("qb_requests")
        request_headers = dict(headers or {})
        if path != "/api/v2/auth/login" and self.cookies:
            request_headers.update(self._qb_headers())
        if content_type:
            request_headers["Content-Type"] = content_type
        request = urllib.request.Request(self._url(path), data=data, headers=request_headers, method=method)
        started = time.perf_counter()
        try:
            response = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as error:
            if error.code not in accept_status:
                log_http_error_json("qBittorrent", path, error, started,
                                    secrets=(self.config.get("password"), *self.cookies.values()),
                                    request_data=data, content_type=content_type)
            if error.code in (401, 403) and path != "/api/v2/auth/login" and _retry_auth:
                rejected_sid = self.cookies.get("SID", "")
                error.close()
                self.cookies.clear()
                self._qb_authenticated = False
                self._qb_login(rejected_sid=rejected_sid)
                return self._request(path, data, headers, method, content_type, accept_status, _retry_auth=False)
            if error.code in accept_status:
                return error, started
            if error.code in (401, 403):
                raise AppError("下载器认证失败，请检查用户名和密码。") from error
            raise AppError(f"下载器 API 请求失败 (HTTP {error.code})。") from error
        return response, started

    def _json(self, path, payload=None, form=False, headers=None, method=None, accept_status=()):
        if form:
            body = urllib.parse.urlencode(payload or {}).encode()
            content_type = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(payload).encode() if payload is not None else None
            content_type = "application/json" if body is not None else None
        response, started = self._request(path, body, headers, method or ("POST" if body is not None else "GET"), content_type, accept_status)
        raw = read_response_body(response, 8 * 1024 * 1024)
        log_http_json("qBittorrent", path, response.status, raw, elapsed=time.perf_counter() - started,
                      request_payload=payload, secrets=(self.config.get("password"), *self.cookies.values()))
        if response.status >= 400:
            raise AppError(f"下载器 API 请求失败 (HTTP {response.status})。")
        try:
            value = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise AppError("下载器返回了无效 JSON。") from error
        return value, response

    def _qb_login(self, rejected_sid=None):
        if rejected_sid is None and (self._qb_authenticated or self.cookies.get("SID")):
            return
        # Share the SID between scheduler and CGI processes; only one may log in.
        with QB_SESSION_THREAD_LOCK, file_lock(self._session_lock):
            try:
                cached = read_json(self._session_file, {})
            except AppError:
                cached = {}
            sid = cached.get("sid", "")
            if isinstance(sid, str) and sid and sid != rejected_sid and not any(ord(ch) < 32 or ord(ch) == 127 for ch in sid):
                self.cookies = {"SID": sid}
                self._qb_authenticated = True
                return
            self._session_file.unlink(missing_ok=True)
            self.cookies.clear()
            self._qb_authenticated = False
            self._progress("正在登录 qBittorrent Web API。", "downloader_auth_started")
            self._qb_login_request()
            self._qb_authenticated = True
            if self.cookies.get("SID"):
                write_json(self._session_file, {"sid": self.cookies["SID"]})
            self._progress("qBittorrent 会话已建立。", "downloader_auth_completed")

    def _qb_login_request(self):
        body = urllib.parse.urlencode({"username": self.config.get("username", ""), "password": self.config.get("password", "")}).encode()
        response, started = self._request("/api/v2/auth/login", body, method="POST", content_type="application/x-www-form-urlencoded")
        raw = read_response_body(response, 1024)
        log_http_json("qBittorrent", "/api/v2/auth/login", response.status, raw,
                      elapsed=time.perf_counter() - started, secrets=(self.config.get("password"),))
        result = raw.decode("utf-8", errors="replace")
        cookie_headers = response.headers.get_all("Set-Cookie", [])
        if response.status != 204 and result.strip() != "Ok.":
            content_type = response.headers.get_content_type()
            if "html" in content_type or result.lstrip().lower().startswith(("<!doctype html", "<html")):
                raise AppError("qBittorrent 地址返回了网页而不是 Web API 登录响应。请确认填写的是 Web UI 地址和端口；若经反向代理访问，请在地址中包含代理子路径。")
            if result.strip().casefold() == "fails.":
                raise AppError("qBittorrent Web API 已拒绝登录。请确认此 Web UI 的用户名和密码，并检查是否因登录失败触发 IP 封禁或访问限制。")
            raise AppError("qBittorrent Web API 登录响应无法识别。请检查地址、端口和 Web UI 配置。")
        if response.status == 204 and not cookie_headers:
            raise AppError("qBittorrent 返回空登录响应但没有会话 Cookie，登录未建立。")
        for cookie in cookie_headers:
            pair = cookie.split(";", 1)[0]
            if "=" in pair:
                key, value = pair.split("=", 1)
                self.cookies[key] = value

    def _qb_headers(self):
        return {"Cookie": "; ".join(f"{key}={value}" for key, value in self.cookies.items())}

    def test(self):
        self._qb_login()
        response, started = self._request("/api/v2/app/version", headers=self._qb_headers())
        result = response.read(1024)
        log_http_json("qBittorrent", "/api/v2/app/version", getattr(response, "status", 200), result,
                      elapsed=time.perf_counter() - started, secrets=(self.config.get("password"), *self.cookies.values()))
        if not result.strip():
            raise AppError("qBittorrent version response was empty.")
        return "qBittorrent 连接成功。"

    def _qb_form_post(self, path, payload, *, accept_status=()):
        body = urllib.parse.urlencode(payload).encode()
        response, started = self._request(
            path, body, headers=self._qb_headers(), method="POST",
            content_type="application/x-www-form-urlencoded", accept_status=accept_status,
        )
        raw = read_response_body(response, 1024 * 1024)
        log_http_json(
            "qBittorrent", path, response.status, raw, elapsed=time.perf_counter() - started,
            request_payload=payload,
            secrets=(self.config.get("password"), *self.cookies.values()),
        )
        if response.status >= 400 and response.status not in accept_status:
            raise AppError(f"下载器 API 请求失败 (HTTP {response.status})。")
        return response.status, raw

    def ensure_subscription_category(self):
        if self.config.get("type") != "qbittorrent" or self._subscription_category_ready:
            return
        self._qb_login()
        categories, _response = self._json("/api/v2/torrents/categories", headers=self._qb_headers())
        if not isinstance(categories, dict):
            raise AppError("qBittorrent 返回的分类列表格式无效。")
        if QB_SUBSCRIPTION_CATEGORY not in categories:
            status, _raw = self._qb_form_post(
                "/api/v2/torrents/createCategory",
                {"category": QB_SUBSCRIPTION_CATEGORY},
                accept_status=(409,),
            )
            if status == 409:
                categories, _response = self._json("/api/v2/torrents/categories", headers=self._qb_headers())
                if not isinstance(categories, dict) or QB_SUBSCRIPTION_CATEGORY not in categories:
                    raise AppError("qBittorrent 创建 AV订阅 分类时发生冲突，但分类仍不存在。")
        self._subscription_category_ready = True

    def add_task_tags(self, hashes, tags):
        hashes = sorted({str(value).strip().lower() for value in hashes if str(value).strip()})
        tags = sorted({str(value).strip() for value in tags if str(value).strip()})
        if not hashes or not tags:
            return
        self._qb_login()
        self._qb_form_post(
            "/api/v2/torrents/addTags",
            {"hashes": "|".join(hashes), "tags": ",".join(tags)},
        )

    def set_task_category(self, hashes, category=QB_SUBSCRIPTION_CATEGORY):
        hashes = sorted({str(value).strip().lower() for value in hashes if str(value).strip()})
        if not hashes:
            return
        self.ensure_subscription_category()
        self._qb_form_post(
            "/api/v2/torrents/setCategory",
            {"hashes": "|".join(hashes), "category": category},
        )

    def configure_video_only_download(self, info_hash):
        """Keep a newly added torrent paused until only its video files are selected."""
        files = []
        for attempt in range(40):
            check_requested_stop()
            try:
                files = self.list_task_files(info_hash)
            except AppError as error:
                if not any(status in str(error) for status in ("HTTP 404", "HTTP 409")) or attempt == 39:
                    raise
            if files:
                break
            if attempt < 39:
                time.sleep(0.25)
        if not files:
            raise AppError("qBittorrent 尚未返回种子文件清单，无法安全设置为仅下载视频。")

        video_ids = []
        other_ids = []
        for position, item in enumerate(files):
            if not isinstance(item, dict):
                raise AppError("qBittorrent 返回的种子文件清单格式无效。")
            try:
                file_id = int(item.get("index", position))
            except (TypeError, ValueError) as error:
                raise AppError("qBittorrent 返回了无效的种子文件编号。") from error
            if file_id < 0:
                raise AppError("qBittorrent 返回了无效的种子文件编号。")
            name = str(item.get("name") or item.get("path") or "")
            extension = Path(name).suffix.casefold()
            if extension in VIDEO_EXTENSIONS and extension != ".strm":
                video_ids.append(file_id)
            else:
                other_ids.append(file_id)
        if not video_ids:
            raise AppError("该种子没有可识别的视频文件，已阻止下载。")

        if other_ids:
            self._qb_form_post(
                "/api/v2/torrents/filePrio",
                {"hash": info_hash, "id": "|".join(map(str, other_ids)), "priority": 0},
            )
        check_requested_stop()
        try:
            self._qb_form_post("/api/v2/torrents/start", {"hashes": info_hash})
        except AppError as error:
            if "HTTP 404" not in str(error):
                raise
            self._qb_form_post("/api/v2/torrents/resume", {"hashes": info_hash})
        self._progress(
            f"qBittorrent 已设置仅下载视频文件：保留 {len(video_ids)} 个视频文件，跳过 {len(other_ids)} 个其他文件。",
            "downloader_video_only_configured",
        )

    def _finish_new_qb_add(self, info_hash):
        try:
            self.configure_video_only_download(info_hash)
        except Exception as error:
            # A new task is still paused here. Remove only the task entry, never its data.
            cleanup_error = ""
            try:
                self.remove(info_hash, delete_data=False)
            except Exception as cleanup:
                cleanup_error = f"；清理失败，任务仍留在 qBittorrent 中，请保持暂停（{cleanup}）"
            raise AppError(
                f"无法将新种子设置为仅下载视频，已阻止其继续下载：{error}{cleanup_error}"
            ) from error
        return info_hash

    def add(self, torrent_data, title, download_dir):
        info_hash = torrent_info_hash(torrent_data)
        local_download_dir = download_dir
        download_dir = self._to_downloader_path(download_dir)
        self._qb_login()
        self.ensure_subscription_category()
        boundary = "----AVSubscribe" + uuid.uuid4().hex
        fields = [
            ("savepath", download_dir.encode()), ("paused", b"true"), ("stopped", b"true"),
            ("autoTMM", b"false"),
            ("contentLayout", b"Original"), ("rename", title.encode("utf-8")),
            ("tags", QB_SUBSCRIPTION_TAG.encode("utf-8")),
            ("category", QB_SUBSCRIPTION_CATEGORY.encode("utf-8")),
        ]
        body = bytearray()
        for name, value in fields:
            body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode())
            body.extend(value + b"\r\n")
        body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"torrents\"; filename=\"release.torrent\"\r\nContent-Type: application/x-bittorrent\r\n\r\n".encode())
        body.extend(torrent_data + f"\r\n--{boundary}--\r\n".encode())
        response, started = self._request("/api/v2/torrents/add", bytes(body), headers=self._qb_headers(), method="POST", content_type=f"multipart/form-data; boundary={boundary}", accept_status=(409,))
        raw = response.read(1024)
        log_http_json("qBittorrent", "/api/v2/torrents/add", response.status, raw, elapsed=time.perf_counter() - started,
                      request_payload={name: value.decode("utf-8") for name, value in fields},
                      secrets=(self.config.get("password"), *self.cookies.values()), code=normalize_code(title))
        message = raw.decode("utf-8", errors="replace").strip()
        if response.status == 409:
            existing = self.list_tasks([info_hash]).get(info_hash)
            if existing:
                return self._track_existing_qb_task(info_hash, existing, local_download_dir)
            detail = " ".join(message.split())[:300]
            suffix = f"：{detail}" if detail else "，且下载器任务列表中没有对应种子。"
            raise AppError("qBittorrent 添加任务冲突 (HTTP 409)" + suffix)
        if message and message != "Ok.":
            try:
                result = json.loads(message)
            except json.JSONDecodeError:
                result = None
            if isinstance(result, dict) and all(key in result for key in ("success_count", "failure_count")):
                try:
                    success_count = int(result["success_count"])
                    failure_count = int(result["failure_count"])
                    pending_count = int(result.get("pending_count", 0))
                except (TypeError, ValueError):
                    success_count = failure_count = pending_count = -1
                added_ids = result.get("added_torrent_ids", [])
                if success_count > 0 and failure_count == 0 and pending_count >= 0 and isinstance(added_ids, list) and info_hash in {str(item).lower() for item in added_ids}:
                    return self._finish_new_qb_add(info_hash)
                if failure_count > 0 or success_count < 0 or pending_count < 0:
                    raise AppError("qBittorrent 添加任务失败：" + message)
            existing = self.list_tasks([info_hash]).get(info_hash)
            if existing:
                return self._track_existing_qb_task(info_hash, existing, local_download_dir)
            raise AppError("qBittorrent 添加任务失败：" + message)
        return self._finish_new_qb_add(info_hash)

    @staticmethod
    def _duplicate_task_message(title, task):
        path = task.get("content_path") or task.get("save_path") or "未知"
        state = task.get("state", "未知")
        return f"qBittorrent 已存在相同种子：{title}；状态 {state}；保存位置 {path}。按设置仅记录警告，不重复添加，也不自动硬链接。"

    def _track_existing_qb_task(self, info_hash, task, download_dir=""):
        state = str(task.get("state", ""))
        content_path = str(task.get("content_path", ""))
        missing_data = state == "missingFiles" or (bool(content_path) and not Path(content_path).exists())
        wrong_directory = False
        task_save_path = str(task.get("save_path", ""))
        desired_save_path = self._to_downloader_path(download_dir) if download_dir else ""
        task_path = content_path or task_save_path
        if desired_save_path and task_save_path:
            try:
                wrong_directory = posixpath.normpath(self._to_downloader_path(task_save_path)) != posixpath.normpath(desired_save_path)
            except (OSError, ValueError):
                wrong_directory = True
        if missing_data or wrong_directory:
            if state.startswith("paused"):
                task["recheck_skipped_paused"] = True
                reason = "任务数据缺失" if missing_data else "保存位置不在订阅目录"
                self._progress(
                    f"qBittorrent {reason}，但任务处于暂停状态；为保留暂停设置，未自动校验或启动：{task_path or info_hash}。",
                    "duplicate_task_paused_missing",
                )
            else:
                location = self.recheck(info_hash, download_dir)
                task["recheck_requested"] = True
                task["recheck_location"] = location
                reason = "任务数据缺失" if missing_data else "已有种子的保存位置与订阅目录不同"
                self._progress(
                    f"qBittorrent {reason}，已将保存目录切换到订阅目录并触发强制校验：{task_path or info_hash}。",
                    "duplicate_task_recheck",
                )
        return {
            "hash": info_hash, "owned": False, "existing_task": task,
            "recheck_requested": bool(task.get("recheck_requested")),
            "recheck_skipped_paused": bool(task.get("recheck_skipped_paused")),
            "recheck_location": task.get("recheck_location", ""),
        }

    def set_location(self, info_hash, download_dir):
        self._qb_login()
        location = self._to_downloader_path(download_dir)
        payload = urllib.parse.urlencode({"hashes": str(info_hash).lower(), "location": location}).encode()
        self._request(
            "/api/v2/torrents/setLocation", payload, headers=self._qb_headers(),
            method="POST", content_type="application/x-www-form-urlencoded",
        )
        return location

    def recheck(self, info_hash, download_dir=""):
        if self.config.get("type") != "qbittorrent":
            raise AppError("当前下载器不支持对已有任务执行强制校验。")
        if download_dir:
            location = self.set_location(info_hash, download_dir)
            self._progress(f"已将已有种子的保存目录切换为下载器路径：{location}。", "downloader_location_changed")
        else:
            self._qb_login()
            location = ""
        payload = urllib.parse.urlencode({"hashes": str(info_hash).lower()}).encode()
        self._request(
            "/api/v2/torrents/recheck", payload, headers=self._qb_headers(),
            method="POST", content_type="application/x-www-form-urlencoded",
        )
        return location

    def list_tasks(self, hashes=None, *, category=None, status_filter=None):
        self._qb_login()
        path = "/api/v2/torrents/info"
        hashes = sorted({str(value).strip().lower() for value in (hashes or ()) if str(value).strip()})
        filters = {}
        if hashes:
            filters["hashes"] = "|".join(hashes)
        if category is not None:
            filters["category"] = category
        if status_filter is not None:
            filters["filter"] = status_filter
        if filters:
            path += "?" + urllib.parse.urlencode(filters)
        self._progress(f"正在请求 qBittorrent 任务接口（{len(hashes)} 个指定哈希）。", "downloader_query_started")
        data, _ = self._json(path, headers=self._qb_headers())
        self._progress(f"qBittorrent 返回 {len(data)} 个任务。", "downloader_query_completed")
        validation_states = {"checkingDL", "checkingUP", "checkingResumeData", "moving", "allocating"}
        tasks = {str(item.get("hash", "")).lower(): {
            "name": item.get("name", ""), "progress": float(item.get("progress", 0)),
            "download_speed": item.get("dlspeed", 0),
            "tags": item.get("tags") or "",
            "category": item.get("category") or "",
            "complete": item.get("state") not in validation_states and (
                float(item.get("progress", 0)) >= 0.999999
                or item.get("state") in ("uploading", "stalledUP", "queuedUP", "pausedUP")
            ),
            "state": item.get("state", "unknown"), "save_path": self._to_local_path(item.get("save_path", "")),
            "content_path": self._to_local_path(item.get("content_path", "")),
            "failed": item.get("state") in ("error", "missingFiles"),
            "error": "下载器报告任务错误。" if item.get("state") in ("error", "missingFiles") else "",
        } for item in data if item.get("hash")}
        return DownloadTaskSnapshot(tasks, data) if check_context() is not None else tasks

    def list_task_files(self, info_hash):
        if self.config.get("type") != "qbittorrent":
            raise AppError("补全 M-Team ID 目前需要使用 qBittorrent。")
        if not self.cookies:
            self._qb_login()
        data, _ = self._json(
            "/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": str(info_hash).lower()}),
            headers=self._qb_headers(),
        )
        if not isinstance(data, list):
            raise AppError("qBittorrent 返回的种子文件列表格式无效。")
        return data

    def task_mteam_metadata(self, info_hash):
        if self.config.get("type") != "qbittorrent":
            raise AppError("补全 M-Team ID 目前需要使用 qBittorrent。")
        if not self.cookies:
            self._qb_login()
        query = urllib.parse.urlencode({"hash": str(info_hash).lower()})
        properties, _ = self._json("/api/v2/torrents/properties?" + query, headers=self._qb_headers())
        trackers, _ = self._json("/api/v2/torrents/trackers?" + query, headers=self._qb_headers())
        return properties, trackers

    def remove(self, info_hash, delete_data=True):
        self._qb_login()
        self._request("/api/v2/torrents/delete", urllib.parse.urlencode({"hashes": info_hash, "deleteFiles": str(bool(delete_data)).lower()}).encode(), headers=self._qb_headers(), method="POST", content_type="application/x-www-form-urlencoded")


def strip_legacy_ltx_suffix(value):
    return re.sub(r"(?:^|\s+)ltx\s*$", "", str(value or "").strip(), flags=re.IGNORECASE).strip()


def validate_subscription(payload, current=None):
    performer = str(payload.get("performer", current.get("performer", "") if current else "")).strip()
    keywords = strip_legacy_ltx_suffix(payload.get("keywords", current.get("keywords", "") if current else ""))
    if "search_keywords" in payload:
        raw_search_keywords = payload.get("search_keywords")
        if not isinstance(raw_search_keywords, list) or len(raw_search_keywords) > 30:
            raise AppError("搜索关键字最多可添加 30 组。")
        search_keywords = []
        for value in raw_search_keywords:
            if not isinstance(value, str):
                raise AppError("搜索关键字格式无效。")
            value = strip_legacy_ltx_suffix(value)
            if len(value) > 200:
                raise AppError("每组搜索关键字不能超过 200 个字符。")
            if value and value not in search_keywords:
                search_keywords.append(value)
    elif "search_keyword" in payload:
        value = strip_legacy_ltx_suffix(payload.get("search_keyword") or "")
        search_keywords = [value] if value else []
    elif current and current.get("search_keywords"):
        search_keywords = [strip_legacy_ltx_suffix(value) for value in current["search_keywords"]]
        search_keywords = [value for value in search_keywords if value]
    elif current and current.get("search_keyword"):
        value = strip_legacy_ltx_suffix(current["search_keyword"])
        search_keywords = [value] if value else []
    else:
        search_keywords = [" ".join(value for value in (performer, keywords) if value).strip()]
    download_dir = str(payload.get("download_dir", current.get("download_dir", "") if current else "")).strip()
    raw_blacklist = payload.get("blacklist", current.get("blacklist", []) if current else [])
    if not performer or len(performer) > 120:
        raise AppError("请填写女优名字（最多 120 个字符）。")
    if not search_keywords:
        search_keywords = [performer]
    if len(search_keywords) > 30 or any(len(keyword) > 200 for keyword in search_keywords):
        raise AppError("搜索关键字最多可添加 30 组，每组不超过 200 个字符。")
    if not isinstance(raw_blacklist, list) or len(raw_blacklist) > 200:
        raise AppError("番号黑名单最多可添加 200 个番号。")
    blacklist = []
    for value in raw_blacklist:
        code = normalize_code(value)
        if not code:
            raise AppError(f"黑名单番号格式无效：{value}")
        if code not in blacklist:
            blacklist.append(code)
    if not download_dir.startswith("/"):
        raise AppError("下载目录必须填写飞牛上的绝对路径。")
    download_dir = posixpath.normpath(download_dir)
    if download_dir == "/":
        raise AppError("下载目录不能是文件系统根目录。")
    return {"performer": performer, "keywords": keywords, "search_keywords": search_keywords, "search_keyword": search_keywords[0], "blacklist": blacklist, "download_dir": download_dir,
            "wash_enabled": bool(payload.get("wash_enabled", current.get("wash_enabled", True) if current else True)),
            "skip_new_downloads": bool(payload.get("skip_new_downloads", (current or {}).get("skip_new_downloads", False))),
            "uncensored_only": bool(payload.get("uncensored_only", (current or {}).get("uncensored_only", True))),
            "only_4k": bool(payload.get("only_4k", (current or {}).get("only_4k", False))),
            "exclude_non_chinese": bool(payload.get("exclude_non_chinese", (current or {}).get("exclude_non_chinese", True)))}


def subscription_search_keyword(subscription):
    search_keywords = subscription_search_keywords(subscription)
    return "，".join(search_keywords)


def subscription_search_keywords(subscription):
    values = subscription.get("search_keywords")
    if isinstance(values, list):
        keywords = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
        if keywords:
            normalized = [strip_legacy_ltx_suffix(value) for value in keywords]
            normalized = [value for value in normalized if value]
            if normalized:
                return normalized
    search_keyword = strip_legacy_ltx_suffix(subscription.get("search_keyword", ""))
    if search_keyword:
        return [search_keyword]
    performer = str(subscription.get("performer", "") or "").strip()
    legacy_keyword = strip_legacy_ltx_suffix(subscription.get("keywords", ""))
    return [" ".join(value for value in (performer, legacy_keyword) if value)]


def list_subscriptions():
    return read_json(SUBSCRIPTIONS_FILE, [])


def subscriptions_with_video_counts():
    subscriptions = ordered_subscriptions()
    with closing(connect_video_database()) as connection:
        counts = dict(connection.execute(
            "SELECT subscription_id, COUNT(*) FROM local_video_files GROUP BY subscription_id"
        ).fetchall())
        names, profiles = subscription_actress_index(connection) if subscriptions else ({}, {})
    now = time.time()
    result = []
    for item in subscriptions:
        matches = names.get(showcase_name_key(item["performer"]), ())
        source = next(iter(matches)) if len(matches) == 1 else None
        chinese, profile, checked_at = profiles.get(source, ("", "", 0))
        result.append({
            **item, "video_count": counts.get(item["id"], 0),
            "actress_profile": {
                "chinese_name": chinese, "profile": json.loads(profile) if profile else None,
                "profile_pending": len(matches) < 2 and actress_profile_due(profile, checked_at, now),
            },
        })
    return result


def ordered_subscriptions():
    subscriptions = list_subscriptions()
    saved_order = read_json(SUBSCRIPTION_ORDER_FILE, [], allow_types=(list,))
    positions = {identifier: index for index, identifier in enumerate(saved_order) if isinstance(identifier, str)}
    return sorted(subscriptions, key=lambda item: (positions.get(item.get("id"), len(positions)),))


def save_subscription_order(payload):
    order = payload.get("order") if isinstance(payload, dict) else None
    subscriptions = list_subscriptions()
    current_ids = [item.get("id") for item in subscriptions]
    if (not isinstance(order, list) or len(order) != len(current_ids)
            or any(not isinstance(identifier, str) for identifier in order)
            or len(set(order)) != len(order) or set(order) != set(current_ids)):
        raise AppError("订阅排序数据无效，请刷新后重试。")
    with file_lock():
        # Recheck while holding the subscription lock so a concurrent create/delete
        # cannot persist an incomplete ordering.
        current_ids = [item.get("id") for item in list_subscriptions()]
        if set(order) != set(current_ids) or len(order) != len(current_ids):
            raise AppError("订阅列表已变化，请刷新后重试。")
        write_json(SUBSCRIPTION_ORDER_FILE, order)
    return subscriptions_with_video_counts()


def save_subscriptions(subscriptions):
    write_json(SUBSCRIPTIONS_FILE, subscriptions)


def ensure_subscription_download_dir(download_dir):
    path = Path(download_dir)
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise OSError("目标路径不是目录")
    except OSError as error:
        raise AppError(f"无法创建订阅下载目录 {download_dir}：{error}") from error
    return path


def create_subscription(payload):
    item = validate_subscription(payload)
    ensure_subscription_download_dir(item["download_dir"])
    item.update({"id": uuid.uuid4().hex, "created_at": now_iso()})
    with file_lock():
        subscriptions = list_subscriptions()
        subscriptions.append(item)
        save_subscriptions(subscriptions)
    return item


def update_subscription(subscription_id, payload):
    with file_lock():
        subscriptions = list_subscriptions()
        for index, item in enumerate(subscriptions):
            if item["id"] == subscription_id:
                updated = validate_subscription(payload, item)
                ensure_subscription_download_dir(updated["download_dir"])
                subscriptions[index] = {**item, **updated}
                save_subscriptions(subscriptions)
                return subscriptions[index]
    raise AppError("订阅不存在。")


def delete_subscription(subscription_id):
    with file_lock():
        subscriptions = list_subscriptions()
        retained = [item for item in subscriptions if item.get("id") != subscription_id]
        if len(retained) == len(subscriptions):
            raise AppError("订阅不存在。")
        save_subscriptions(retained)
        records = read_json(RECORDS_FILE, {})
        records.pop(subscription_id, None)
        write_json(RECORDS_FILE, records)
        delete_video_database_subscription(subscription_id)
    return {"ok": True}


def queue_scan(trigger="manual", subscription_id="", refresh_existing_info=False):
    subscriptions = list_subscriptions()
    subscription = next((item for item in subscriptions if item.get("id") == subscription_id), None) if subscription_id else None
    if subscription_id and subscription is None:
        raise AppError("订阅不存在。")
    with file_lock():
        requests = read_scan_requests()
        assigned_ids = assign_check_queue_ids(requests)
        refresh_existing_info = bool(refresh_existing_info)
        existing = next((item for item in requests if is_check_request(item)
                         and item.get("trigger", "manual") == trigger
                         and item.get("subscription_id", "") == subscription_id
                         and bool(item.get("refresh_existing_info")) == refresh_existing_info), None)
        if existing:
            if assigned_ids:
                write_json(REQUEST_FILE, requests)
            return {"state": "queued", "queue_id": existing["queue_id"], "message": "相同的检查任务已在队列中。"}
        if len(requests) >= 100:
            raise AppError("检查队列已满，请稍后重试。")
        request = {"queue_id": uuid.uuid4().hex, "trigger": trigger, "subscription_id": subscription_id,
                   "refresh_existing_info": refresh_existing_info, "created_at": now_iso()}
        requests.append(request)
        write_json(REQUEST_FILE, requests)
        status = read_json(STATUS_FILE, {})
        if status.get("state") == "idle" or not status:
            status = {"state": "queued", "message": "等待后台检查。", "started_at": "", "completed_at": "", "results": []}
            write_json(STATUS_FILE, status)
        log_event("检查任务已加入队列。", event="queued", subscription=subscription.get("performer", "") if subscription else "")
    return {"state": "queued", "queue_id": request["queue_id"], "message": "检查任务已加入队列。"}


def queue_mteam_id_backfill(subscription_id):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    with file_lock():
        with file_lock(BACKFILL_STATUS_LOCK_FILE):
            statuses = read_mteam_id_backfill_statuses()
        current = statuses.get(subscription_id, {})
        if current.get("subscription_id") == subscription_id and current.get("state") in ("queued", "running"):
            return {"state": current["state"], "job_id": current.get("job_id", ""), "message": current.get("message", "M-Team ID 补全任务正在执行。")}
        requests = read_scan_requests()
        existing = next((item for item in requests if item.get("action") == "mteam_id_backfill" and item.get("subscription_id") == subscription_id), None)
        if existing:
            return {"state": "queued", "job_id": existing.get("job_id", ""), "message": "M-Team ID 补全任务已在队列中。"}
        if len(requests) >= 100:
            raise AppError("后台任务队列已满，请稍后重试。")
        request = {"action": "mteam_id_backfill", "job_id": uuid.uuid4().hex, "subscription_id": subscription_id, "created_at": now_iso()}
        requests.append(request)
        write_json(REQUEST_FILE, requests)
        with file_lock(BACKFILL_STATUS_LOCK_FILE):
            statuses = read_mteam_id_backfill_statuses()
            statuses[subscription_id] = {
                "job_id": request["job_id"], "subscription_id": subscription_id, "performer": subscription["performer"],
                "state": "queued", "phase": "queued", "completed": 0, "total": 0,
                "message": "补全任务已排队，等待后台处理。", "queued_at": request["created_at"],
            }
            write_json(BACKFILL_STATUS_FILE, statuses)
        log_event("M-Team ID 补全已加入后台队列。", event="queued", subscription=subscription["performer"])
    return {"state": "queued", "job_id": request["job_id"], "message": "M-Team ID 补全已加入后台队列。"}


def get_mteam_id_backfill_status(subscription_id):
    current = read_mteam_id_backfill_statuses().get(subscription_id)
    if current:
        cooldown = read_json(MTEAM_LIMIT_FILE, {})
        if current.get("state") == "running" and cooldown.get("limited_performer") == current.get("performer") and float(cooldown.get("retry_at", 0) or 0) > time.time():
            return {**current, "phase": "waiting_retry", "retry_at": cooldown["retry_at"], "message": "M-Team 限流冷却中，恢复后会继续当前补全任务。"}
        return current
    queued = next((item for item in read_scan_requests() if item.get("action") == "mteam_id_backfill" and item.get("subscription_id") == subscription_id), None)
    if queued:
        subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), {})
        return {"job_id": queued.get("job_id", ""), "subscription_id": subscription_id, "performer": subscription.get("performer", ""), "state": "queued", "phase": "queued", "completed": 0, "total": 0, "message": "补全任务已排队，等待后台处理。"}
    return {"state": "idle", "subscription_id": subscription_id}


def read_mteam_id_backfill_statuses():
    value = read_json(BACKFILL_STATUS_FILE, {})
    if not isinstance(value, dict):
        return {}
    if isinstance(value.get("jobs"), dict):
        return value["jobs"]
    if value.get("subscription_id"):
        return {value["subscription_id"]: value}
    return value


def write_mteam_id_backfill_status(status):
    with file_lock(BACKFILL_STATUS_LOCK_FILE):
        statuses = read_mteam_id_backfill_statuses()
        statuses[status["subscription_id"]] = status
        write_json(BACKFILL_STATUS_FILE, statuses)


def read_scan_requests():
    value = read_json(REQUEST_FILE, [], allow_types=(dict,))
    if isinstance(value, dict):
        return [value]
    if not all(isinstance(item, dict) for item in value):
        backup = backup_invalid_state_file(REQUEST_FILE)
        raise AppError(f"检查队列格式不正确，原文件已保留{f'，备份为 {backup.name}' if backup else ''}。")
    return value


def is_check_request(request):
    return request.get("action") not in ("mteam_id_backfill", "repair_data")


def assign_check_queue_ids(requests):
    changed = False
    for request in requests:
        if is_check_request(request) and not request.get("queue_id"):
            request["queue_id"] = uuid.uuid4().hex
            changed = True
    return changed


def has_queued_scans():
    return any(is_check_request(item) for item in read_scan_requests())


def save_scan_requests(requests):
    if requests:
        write_json(REQUEST_FILE, requests)
    else:
        REQUEST_FILE.unlink(missing_ok=True)


def pop_scan_request():
    with file_lock():
        requests = read_scan_requests()
        request = requests.pop(0) if requests else {}
        save_scan_requests(requests)
        return request


def get_status():
    status = read_json(STATUS_FILE, {"state": "idle", "message": "尚未检查。", "results": [], "last_scan_at": ""})
    status["stop_requested"] = status.get("state") in ("running", "waiting_retry") and check_stop_requested(status.get("run_id", ""))
    requests = read_scan_requests()
    status["queued_count"] = sum(is_check_request(item) for item in requests)
    repair_ids = {item.get("job_id") for item in requests if item.get("action") == "repair_data"}
    repair_jobs = read_repair_jobs() if repair_ids else {}
    status["task_queue_count"] = status["queued_count"] + sum(
        repair_jobs.get(identifier, {}).get("state") == "queued" for identifier in repair_ids
    )
    if status.get("state") == "queued" and not status["queued_count"]:
        # Only project the empty state. The worker owns the persisted check status.
        status.update(state="idle", message="没有待执行的检查任务。")
    if status.get("state") == "waiting_retry" and status.get("retry_at"):
        status["retry_in"] = max(0, int(float(status["retry_at"]) - time.time() + 0.999))
    try:
        settings = get_settings()
        status["auto_scan"] = bool(settings.get("auto_scan", True))
        status["poll_interval_minutes"] = int(settings.get("poll_interval_minutes", 60))
        status["scan_schedule"] = settings["scan_schedule"]
        status["next_scan_at"] = 0
        if status["auto_scan"]:
            if active_fixed_schedule(settings):
                schedule = read_scan_schedule_state()
                if DISABLED_FILE.exists():
                    schedule.pop("scheduler_started_at", None)
                now = time.time()
                due = due_fixed_scan_slot(settings, schedule, now)
                next_scan = due or fixed_scan_slot(settings, max(now, schedule.get("last_fixed_slot_at", 0)), forward=True)
                status.update(next_scan_at=next_scan, fixed_scan_pending=bool(due),
                              next_scan_local=datetime.datetime.fromtimestamp(next_scan).strftime("%m/%d %H:%M"))
            else:
                last_run = scheduler_last_run()
                if last_run:
                    status["next_scan_at"] = last_run + status["poll_interval_minutes"] * 60
    except (AppError, TypeError, ValueError, OverflowError, OSError):
        status["auto_scan"] = True
        status["next_scan_at"] = 0
    return status


def downloader_state_label(state):
    return {
        "error": "错误",
        "missingFiles": "文件缺失",
        "uploading": "做种中",
        "pausedUP": "做种已暂停",
        "queuedUP": "等待做种",
        "stalledUP": "等待上传",
        "checkingUP": "正在校验上传数据",
        "forcedUP": "强制做种中",
        "allocating": "正在分配磁盘空间",
        "downloading": "下载中",
        "metaDL": "正在获取种子信息",
        "pausedDL": "下载已暂停",
        "queuedDL": "等待下载",
        "stalledDL": "等待连接或做种",
        "checkingDL": "正在校验下载数据",
        "forcedDL": "强制下载中",
        "checkingResumeData": "正在校验恢复数据",
        "moving": "正在移动文件",
        "unknown": "状态未知",
    }.get(str(state), "其他状态")


def get_activity():
    config = get_settings()["downloader"]
    if not config.get("url"):
        return []
    try:
        tasks = Downloader(config).list_tasks(category=QB_SUBSCRIPTION_CATEGORY, status_filter="downloading")
    except AppError as error:
        return [{"subscription": "下载器", "code": "", "title": "", "state": "failed", "progress": 0, "message": f"无法读取下载器任务：{error}", "updated_at": ""}]

    subscriptions = {item["id"]: item for item in list_subscriptions()}
    subscriptions_by_path = {}
    for subscription in subscriptions.values():
        directory = subscription.get("download_dir", "")
        if directory.startswith("/"):
            subscriptions_by_path.setdefault(posixpath.normpath(directory), []).append(subscription)
    records = read_json(RECORDS_FILE, {})
    associations = {}
    for subscription_id, entries in records.items():
        subscription = subscriptions.get(subscription_id)
        if not subscription:
            continue
        for code, item in entries.items():
            for key in ("current", "pending"):
                release = item.get(key)
                info_hash = str(release.get("hash", "")).lower() if release else ""
                if info_hash:
                    association = {
                        "subscription_id": subscription_id,
                        "subscription": subscription.get("performer", "其他"),
                        "code": code,
                        "pending": key == "pending",
                        "rank": release.get("rank", [0, 0, 0]),
                        "mteam_id": str(release.get("id") or (item.get("mteam_metadata") or {}).get("id", "")),
                    }
                    existing = associations.get(info_hash)
                    if existing is None or (association["pending"] and not existing["pending"]):
                        associations[info_hash] = association

    output = []
    for info_hash, task in tasks.items():
        tags = (task.get("tags") or "").split(",")
        if QB_SUBSCRIPTION_TAG not in {tag.strip() for tag in tags}:
            continue
        if task.get("complete") or task.get("failed"):
            continue
        associated = associations.get(info_hash.lower(), {})
        code = associated.get("code") or normalize_code(task.get("name", ""))
        if not code:
            continue
        save_path = task.get("save_path") or ""
        if not associated and save_path.startswith("/"):
            # list_tasks() has already mapped the download path into the app's filesystem.
            directory = posixpath.normpath(save_path)
            owners = subscriptions_by_path.get(directory, [])
            if posixpath.basename(directory) == code:
                owners = owners + subscriptions_by_path.get(posixpath.dirname(directory), [])
            if len(owners) == 1:
                associated = {"subscription_id": owners[0]["id"], "subscription": owners[0]["performer"]}
        state = "upgrading" if associated.get("pending") else "downloading"
        task_state = str(task.get("state", "unknown"))
        message = f"qBittorrent：{downloader_state_label(task_state)}"
        output.append({
            "subscription_id": associated.get("subscription_id", ""),
            "subscription": associated.get("subscription", "未关联订阅"),
            "code": code,
            "mteam_id": associated.get("mteam_id", ""),
            "title": task.get("name", ""),
            "state": state,
            "progress": round(float(task.get("progress", 0)) * 100, 1),
            "download_speed": task.get("download_speed", 0),
            "message": message,
            "rank": associated.get("rank", [0, 0, 0]),
            "updated_at": "",
            "pending": associated.get("pending", False),
            "hash": info_hash,
        })
    return output[:200]


def get_recent_videos():
    """Return the most recently modified indexed video files and their poster URLs."""
    subscriptions = {item["id"]: item for item in list_subscriptions()}
    if not subscriptions:
        return []
    connection = connect_video_database()
    try:
        candidates = connection.execute(
            """SELECT f.subscription_id, f.code, f.path, f.size, f.mtime_ns, v.rank_title
               FROM local_video_files AS f
               JOIN local_videos AS v USING (subscription_id, code)
               ORDER BY f.mtime_ns DESC
               LIMIT 200"""
        ).fetchall()
        result = []
        for subscription_id, code, file_path, size, mtime_ns, rank_title in candidates:
            subscription = subscriptions.get(subscription_id)
            if not subscription:
                continue
            path = indexed_video_path(file_path, size, mtime_ns)
            if path is None:
                continue
            title = str(rank_title or "")
            catalog = connection.execute(
                """SELECT catalog.title, catalog.title_zh
                   FROM local_video_covers AS artwork
                   JOIN dmm_screenshot_catalog AS catalog USING (dmm_code)
                   WHERE artwork.directory=? AND artwork.code=?""",
                (str(path.parent), code),
            ).fetchone()
            if catalog:
                title = str(catalog[1] or catalog[0] or title)
            item = {
                "subscription_id": subscription_id,
                "subscription": subscription.get("performer", "其他"),
                "code": code,
                "title": title,
                "poster_image": "",
                "cover_image": "",
                "video_path": file_path,
                "mtime_ns": int(mtime_ns),
            }
            attach_version_artwork(connection, item, path)
            result.append(item)
            if len(result) >= 12:
                break
        return result
    finally:
        connection.close()


def get_local_video_page(**filters):
    subscriptions = {item["id"]: item.get("performer", "") for item in list_subscriptions()}
    with closing(connect_video_database()) as connection:
        try:
            rows, total, years, next_cursor = video_library.query_page(connection, subscriptions, **filters)
        except ValueError as error:
            raise AppError(str(error)) from error
        videos = []
        for code, title, release_date, added_at, owner, path, size, mtime_ns, resolution, _, _ in rows:
            item = {"code": code, "title": numbered_title(code, video_library.clean_title(code, title) or code),
                    "subscription_id": owner, "subscription": subscriptions[owner], "video_path": path,
                    "release_date": release_date, "added_at": added_at,
                    "resolution": {2: "4k", 1: "1080p"}.get(resolution, "other")}
            video = indexed_video_path(path, size, mtime_ns)
            if video is not None:
                attach_version_artwork(connection, item, video)
            else:
                item["video_path"] = ""
            videos.append(item)
    result = {"videos": videos, "total": total, "next_cursor": next_cursor}
    if years is not None:
        result["filters"] = {"years": [year or "unknown" for year in years],
                             "subscriptions": [{"id": owner, "name": name} for owner, name in subscriptions.items()]}
    return result


def backfill_library_nfo_batch(limit=128):
    if not LOCAL_VIDEO_DATABASE.is_file():
        return 0
    with closing(connect_video_database()) as connection:
        rows = connection.execute(
            """SELECT subscription_id, code, path, size, mtime_ns FROM local_video_files
               WHERE nfo_date IS NULL ORDER BY subscription_id, code, path LIMIT ?""", (limit,),
        ).fetchall()
        directories, metadata_cache = {}, {}
        changes = []
        for owner, code, path, size, mtime_ns in rows:
            video = indexed_video_path(path, size, mtime_ns)
            metadata = read_video_metadata(video, directories, metadata_cache) if video else {}
            changes.append((metadata.get("title", ""), metadata.get("original_title", ""), metadata.get("release_date", ""),
                            owner, code, path, size, mtime_ns))
        if changes:
            with connection:
                connection.executemany(
                    """UPDATE local_video_files SET nfo_title=?, nfo_original_title=?, nfo_date=?
                       WHERE subscription_id=? AND code=? AND path=? AND size=? AND mtime_ns=? AND nfo_date IS NULL""", changes,
                )
        return len(rows)


@measure_stage("index")
def index_subscription_videos(subscription_id, videos, records, *, directory_entries=None):
    rows = []
    indexed_subscription = {}
    directory_entries = {} if directory_entries is None else directory_entries
    for code, items in sorted(videos.items()):
        record = records.get(code, {})
        mteam = record.get("mteam_metadata") or {}
        if not mteam:
            mteam = next((release for release in (record.get("pending"), record.get("current")) if release and release.get("rank") and not release.get("local_existing")), {})
        local_mteam = record.get("local_files") or {}
        file_rows = []
        for item in items:
            path = Path(item["path"])
            per_file = local_mteam.get(str(path)) or {}
            if not per_file and len(items) == 1:
                per_file = mteam
            file_rank = apply_mediainfo_rank(per_file.get("rank") or item["rank"], per_file.get("mediainfo", ""))
            local_metadata = item.get("metadata") or {}
            rank_source = "M-Team" if per_file.get("id") else ("NFO" if local_metadata else "文件名")
            rank_title = (per_file.get("title") or item["title"]) if per_file.get("id") else item["title"]
            has_local_subtitle = local_metadata.get("subtitle_available")
            if per_file.get("id") and has_local_subtitle and len(file_rank) > 1 and file_rank[1] == 0:
                file_rank[1] = 1
            subtitle_value = per_file.get("subtitle") or per_file.get("smallDescr") or per_file.get("small_descr") or ""
            subtitle = subtitle_display_text(subtitle_value, rank_title) if per_file.get("id") else ""
            try:
                stat = path.stat()
                if path.parent not in directory_entries:
                    try:
                        directory_entries[path.parent] = [
                            item for item in path.parent.iterdir()
                            if not item.is_symlink() and item.is_file() and (item.suffix.casefold() == ".nfo" or item.suffix.casefold() in SUBTITLE_EXTENSIONS)
                        ]
                    except OSError:
                        directory_entries[path.parent] = []
                sidecars = matching_video_sidecars(path, directory_entries[path.parent])
                file_row = {
                    "path": str(path), "name": path.name, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                    "hardlink_count": stat.st_nlink,
                    "mteam_id": str(per_file.get("id", "")),
                    "torrent_hash": str(per_file.get("torrent_hash", "") or "").strip().lower(),
                    "rank": file_rank,
                    "rank_source": rank_source, "rank_title": rank_title, "subtitle": subtitle,
                    "subtitle_raw": str(subtitle_value).strip() if per_file.get("id") else "",
                    "mediainfo": localize_mediainfo(per_file.get("mediainfo", "") or ""),
                    "mediainfo_checked": bool(per_file.get("mediainfo_checked", False)),
                    "cover_url": str(per_file.get("cover_url", "") or ""),
                    "cover_checked": bool(per_file.get("cover_checked", False)),
                    "library_dmm_code": str(per_file.get("dmm_code") or ""),
                    "nfo_title": local_metadata.get("title", ""),
                    "nfo_original_title": local_metadata.get("original_title", ""),
                    "nfo_date": local_metadata.get("release_date", ""),
                    "subtitle_paths": [str(sidecar) for sidecar in sidecars if sidecar.suffix.casefold() in SUBTITLE_EXTENSIONS],
                    "has_nfo": any(sidecar in (path.with_suffix(".nfo"), path.with_suffix(".NFO")) for sidecar in sidecars),
                }
                file_rows.append(file_row)
            except OSError:
                continue
        if not file_rows:
            continue
        local_best = max(file_rows, key=lambda item: local_wash_rank(item["rank"]))
        index_row = {
            "code": code, "count": len(file_rows), "files": file_rows,
            "title": next((str((item.get("metadata") or {}).get("title") or (item.get("metadata") or {}).get("original_title") or "").strip()
                           for item in items if (item.get("metadata") or {}).get("title") or (item.get("metadata") or {}).get("original_title")),
                          str(items[0].get("title") or "") if items else ""),
            "rank": list(local_best["rank"]), "rank_source": local_best["rank_source"], "rank_title": local_best["rank_title"],
            "updated_at": now_iso(),
        }
        indexed_subscription[code] = index_row
        rows.append(index_row)
    known_subscriptions = {item.get("id") for item in list_subscriptions()}
    sync_video_database(subscription_id, list(indexed_subscription.values()), known_subscriptions)
    return rows


def subtitle_display_text(subtitle, title):
    subtitle = str(subtitle or "").strip()
    title = str(title or "").strip()
    return subtitle if len(subtitle) >= 6 else (title or subtitle)


def registered_image_path(directory, filename, *stems):
    if any(filename == stem + extension for stem in stems for extension in cover_images.IMAGE_TYPES):
        return directory / filename
    return None


def cover_file_stat(path):
    if path is None or path.parent.is_symlink():
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= cover_images.MAX_BYTES else None


def indexed_video_path(path, size, mtime_ns):
    path = Path(path)
    try:
        signature = path.lstat()
    except OSError:
        return None
    if (not stat.S_ISREG(signature.st_mode) or path.parent.is_symlink()
            or (signature.st_size, signature.st_mtime_ns) != (size, mtime_ns)):
        return None
    return path


def local_media_directories(connection, subscription_id, code=None, *, video_path=""):
    sql = """SELECT code, path, size, mtime_ns FROM local_video_files
             WHERE subscription_id = ?"""
    params = (subscription_id,)
    if code is not None:
        sql += " AND code = ?"
        params += (code,)
    if video_path:
        sql += " AND path = ?"
        params += (video_path,)
    directories = {}
    for number, path, size, mtime_ns in connection.execute(sql + " ORDER BY path", params):
        parent = Path(path).parent
        if parent not in directories.setdefault(number, []) and indexed_video_path(path, size, mtime_ns):
            directories[number].append(parent)
    return directories


def local_fanart_path(directory, code, filename):
    # Read legacy files during migration, but write all new artwork with the Kodi name.
    return registered_image_path(
        directory, filename, "fanart", f"{code}-fanart", "fansrt", f"{code}-fansrt",
    )


def local_poster_path(directory, code, filename):
    return registered_image_path(directory, filename, "poster", f"{code}-poster")


def local_cover_records(connection, directories, code):
    for directory in directories:
        cover = connection.execute(
            "SELECT filename, dmm_code, poster_filename FROM local_video_covers WHERE directory=? AND code=?",
            (str(directory), code),
        ).fetchone()
        if cover:
            yield directory, cover


def indexed_cover_references(connection, subscription_ids):
    return {(Path(path).parent, code) for owner, code, path in connection.execute(
        "SELECT subscription_id, code, path FROM local_video_files"
    ) if owner in subscription_ids}


def clean_orphan_cover_index():
    subscriptions = read_json(SUBSCRIPTIONS_FILE, None, allow_types=(list,))
    if subscriptions is None or not LOCAL_VIDEO_DATABASE.is_file():
        return 0
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
           or not isinstance(item.get("download_dir"), str) for item in subscriptions):
        raise AppError("订阅记录格式不正确，无法判断封面是否仍被引用。")
    subscription_ids = {item["id"] for item in subscriptions}
    roots = {Path(item["download_dir"]) for item in subscriptions}
    if any(not root.is_absolute() for root in roots):
        return 0
    root_aliases = [(root, root.resolve()) for root in roots]
    connection = connect_video_database()
    try:
        refs = indexed_cover_references(connection, subscription_ids)
        candidates = []
        directories = {}
        for value, code in connection.execute("SELECT directory, code FROM local_video_covers"):
            if STOP_SCHEDULER or DISABLED_FILE.exists():
                return 0
            directory = Path(value)
            if (directory, code) in refs or not directory.is_absolute():
                continue
            if directory not in directories:
                try:
                    resolved = directory.resolve()
                    owners = [root for root, alias in root_aliases
                              if directory.is_relative_to(root) or resolved.is_relative_to(alias)]
                    codes = set()
                    if owners and all(root.is_dir() for root in owners):
                        try:
                            with os.scandir(directory) as entries:
                                for entry in entries:
                                    path = Path(entry.name)
                                    if path.suffix.casefold() == ".!qb":
                                        path = path.with_suffix("")
                                    if path.suffix.casefold() in VIDEO_EXTENSIONS:
                                        codes.add(normalize_code(path.stem))
                        except FileNotFoundError:
                            pass
                    elif owners:
                        codes = None
                    directories[directory] = codes
                except (OSError, RuntimeError, ValueError):
                    directories[directory] = None
            codes = directories[directory]
            # A video without a number in its filename may get one from its NFO or parent directory.
            if codes is not None and "" not in codes and code not in codes:
                candidates.append((value, code))
        if not candidates:
            return 0
        with file_lock(), connection:
            if (STOP_SCHEDULER or DISABLED_FILE.exists()
                    or read_json(SUBSCRIPTIONS_FILE, None, allow_types=(list,)) != subscriptions):
                return 0
            connection.execute("BEGIN IMMEDIATE")
            refs = indexed_cover_references(connection, subscription_ids)
            return connection.executemany(
                "DELETE FROM local_video_covers WHERE directory=? AND code=?",
                ((directory, code) for directory, code in candidates if (Path(directory), code) not in refs),
            ).rowcount
    finally:
        connection.close()


def local_screenshot_path(directory, code, position, filename):
    return registered_image_path(
        directory, filename, f"screenshot-{position}", f"{code}-screenshot-{position}", f"{code}-{position}",
    )


def local_screenshot_files(connection, directory, code):
    for position, filename in connection.execute(
        """SELECT position, filename FROM local_video_screenshots
           WHERE directory=? AND code=? AND filename <> '' ORDER BY position""",
        (str(directory), code),
    ):
        path = local_screenshot_path(directory, code, position, filename)
        stamp = cover_file_stat(path)
        if stamp:
            yield position, path, stamp


def library_card_artwork(connection, directory, code):
    for _directory, (cover, _dmm_code, poster) in local_cover_records(connection, (directory,), code):
        for kind, source in (("poster", local_poster_path(directory, code, poster)),
                             ("cover", local_fanart_path(directory, code, cover))):
            stamp = cover_file_stat(source)
            if stamp:
                yield kind, source, stamp, None
    screenshot = next(local_screenshot_files(connection, directory, code), None)
    if screenshot:
        position, source, stamp = screenshot
        yield "screenshot", source, stamp, position


def attach_version_artwork(connection, row, video):
    owner = urllib.parse.quote(row["subscription_id"], safe="")
    code = row["code"]
    prefix = f"/api/subscriptions/{owner}/videos/{urllib.parse.quote(code, safe='')}"
    file_query = urllib.parse.urlencode({"file": row["video_path"]})
    for number, (kind, source, stamp, position) in enumerate(library_card_artwork(connection, video.parent, code)):
        if number == 0:
            attach_library_thumbnail(row, kind, source, stamp)
        if kind == "screenshot":
            row["screenshot_thumbnail"] = f"{prefix}/screenshots/{position}?v={stamp.st_mtime_ns}&{file_query}"
        else:
            row[f"{kind}_image"] = f"{prefix}/{kind}-image?v={stamp.st_mtime_ns}&{file_query}"


def library_thumbnail_path(source, stamp):
    logical_key = hashlib.sha256(os.fsencode(source)).hexdigest()[:32]
    signature = (LIBRARY_THUMBNAIL_RECIPE, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_ino)
    version_key = hashlib.sha256(str(signature).encode("ascii")).hexdigest()[:32]
    return DATA_ROOT / "local-video-thumbnails" / logical_key[:2] / f"{logical_key}{version_key}.jpg"


def attach_library_thumbnail(row, kind, source, stamp):
    if stamp is not None:
        thumbnail = library_thumbnail_path(source, stamp)
        if cover_file_stat(thumbnail):
            row["thumbnail_image"] = f"/api/local-video-thumbnails/{thumbnail.name}"
            row["thumbnail_source"] = kind


def write_library_thumbnail(source, stamp, target):
    image = cover_images.card_thumbnail(cover_images.read_file(source), source.suffix)
    current = cover_file_stat(source)
    if not current or library_thumbnail_path(source, current) != target:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(image)
            output.close()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    # Retain only the current cache version of this source.
    for obsolete in target.parent.glob(f"{target.stem[:32]}*.jpg"):
        if obsolete != target and re.fullmatch(r"[0-9a-f]{64}\.jpg", obsolete.name):
            obsolete.unlink(missing_ok=True)


def backfill_library_thumbnails_batch(after=0, *, limit=32, max_new=6, time_budget=0.75):
    """Advance through indexed files in bounded, idle-only thumbnail batches."""
    if not LOCAL_VIDEO_DATABASE.is_file():
        return None
    deadline = time.monotonic() + time_budget
    with closing(connect_video_database()) as connection:
        rows = connection.execute(
            """SELECT rowid, code, path, size, mtime_ns FROM local_video_files
               WHERE rowid>? ORDER BY rowid LIMIT ?""", (after, limit + 1),
        ).fetchall()
        attempted = 0
        seen = set()
        for index, (rowid, code, name, size, mtime_ns) in enumerate(rows):
            if (index == limit or attempted >= max_new or (index and time.monotonic() >= deadline)
                    or STOP_SCHEDULER or DISABLED_FILE.exists()):
                return after
            after = rowid
            try:
                video = indexed_video_path(name, size, mtime_ns)
                if video is None or (video.parent, code) in seen:
                    continue
                seen.add((video.parent, code))
                artwork = next(library_card_artwork(connection, video.parent, code), None)
                if artwork:
                    _, source, stamp, _ = artwork
                    target = library_thumbnail_path(source, stamp)
                    if not cover_file_stat(target):
                        attempted += 1
                        write_library_thumbnail(source, stamp, target)
            except (OSError, SyntaxError, ValueError):
                # Bad or temporarily unavailable artwork can still use the usual fallbacks.
                continue
    return None


def iter_local_screenshot_addresses(connection, directories, subscription_id, code, *, video_path=""):
    prefix = f"/api/subscriptions/{urllib.parse.quote(subscription_id, safe='')}/videos/{urllib.parse.quote(code, safe='')}"
    file_query = "&" + urllib.parse.urlencode({"file": video_path}) if video_path else ""
    def address(position, path, stamp):
        return {"position": position, "url": f"{prefix}/screenshots/{position}?v={stamp.st_mtime_ns}{file_query}",
                "path": str(path)}
    if len(directories) == 1:
        for position, path, stamp in local_screenshot_files(connection, directories[0], code):
            yield address(position, path, stamp)
        return
    screenshots = {}
    for directory in directories:
        for position, path, stamp in local_screenshot_files(connection, directory, code):
            if position not in screenshots:
                screenshots[position] = address(position, path, stamp)
    for position in sorted(screenshots):
        yield screenshots[position]


def attach_local_cover_addresses(subscription_id, rows):
    if not rows:
        return
    connection = connect_video_database()
    try:
        directories = local_media_directories(connection, subscription_id)
        subscription_segment = urllib.parse.quote(subscription_id, safe="")
        for row in rows:
            code = row["code"]
            media_dirs = directories.get(code, ())
            prefix = f"/api/subscriptions/{subscription_segment}/videos/{urllib.parse.quote(code, safe='')}"
            sources = {}
            for directory, (cover, _dmm_code, poster) in local_cover_records(connection, media_dirs, code):
                if "cover_image" not in row:
                    path = local_fanart_path(directory, code, cover)
                    stamp = cover_file_stat(path)
                    if stamp:
                        row["cover_image"] = f"{prefix}/cover-image?v={stamp.st_mtime_ns}"
                        sources["cover"] = (path, stamp)
                if "poster_image" not in row:
                    path = local_poster_path(directory, code, poster)
                    stamp = cover_file_stat(path)
                    if stamp:
                        row["poster_image"] = f"{prefix}/poster-image?v={stamp.st_mtime_ns}"
                        sources["poster"] = (path, stamp)
                if "cover_image" in row and "poster_image" in row:
                    break
            preview = next(iter_local_screenshot_addresses(connection, media_dirs, subscription_id, code), None)
            row["has_screenshots"] = preview is not None
            if preview and not row.get("cover_image"):
                row["screenshot_thumbnail"] = preview["url"]
            if "poster" in sources:
                attach_library_thumbnail(row, "poster", *sources["poster"])
            elif "cover" in sources:
                attach_library_thumbnail(row, "cover", *sources["cover"])
            elif preview:
                path = Path(preview["path"])
                attach_library_thumbnail(row, "screenshot", path, cover_file_stat(path))
    finally:
        connection.close()


def get_local_cover_image(subscription_id, code, *, poster=False, video_path="", failures=None):
    connection = connect_video_database()
    try:
        directories = local_media_directories(connection, subscription_id, code, video_path=video_path).get(code, ())
        if not directories and failures is not None:
            failures.append("对应的视频文件未找到，或文件大小、修改时间与索引不一致。")
        for directory, (cover, _dmm_code, poster_filename) in local_cover_records(connection, directories, code):
            path = local_poster_path(directory, code, poster_filename) if poster else local_fanart_path(directory, code, cover)
            if path is None:
                if failures is not None and (poster_filename if poster else cover):
                    failures.append("图片索引中的文件名不受支持。")
                continue
            try:
                return cover_images.IMAGE_TYPES[path.suffix], cover_images.read_file(path)
            except (OSError, ValueError) as error:
                if failures is not None:
                    failures.append(artwork_read_failure_reason(error))
    finally:
        connection.close()
    return None


def artwork_read_failure_reason(error):
    if isinstance(error, FileNotFoundError):
        return "已登记的图片文件不存在。"
    if isinstance(error, PermissionError):
        return "应用没有权限读取图片文件。"
    if isinstance(error, ValueError):
        return str(error)
    return f"读取图片文件时发生系统错误（{error.errno}）。" if error.errno else "读取图片文件时发生系统错误。"


def get_subscription_cover_download(subscription_id, code, file_path):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    normalized = normalize_code(code)
    if normalized != code:
        raise AppError("番号格式无效。")
    if not isinstance(file_path, str) or "\x00" in file_path:
        raise AppError("视频路径格式无效。")
    target = Path(file_path)
    if not target.is_absolute() or target.suffix.casefold() not in VIDEO_EXTENSIONS:
        raise AppError("视频路径格式无效。")
    root = Path(subscription["download_dir"]).resolve()
    resolved = target.resolve()
    if not resolved.is_relative_to(root):
        raise AppError("视频路径不在当前订阅目录内。")
    with closing(connect_video_database()) as connection:
        indexed = connection.execute(
            "SELECT size, mtime_ns FROM local_video_files WHERE subscription_id=? AND code=? AND path=?",
            (subscription_id, code, str(target)),
        ).fetchone()
    if indexed is None or indexed_video_path(target, *indexed) is None:
        raise AppError("视频文件已变化，请刷新列表后重试。")
    files = (read_json(RECORDS_FILE, {}).get(subscription_id, {}).get(code, {}).get("local_files") or {})
    metadata = files.get(str(target)) or files.get(str(resolved)) or {}
    identifier = str(metadata.get("id", ""))
    if not re.fullmatch(r"[0-9]+", identifier):
        raise AppError("该视频没有已核对的 M-Team ID，无法下载封面。")
    cover_url = metadata.get("cover_url")
    if not metadata.get("cover_checked") or not isinstance(cover_url, str) or not cover_url:
        raise AppError("该视频暂时没有已缓存的 M-Team 封面。")
    try:
        identifier = metadata.get("cover_source_mteam_id") or identifier
        options = {"mteam_id": identifier} if cover_images.mteam_image_referer(cover_url, identifier) else {}
        extension, data = cover_images.fetch(cover_url, **options)
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise AppError("目前无法读取封面原图。") from error
    return cover_images.IMAGE_TYPES[extension], data, f"{code}-cover{extension}"


def get_local_screenshots(subscription_id, code, *, video_path=""):
    connection = connect_video_database()
    try:
        directories = local_media_directories(connection, subscription_id, code, video_path=video_path).get(code, ())
        return list(iter_local_screenshot_addresses(connection, directories, subscription_id, code, video_path=video_path))
    finally:
        connection.close()


def get_local_gallery(subscription_id, code, *, video_path=""):
    connection = connect_video_database()
    try:
        directories = local_media_directories(connection, subscription_id, code, video_path=video_path).get(code, ())
        metadata = {}
        cover_path = ""
        poster_path = ""
        for directory, (filename, dmm_code, poster) in local_cover_records(connection, directories, code):
            if not cover_path:
                path = local_fanart_path(directory, code, filename)
                if cover_file_stat(path):
                    cover_path = str(path)
            if not poster_path:
                path = local_poster_path(directory, code, poster)
                if cover_file_stat(path):
                    poster_path = str(path)
            if metadata and cover_path and poster_path:
                break
            if not dmm_code or metadata:
                continue
            row = connection.execute(
                """SELECT base_info_json, series, text_data, base_info_zh_json, series_zh, text_data_zh, title, title_zh
                   FROM dmm_screenshot_catalog WHERE dmm_code=?""", (dmm_code,),
            ).fetchone()
            if row:
                base_info, series, text_data, base_info_zh, series_zh, text_data_zh, title, title_zh = row
                metadata = {"base_info": json.loads(base_info_zh or base_info or "{}"),
                            "series": series_zh or series, "text_data": text_data_zh or text_data,
                            "title": numbered_title(code, title_zh or title or "")}
        result = {"metadata": metadata,
                  "screenshots": list(iter_local_screenshot_addresses(connection, directories, subscription_id, code, video_path=video_path))}
        if cover_path:
            result["cover_path"] = cover_path
        if poster_path:
            result["poster_path"] = poster_path
        return result
    finally:
        connection.close()


def get_local_screenshot_image(subscription_id, code, position, *, video_path=""):
    connection = connect_video_database()
    try:
        directories = local_media_directories(connection, subscription_id, code, video_path=video_path).get(code, ())
        for directory in directories:
            for index, path, _stamp in local_screenshot_files(connection, directory, code):
                if index == position:
                    try:
                        return cover_images.IMAGE_TYPES[path.suffix], cover_images.read_file(path)
                    except (OSError, ValueError):
                        break
    finally:
        connection.close()
    return None


def cover_sources(connection, subscription_id, all_records, allowed_sources=None):
    sources = {}
    candidates = connection.execute(
        """SELECT f.code, f.subscription_id, f.mteam_id, f.path, f.rank_json, f.size, f.mtime_ns
           FROM local_video_files AS f JOIN local_videos AS v USING (code)
           WHERE v.subscription_id = ? AND f.mteam_id <> ''""", (subscription_id,),
    )
    for code, owner_id, identifier, path, rank, size, mtime_ns in candidates:
        if allowed_sources is not None and (owner_id, path) not in allowed_sources:
            continue
        record = all_records.get(owner_id, {}).get(code, {})
        metadata = (record.get("local_files") or {}).get(path)
        # Group-level search metadata can describe a different version.
        if not metadata or not identifier.isascii() or not identifier.isdecimal() or str(metadata.get("id")) != identifier:
            continue
        sources.setdefault(code, []).append((tuple(json.loads(rank)), int(identifier), owner_id, path, metadata, size, mtime_ns))
    for items in sources.values():
        items.sort(key=lambda item: (local_wash_rank(item[0]), item[1], item[2], item[3]), reverse=True)
    return sources


def local_image_metadata(items, performers):
    for _rank, _identifier, owner_id, filename, metadata, size, mtime_ns in items:
        performer = performers.get(owner_id)
        if not performer:
            continue
        path = Path(filename)
        try:
            signature = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(signature.st_mode) or (signature.st_size, signature.st_mtime_ns) != (size, mtime_ns):
            continue
        yield metadata, performer


def find_dmm_code_by_number(metadata, code, token, details):
    if metadata.get("dmm_code") or metadata.get("dmm_lookup_checked"):
        return str(metadata.get("dmm_code", "") or "")
    cache_key = f"dmm-number:{code}"
    cached = details.get(cache_key)
    if cached is None:
        found = {"dmm_code": "", "source_id": "", "image_metadata": {}}
        for candidate in mteam_search(code, token)[:10]:
            candidate_id = str(candidate.get("id", ""))
            if (candidate.get("code") != code or not candidate_id.isdigit()
                    or candidate_id == str(metadata.get("id", ""))):
                continue
            try:
                if candidate_id not in details:
                    details[candidate_id] = mteam_detail(candidate_id, token)
                candidate_detail = details[candidate_id]
                if isinstance(candidate_detail, AppError):
                    continue
                image_metadata = detail_image_metadata(candidate_detail)
                dmm_code = image_metadata.get("dmm_code", "")
                if dmm_code:
                    found = {"dmm_code": dmm_code, "source_id": candidate_id, "image_metadata": image_metadata}
                    break
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except (AppError, OSError, ValueError):
                continue
        details[cache_key] = found
        cached = found
    metadata["dmm_lookup_checked"] = True
    if cached["dmm_code"]:
        metadata["dmm_code"] = cached["dmm_code"]
        metadata["dmm_source_mteam_id"] = cached["source_id"]
        if not metadata.get("cover_url"):
            metadata["cover_url"] = cached["image_metadata"].get("cover_url", "")
            metadata["cover_source_mteam_id"] = cached["source_id"]
        if not metadata.get("screenshot_urls"):
            metadata["screenshot_urls"] = cached["image_metadata"].get("screenshot_urls", [])
            metadata["screenshot_source_mteam_id"] = cached["source_id"]
        log_debug(
            get_settings(),
            f"{code} 当前 M-Team ID {metadata.get('id', '')} 的详情没有 DMM 编号，已从同番号 M-Team ID {cached['source_id']} 找到 DMM 链接。",
            getattr(MTEAM_POLL_CACHE, "performer", ""),
        )
    else:
        log_debug(
            get_settings(), f"{code} 同番号其他 M-Team 详情中也没有找到 DMM 链接。",
            getattr(MTEAM_POLL_CACHE, "performer", ""),
        )
    return str(metadata.get("dmm_code", "") or "")


def read_image_detail(metadata, performer, token, details, code):
    identifier = str(metadata["id"])
    if not metadata.get("dmm_detail_checked"):
        if identifier not in details:
            try:
                details[identifier] = mteam_detail(identifier, token)
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except AppError as error:
                details[identifier] = error
        detail = details[identifier]
        if isinstance(detail, AppError):
            raise detail
        metadata.update(detail_image_metadata(detail))
    metadata["dmm_detail_checked"] = True
    if not metadata.get("dmm_code"):
        find_dmm_code_by_number(metadata, code, token, details)


def select_cover_source(sources, token, details, code):
    for metadata, performer in sources:
        url = metadata.get("cover_url")
        if not url and not metadata.get("cover_checked") and token:
            read_image_detail(metadata, performer, token, details, code)
            url = metadata.get("cover_url")
        if url:
            return str(metadata.get("cover_source_mteam_id") or metadata["id"]), url
    return None


def replace_local_image(connection, path, image, old_path, register):
    if path.parent.is_symlink():
        raise ValueError("视频目录不能是符号链接。")
    if path.is_symlink() or (path.exists() and path != old_path):
        raise FileExistsError("已存在同名图片。")
    backup = None
    if path == old_path:
        try:
            backup = cover_images.read_file(path)
        except (OSError, ValueError):
            pass
    replaced = False
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cover-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(image)
        original = cover_file_stat(path) if old_path == path else None
        os.chmod(temporary, stat.S_IMODE(original.st_mode) if original is not None else 0o644)
        with connection:
            register(path.name)
            temporary.replace(path)
            replaced = True
    except sqlite3.Error:
        if replaced and backup is not None:
            temporary.write_bytes(backup)
            temporary.replace(path)
        elif replaced:
            path.unlink(missing_ok=True)
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    if old_path is not None and old_path != path and cover_file_stat(old_path):
        try:
            old_path.unlink()
        except OSError as error:
            return str(error)
    return ""


def read_existing_artwork(path, metadata):
    if not cover_file_stat(path):
        return None
    try:
        image = cover_images.read_file(path)
    except (OSError, ValueError):
        return None
    try:
        validator = json.loads(metadata) if metadata else None
    except (ValueError, RecursionError):
        validator = None
    if not isinstance(validator, dict) or validator.get("sha256") != hashlib.sha256(image).hexdigest():
        validator = None
    return cover_images.ImageResponse((path.suffix, image), validator)


def fetch_artwork(url, existing, *, mteam_id=""):
    validator = existing.validator if existing else None
    options = {"mteam_id": mteam_id} if cover_images.mteam_image_referer(url, mteam_id) else {}
    result = (cover_images.fetch_image(url, validator, **options)
              if validator and validator.get("url") == url else cover_images.fetch_image(url, **options))
    return result if result.image is not None else cover_images.ImageResponse(existing.image, result.validator)


def artwork_validator_json(result):
    if not result.validator:
        return ""
    return json.dumps({**result.validator, "sha256": hashlib.sha256(result.image[1]).hexdigest()}, separators=(",", ":"))


def install_local_cover(connection, directory, code, stem, source, previous, downloaded, existing, *, preferred_url):
    extension, image = downloaded.image
    path = directory / (stem + extension)
    old_path = local_fanart_path(directory, code, previous[2]) if previous else None
    validator = artwork_validator_json(downloaded)
    if old_path == path and existing and existing.image == downloaded.image and cover_file_stat(path):
        if (*previous[:2], *previous[3:]) != (*source, validator, preferred_url):
            with connection:
                connection.execute(
                    """UPDATE local_video_covers SET source_id=?, source_url=?, http_validator_json=?, preferred_source_url=?
                       WHERE directory=? AND code=?""",
                    (*source, validator, preferred_url, str(directory), code),
                )
        return path, "", False

    def register(filename):
        connection.execute(
            """INSERT INTO local_video_covers(directory, code, source_id, source_url, filename, http_validator_json, preferred_source_url)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(directory, code) DO UPDATE SET
               source_id=excluded.source_id, source_url=excluded.source_url, filename=excluded.filename,
               poster_cover_mtime_ns=0, http_validator_json=excluded.http_validator_json,
               preferred_source_url=excluded.preferred_source_url""",
            (str(directory), code, *source, filename, validator, preferred_url),
        )

    cleanup_error = replace_local_image(connection, path, image, old_path, register)
    return path, cleanup_error, True


@contextmanager
def artwork_step(timings, label):
    if timings is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        count, elapsed = timings.get(label, (0, 0.0))
        timings[label] = count + 1, elapsed + (time.perf_counter() - started)


def format_artwork_timings(timings):
    return "，".join(
        f"{label} {elapsed:.2f} 秒" + (f"（{count} 次）" if count > 1 else "")
        for label, (count, elapsed) in timings.items()
    )


def dmm_release_year(response):
    data = result_data(response) if isinstance(response, dict) else None
    release_date = data.get("releaseDate") if isinstance(data, dict) else None
    if not isinstance(release_date, str):
        return ""
    match = re.fullmatch(r"\s*((?:19|20)\d{2})(?:[-/]\d{1,2}[-/]\d{1,2})?\s*", release_date)
    return match.group(1) if match else ""


def local_poster_labels(files, directory, language_watermark=True, resolution_watermark=True,
                        year_watermark=True, release_date=""):
    directory = Path(directory).resolve()
    labels = set()
    for item in files:
        try:
            if Path(item.get("path", "")).resolve().parent != directory:
                continue
        except OSError:
            continue
        rank = item.get("rank") or []
        if resolution_watermark and len(rank) > 0:
            if rank[0] >= 2:
                labels.add("4K")
            elif rank[0] == 1:
                labels.add("1080P")
        if language_watermark and len(rank) > 1:
            if rank[1] >= 2:
                labels.add("内嵌中文")
            elif rank[1] == 1:
                labels.add("外挂中文")
    order = ("内嵌中文", "外挂中文", "4K", "1080P")
    result = [label for label in order if label in labels]
    year = dmm_release_year({"data": {"releaseDate": release_date}}) if year_watermark else ""
    if year:
        result.append(year)
    return result


def poster_generation_version(language_watermark=True, resolution_watermark=True, position="top_left",
                              year_watermark=True, release_date="", *, language_position=None,
                              resolution_position=None, year_position=None):
    positions = {"top_left": 0, "top_right": 1, "bottom_left": 2, "bottom_right": 3}
    language_position = language_position or position
    resolution_position = resolution_position or position
    year_position = year_position or position
    options = (int(bool(language_watermark)) | (int(bool(resolution_watermark)) << 1)
               | (int(bool(year_watermark)) << 2)
               | (positions.get(language_position, 0) << 3)
               | (positions.get(resolution_position, 0) << 5)
               | (positions.get(year_position, 0) << 7))
    year = int(dmm_release_year({"data": {"releaseDate": release_date}}) or 0) if year_watermark else 0
    return cover_images.POSTER_CROP_VERSION * 1_000_000 + options * 10_000 + year


def sync_local_poster(connection, directory, code, stem, cover, *, labels=(), poster_version=None,
                      watermark_position="top_left", validate_existing=False, timings=None):
    stamp = cover_file_stat(cover)
    if stamp is None:
        return None
    previous, cover_mtime, crop_version = connection.execute(
        "SELECT poster_filename, poster_cover_mtime_ns, poster_crop_version FROM local_video_covers WHERE directory=? AND code=?",
        (str(directory), code),
    ).fetchone()
    poster_version = cover_images.POSTER_CROP_VERSION if poster_version is None else poster_version
    old_path = local_poster_path(directory, code, previous)
    path = directory / (stem + cover.suffix)
    if (old_path == path and stamp.st_mtime_ns == cover_mtime
            and crop_version == poster_version and cover_file_stat(path)):
        if not validate_existing or read_existing_artwork(path, None) is not None:
            return path
    with artwork_step(timings, "海报裁切"):
        poster = cover_images.crop_poster(
            cover_images.read_file(cover), cover.suffix, labels=labels, position=watermark_position,
        )

    def register(filename):
        connection.execute(
            """UPDATE local_video_covers SET poster_filename=?, poster_cover_mtime_ns=?, poster_crop_version=?
               WHERE directory=? AND code=?""",
            (filename, stamp.st_mtime_ns, poster_version, str(directory), code),
        )

    # A conventional poster already present for this title can be refreshed.
    with artwork_step(timings, "海报写入"):
        replace_local_image(connection, path, poster, old_path or (path if cover_file_stat(path) else None), register)
    return path


def translate_dmm_catalog(connection, dmm_code, translate, *, refresh_actress_names=False):
    originals_and_translations = connection.execute(
        """SELECT base_info_json, series, text_data, base_info_zh_json, series_zh, text_data_zh, hashtag_translation_version,
                  title, title_zh
           FROM dmm_screenshot_catalog WHERE dmm_code=?""", (dmm_code,),
    ).fetchone()
    base_info, series, text_data, base_info_zh, series_zh, text_data_zh, hashtag_version, title, title_zh = originals_and_translations
    fields = {
        "base_info": (json.loads(base_info or "{}"), base_info_zh),
        "series": (series, series_zh),
        "text_data": (text_data, text_data_zh),
        "title": (title, title_zh),
    }
    names = azure_translator.actress_name_pattern(get_actress_translations(connection)) if refresh_actress_names else None
    pending = {
        field: original for field, (original, translated) in fields.items()
        if original and (
            translated is None
            or (names is not None and azure_translator.contains_actress_name(original, names))
            or (hashtag_version < azure_translator.HASHTAG_TRANSLATION_VERSION and azure_translator.contains_hashtags(original))
        )
    }
    if not pending:
        return
    translated = translate(pending)
    if not translated:
        return
    if "base_info" in translated:
        base_info_zh = json.dumps(translated["base_info"], ensure_ascii=False)
    with connection:
        connection.execute(
            """UPDATE dmm_screenshot_catalog SET base_info_zh_json=?, series_zh=?, text_data_zh=?, title_zh=?, hashtag_translation_version=?
               WHERE dmm_code=?""",
            (base_info_zh, translated.get("series", series_zh), translated.get("text_data", text_data_zh), translated.get("title", title_zh),
             azure_translator.HASHTAG_TRANSLATION_VERSION, dmm_code),
        )


def cached_dmm_response(connection, dmm_code):
    row = connection.execute(
        "SELECT response_json, base_info_json, checked_at FROM dmm_screenshot_catalog WHERE dmm_code=?", (dmm_code,),
    ).fetchone()
    if not row:
        return None
    response = json.loads(row[0]) if row[0] is not None else None
    with connection:
        insert_cached_dmm_actresses(connection, response, row[1], row[2])
    return response


def download_cover_from_sources(sources, existing):
    failures = []
    for source in sources:
        try:
            image = fetch_artwork(source[1], existing, mteam_id=source[0])
        except (OSError, ValueError, http.client.HTTPException) as error:
            host = urllib.parse.urlsplit(source[1]).hostname
            failures.append(f"{host}：{error}")
        else:
            return source, image
    raise ValueError("；".join(failures))


def dmm_gallery_cover_urls(data):
    """Recover DMM cover artwork from picData without picking a numbered screenshot."""
    gallery = data.get("picData")
    if not isinstance(gallery, str):
        return []
    pattern = re.compile(
        r"/(?:mono/movie/adult|digital/video)/([a-z0-9_]+)/\1(p[ls])\.(?:jpe?g|png|webp)",
        re.IGNORECASE,
    )
    for url in valid_detail_image_urls(gallery.split(",")):
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path
        if parsed.hostname == DMM_SCREENSHOT_CDN:
            if not path.startswith("/pics_dig/"):
                continue
            path = path.removeprefix("/pics_dig")
        elif parsed.hostname not in {"pics.dmm.co.jp", "pics.dmm.com"}:
            continue
        match = pattern.fullmatch(path)
        if not match:
            continue
        if match[2].lower() == "pl":
            return [url]
        # The pl variant is the full cover; the listed ps image is a last resort.
        start = len(parsed.path) - len(path) + match.start(2)
        full = parsed._replace(path=parsed.path[:start] + "pl" + parsed.path[start + 2:]).geturl()
        return [full, url]
    return []


def dmm_screenshot_urls(connection, dmm_code, token, refresh=False, translate=None, on_actresses=None,
                        *, allow_api_cache=False, settings=None, code="", subscription=None, response_cache=None):
    started = time.perf_counter()
    cached = connection.execute(
        "SELECT urls_json, checked_at, base_info_json, title, response_json FROM dmm_screenshot_catalog WHERE dmm_code = ?", (dmm_code,),
    ).fetchone()
    urls = json.loads(cached[0]) if cached else []
    age = time.time() - cached[1] if cached else float("inf")
    stale = (not cached or cached[2] is None or cached[3] is None or cached[4] is None
             or age >= DMM_INFO_CACHE_TTL_SECONDS
             or (not urls and age >= DMM_EMPTY_GALLERY_TTL_SECONDS))
    if stale or (refresh and not allow_api_cache):
        response = mteam_json("/dmm/dmmInfo", token, {"dmmCode": dmm_code}, multipart=True)
        data = result_data(response)
        if not isinstance(data, dict):
            raise AppError("DMM 截图清单格式无效。")
        actress_count = upsert_dmm_actresses(connection, data.get("actressList"))
        base = data.get("baseInfo")
        base = base if isinstance(base, dict) else {}
        release_date = video_library.release_date(data.get("releaseDate"), base.get("発売日"))
        base_info = json.dumps(base, ensure_ascii=False, sort_keys=True)
        if not actress_count:
            actress_count = upsert_dmm_actresses(connection, dmm_cast_names(base_info))
        if not isinstance(data.get("picData"), (str, type(None))):
            raise AppError("DMM 截图清单格式无效。")
        urls = valid_detail_image_urls((data.get("picData") or "").split(","))
        series, text_data, title = (value if isinstance(value, str) else "" for value in (data.get("series"), data.get("textData"), data.get("title")))
        with connection:
            connection.execute(
                """INSERT INTO dmm_screenshot_catalog(dmm_code, urls_json, checked_at, base_info_json, series, text_data, title, response_json, release_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(dmm_code) DO UPDATE SET
                   urls_json=excluded.urls_json, checked_at=excluded.checked_at, response_json=excluded.response_json,
                   release_date=excluded.release_date,
                   base_info_zh_json=CASE WHEN base_info_json=excluded.base_info_json THEN base_info_zh_json END,
                   series_zh=CASE WHEN series=excluded.series THEN series_zh END,
                   text_data_zh=CASE WHEN text_data=excluded.text_data THEN text_data_zh END,
                   title_zh=CASE WHEN title=excluded.title THEN title_zh END,
                   base_info_json=excluded.base_info_json, series=excluded.series, text_data=excluded.text_data, title=excluded.title""",
                (dmm_code, json.dumps(urls), time.time(), base_info, series, text_data, title,
                 json.dumps(response, ensure_ascii=False, separators=(",", ":")), release_date),
            )
    else:
        response = json.loads(cached[4])
        log_http_json("M-Team", "/dmm/dmmInfo", None, cached_data=response, cache_source="SQLite",
                      elapsed=time.perf_counter() - started, secrets=(token,), settings=settings,
                      request_payload={"dmmCode": dmm_code}, code=code, subscription=subscription)
        with connection:
            actress_count = insert_cached_dmm_actresses(connection, response, cached[2], cached[1])
    if on_actresses is not None:
        on_actresses(actress_count)
    if translate:
        translate_dmm_catalog(connection, dmm_code, translate, refresh_actress_names=refresh)
    if response_cache is not None:
        response_cache[dmm_code] = response
    return urls


def dmm_cast_names(raw_base_info, key="出演者"):
    try:
        base_info = json.loads(raw_base_info)
    except (ValueError, TypeError):
        return []
    names = base_info.get(key) if isinstance(base_info, dict) else None
    return [name.strip() for name in re.split(r"[,，、]", names) if name.strip()] if isinstance(names, str) else []


def select_screenshot_urls(sources, token, details, catalog_urls, code):
    gallery_code = ""
    for metadata, performer in sources:
        if token and (
            (not metadata.get("dmm_code") and not metadata.get("dmm_lookup_checked"))
            or (not metadata.get("dmm_detail_checked") and not isinstance(metadata.get("screenshot_urls"), list))
        ):
            read_image_detail(metadata, performer, token, details, code)
        explicit = metadata.get("screenshot_urls")
        dmm_code = metadata.get("dmm_code")
        if dmm_code and token:
            try:
                urls = catalog_urls(dmm_code)
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except AppError:
                if not explicit:
                    raise
            else:
                if urls:
                    return urls, dmm_code, str(metadata.get("dmm_source_mteam_id") or metadata["id"])
                gallery_code = gallery_code or dmm_code
        if isinstance(explicit, list) and explicit:
            return explicit, gallery_code, str(metadata.get("screenshot_source_mteam_id") or metadata["id"])
    return [], gallery_code, ""


def dmm_large_screenshot_url(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("https", "http"):
        return ""
    if parsed.hostname == DMM_SCREENSHOT_CDN:
        path_prefix = "/pics_dig"
    elif parsed.hostname in ("pics.dmm.co.jp", "pics.dmm.com"):
        path_prefix = ""
    else:
        return ""
    match = re.fullmatch(re.escape(path_prefix) + r"(/digital/video/([a-z0-9_]+)/\2)(-[0-9]+\.jpe?g)", parsed.path, re.IGNORECASE)
    if not match:
        return ""
    return parsed._replace(path=path_prefix + match[1] + "jp" + match[3]).geturl()


def fetch_screenshot_image(url, large_url, reusable, refresh=False, *, existing=None, timings=None, mteam_id=""):
    if not large_url:
        with artwork_step(timings, "截图请求"):
            return fetch_artwork(url, existing, mteam_id=mteam_id), True
    try:
        with artwork_step(timings, "截图大图请求"):
            return fetch_artwork(large_url, existing, mteam_id=mteam_id), True
    except (OSError, ValueError, http.client.HTTPException) as error:
        unavailable = isinstance(error, cover_images.ImageHTTPError) and error.status in (404, 410)
        if reusable and not unavailable:
            raise
        if reusable and not refresh:
            return None, True
        with artwork_step(timings, "回退请求小图"):
            return fetch_artwork(url, existing, mteam_id=mteam_id), unavailable


def sync_video_screenshots(connection, directory, code, urls, settings, performer, refresh=False, *, prefix="", timings=None, mteam_id=""):
    known = {
        position: (url, filename, large_checked, validator) for position, url, filename, large_checked, validator in connection.execute(
            """SELECT position, source_url, filename, large_checked, http_validator_json
               FROM local_video_screenshots WHERE directory = ? AND code = ?""",
            (str(directory), code),
        )
    }
    saved = reused = failed = 0
    requested = dict(enumerate(urls, 1))
    for position in sorted(known.keys() | requested.keys()):
        check_requested_stop()
        url = requested.get(position)
        old_url, old_filename, large_checked, old_validator = known.get(position, ("", "", 0, ""))
        stem = f"{prefix}screenshot-{position}"
        old_path = local_screenshot_path(directory, code, position, old_filename)

        def register(filename, source_url, checked, validator):
            connection.execute(
                """INSERT INTO local_video_screenshots(directory, code, position, source_url, filename, large_checked, http_validator_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(directory, code, position) DO UPDATE SET
                   source_url=excluded.source_url, filename=excluded.filename,
                   large_checked=excluded.large_checked, http_validator_json=excluded.http_validator_json
                   WHERE source_url<>excluded.source_url OR filename<>excluded.filename
                   OR large_checked<>excluded.large_checked OR http_validator_json<>excluded.http_validator_json""",
                (str(directory), code, position, source_url, filename, checked, validator),
            )

        try:
            cached = cover_file_stat(old_path) is not None
            if cached and old_path.stem != stem:
                path = directory / (stem + old_path.suffix)
                with artwork_step(timings, "截图迁移"):
                    cleanup_error = replace_local_image(
                        connection, path, cover_images.read_file(old_path), old_path,
                        lambda filename: register(filename, old_url, large_checked, old_validator),
                    )
                old_path = path
                if cleanup_error:
                    log_event(f"{code} 已迁移截图 {position}，旧文件清理失败。", level="warning",
                              event="local_screenshot_cleanup_failed", subscription=performer)
            if not url:
                reused += int(cached)
                continue
            reusable = old_url == url and cached
            large_url = dmm_large_screenshot_url(url)
            # Older releases marked these CDN thumbnails as checked without probing the large URL.
            check_version = 2 if large_url and urllib.parse.urlsplit(large_url).hostname == DMM_SCREENSHOT_CDN else 1
            if not refresh and reusable and (not large_url or large_checked >= check_version):
                reused += 1
                continue
            existing = read_existing_artwork(old_path, old_validator)
            downloaded, checked = fetch_screenshot_image(url, large_url, reusable and existing is not None, refresh,
                                                          existing=existing, timings=timings, mteam_id=mteam_id)
            if downloaded is None:
                with connection:
                    register(old_path.name, url, check_version, old_validator)
                reused += 1
                continue
            extension, image = downloaded.image
            path = directory / (stem + extension)
            validator = artwork_validator_json(downloaded)
            checked_version = check_version if checked else 0
            if old_path == path and existing and existing.image == downloaded.image and cover_file_stat(path):
                if (old_url, large_checked, old_validator) != (url, checked_version, validator):
                    with connection:
                        register(path.name, url, checked_version, validator)
                reused += 1
                continue

            with artwork_step(timings, "截图写入"):
                cleanup_error = replace_local_image(
                    connection, path, image, old_path, lambda filename: register(filename, url, checked_version, validator),
                )
            saved += 1
            if cleanup_error:
                log_event(f"{code} 已保存截图 {position}，旧截图清理失败。", level="warning", event="local_screenshot_cleanup_failed", subscription=performer)
        except FileExistsError:
            failed += 1
            log_event(f"{code} 截图 {position} 的目标文件已存在，已保留现有文件。", level="warning",
                      event="local_screenshot_conflict", subscription=performer)
        except (OSError, ValueError, sqlite3.Error, http.client.HTTPException) as error:
            failed += 1
            if settings.get("debug_mode"):
                reason = f"HTTP {error.status}" if isinstance(error, cover_images.ImageHTTPError) else type(error).__name__
                source_url = getattr(error, "url", "") or url or old_url
                safe_url = http_debug.sanitized_data(source_url, "", (settings.get("mteam_token"), settings.get("azure_key")))
                source = f" URL：{safe_url}" if safe_url else ""
                log_debug(settings, f"{code} 截图 {position} 处理失败（{reason}）。{source}", performer)
    return saved, reused, failed


def video_nfo_path(video_path):
    path = video_path.with_suffix(".nfo")
    if not path.exists() and not path.is_symlink() and video_path.with_suffix(".NFO").exists():
        return video_path.with_suffix(".NFO")
    return path


def nfo_text(element, name, value):
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value or "")).strip()
    if value:
        ET.SubElement(element, name).text = value


def numbered_title(code, title):
    title = str(title or "").strip()
    if not title or not code:
        return title
    if title.casefold().startswith(f"{code} ".casefold()) or title.casefold() == code.casefold():
        return title
    return f"{code} {title}"


def movie_nfo(metadata, catalog_row, code=""):
    original_title, title, original_plot, plot, original_series, series, base_json, translated_json = catalog_row or (None,) * 8
    original_title = original_title or metadata.get("title")
    if not (title or original_title or plot or original_plot):
        return None
    base = json.loads(base_json or "{}")
    translated_base = json.loads(translated_json or "{}")
    root = ET.Element("movie")
    nfo_text(root, "title", numbered_title(code, title or original_title))
    nfo_text(root, "originaltitle", original_title)
    nfo_text(root, "plot", plot or original_plot)
    if series or original_series:
        nfo_text(ET.SubElement(root, "set"), "name", series or original_series)
    nfo_text(root, "studio", translated_base.get("制作商") or base.get("メーカー"))
    nfo_text(root, "director", base.get("監督"))
    for genre in re.split(r"[,，、]", str(translated_base.get("类型") or base.get("ジャンル") or "")):
        nfo_text(root, "genre", genre)
    try:
        released = datetime.date.fromisoformat(str(base.get("発売日", "")).replace("/", "-"))
    except ValueError:
        pass
    else:
        nfo_text(root, "premiered", released.isoformat())
        nfo_text(root, "year", released.year)
    runtime = re.fullmatch(r"(\d+)\s*(?:分(?:钟)?|min(?:utes?)?)?", str(base.get("収録時間") or "").strip(), re.IGNORECASE)
    if runtime:
        nfo_text(root, "runtime", runtime[1])
    if metadata.get("id"):
        ET.SubElement(root, "uniqueid", {"type": "mteam", "default": "true"}).text = str(metadata["id"])
    if base.get("品番"):
        ET.SubElement(root, "uniqueid", {"type": "dmm"}).text = str(base["品番"])
    stream = mediainfo_video_stream(metadata.get("mediainfo", ""))
    codec_type = release_rank("", {"codec": stream["codec"]})[2]
    if stream["width"] or stream["height"] or codec_type:
        video = ET.SubElement(ET.SubElement(ET.SubElement(root, "fileinfo"), "streamdetails"), "video")
        nfo_text(video, "width", stream["width"])
        nfo_text(video, "height", stream["height"])
        nfo_text(video, "codec", {1: "h264", 2: "hevc"}.get(codec_type))
    return root


def nfo_signature(path):
    try:
        current = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(current.st_mode):
        raise AppError("NFO 路径不是普通文件。")
    return current


def read_nfo(path, original):
    if original is None:
        return None
    if original.st_size > MAX_NFO_BYTES:
        raise AppError("NFO 文件超过允许处理的大小。")
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    return ET.parse(path, parser=parser).getroot()


def nfo_has_mteam_id(root):
    return root is not None and any(
        isinstance(node.tag, str) and node.tag.rsplit("}", 1)[-1] == "uniqueid"
        and node.get("type", "").strip().casefold() in ("mteam", "m-team")
        and re.fullmatch(r"[0-9]+", (node.text or "").strip())
        for node in root
    )


def write_dmm_nfo(path, original, root, title, plot, artwork, *, rebuild, actor_names=(), actor_translations=None):
    changed = rebuild
    namespace = root.tag.rpartition("}")[0] + "}" if root.tag.startswith("{") else ""
    actors = root.findall(namespace + "actor")
    existing_names = [name for actor in actors
                      if (name := actor.find(namespace + "name")) is not None and (name.text or "").strip()]
    if existing_names:
        translations = actor_translations or {}
        for name in existing_names:
            value = translations.get(name.text.strip())
            if value and name.text != value:
                name.text = value
                changed = True
    else:
        for value in dict.fromkeys(actor_names):
            nfo_text(ET.SubElement(root, namespace + "actor"), namespace + "name", value)
            changed = True
    images = artwork or {}
    fanart_image = images.get("fanart") or images.get("fansrt")
    legacy_fanart = root.find(namespace + "fansrt")
    if legacy_fanart is not None:
        root.remove(legacy_fanart)
        changed = True
    for name, value in (
        ("title", title), ("plot", plot), ("fanart", fanart_image),
        ("poster", images.get("poster")), ("backdrop", fanart_image), ("clearlogo", fanart_image),
    ):
        if not value:
            continue
        value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
        element = root.find(namespace + name)
        if element is None:
            element = ET.SubElement(root, namespace + name)
        if element.text != value:
            element.text = value
            changed = True
    if "screenshots" in images:
        tag = namespace + "screenshots"
        # Only replace the screenshot list produced by this application.
        gallery = root.find(f"{tag}[@source='AVSubscribe']")
        screenshot_tag = namespace + "screenshot"
        filenames = images["screenshots"]
        existing = [node.text for node in gallery.findall(screenshot_tag)] if gallery is not None else []
        if existing != filenames:
            if gallery is not None:
                root.remove(gallery)
            if filenames:
                gallery = ET.SubElement(root, tag, {"source": "AVSubscribe"})
                for filename in filenames:
                    ET.SubElement(gallery, screenshot_tag).text = filename
            changed = True
    if not changed and "\n" in (root.text or ""):
        return False

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".nfo-", delete=False) as stream:
            temporary = Path(stream.name)
            ET.indent(root, space="  ")
            ET.ElementTree(root).write(stream, encoding="utf-8", xml_declaration=True)
            stream.write(b"\n")
        os.chmod(temporary, stat.S_IMODE(original.st_mode) if original else 0o644)
        current = nfo_signature(path)
        if (current is None) != (original is None) or (original is not None and
                (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) !=
                (original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns)):
            raise AppError("NFO 在更新期间已变化。")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


@measure_stage("nfo")
def sync_dmm_nfos(connection, row, records, subscription, settings, details, catalog_urls, allowed_sources, artwork,
                  actress_translations):
    files = (records.get(row["code"], {}).get("local_files") or {})
    performer = subscription["performer"]
    token = settings.get("mteam_token", "")
    updated = failed = 0
    for file in row["files"]:
        check_requested_stop()
        path = file["path"]
        if allowed_sources is not None and (subscription["id"], path) not in allowed_sources:
            continue
        try:
            video = indexed_video_path(path, file["size"], file["mtime_ns"])
            if video is None:
                continue
            metadata = files.get(path)
            if not metadata or not re.fullmatch(r"[0-9]+", file["mteam_id"]) or str(metadata.get("id")) != file["mteam_id"]:
                continue
            nfo = video_nfo_path(video)
            original = nfo_signature(nfo)
            root = read_nfo(nfo, original)
            rebuild = not nfo_has_mteam_id(root)
            replacing = rebuild and original is not None
            if settings.get("azure_key") and token and not metadata.get("dmm_code") and not metadata.get("dmm_lookup_checked"):
                try:
                    read_image_detail(metadata, performer, token, details, row["code"])
                except (MTeamRateLimitError, MTeamRequestInterrupted):
                    raise
                except AppError as error:
                    log_debug(settings, f"{row['code']} M-Team 封面资料读取失败：{error}", performer)
                    if replacing:
                        raise
            dmm_code = metadata.get("dmm_code")
            catalog_error = None
            if dmm_code and token and (rebuild or settings.get("azure_key")):
                try:
                    catalog_urls(dmm_code)
                except (MTeamRateLimitError, MTeamRequestInterrupted):
                    raise
                except AppError as error:
                    catalog_error = error
                    log_debug(settings, f"{row['code']} DMM 资料获取失败：{error}", performer)
            catalog_row = connection.execute(
                """SELECT title, title_zh, text_data, text_data_zh, series, series_zh, base_info_json, base_info_zh_json
                   FROM dmm_screenshot_catalog WHERE dmm_code=?""", (dmm_code,),
            ).fetchone() if dmm_code else None
            title, plot = (catalog_row[1], catalog_row[3]) if catalog_row else (None, None)
            title = numbered_title(row["code"], title)
            actor_names = []
            actor_translations = actress_translations
            if catalog_row:
                original_names = dmm_cast_names(catalog_row[6])
                translated_names = dmm_cast_names(catalog_row[7], "演员")
                if len(original_names) != len(translated_names):
                    translated_names = original_names
                actor_names = [
                    actress_translations.get(original, translated)
                    for original, translated in zip(original_names, translated_names)
                ]
                # Match existing actors by name, since another scraper can order them differently.
                actor_translations = {**dict(zip(original_names, actor_names)), **actress_translations}
                for translated, localized in zip(translated_names, actor_names):
                    if translated != localized and translated_names.count(translated) == 1:
                        actor_translations.setdefault(translated, localized)
            if rebuild:
                if replacing and catalog_error is not None and catalog_row is None:
                    raise catalog_error
                root = movie_nfo(metadata, catalog_row, row["code"])
                if root is None:
                    continue
            written = write_dmm_nfo(
                nfo, original, root, title, plot, artwork.get(video.parent), rebuild=rebuild,
                actor_names=actor_names, actor_translations=actor_translations,
            )
            updated += written
            if written:
                local_metadata = read_video_metadata(video)
                with connection:
                    connection.execute(
                        """UPDATE local_video_files SET library_dmm_code=?, nfo_title=?, nfo_original_title=?, nfo_date=?
                           WHERE subscription_id=? AND code=? AND path=? AND size=? AND mtime_ns=?""",
                        (str(dmm_code or ""), local_metadata.get("title", ""), local_metadata.get("original_title", ""),
                         local_metadata.get("release_date", ""), subscription["id"], row["code"], path,
                         file["size"], file["mtime_ns"]),
                    )
            if written and allowed_sources is not None:
                log_event(f"已更新 NFO：{nfo.name}（M-Team ID {file['mteam_id']}）。",
                          event="local_nfo_sync", subscription=performer)
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except (AppError, OSError, ValueError, ET.ParseError, sqlite3.Error) as error:
            failed += 1
            message = f"{Path(path).name} NFO 同步失败：{error}"
            if allowed_sources is not None:
                log_event(message, level="warning", event="local_nfo_sync", subscription=performer)
            else:
                log_debug(settings, message, performer)
    return updated, failed


@measure_stage("artwork")
def sync_subscription_covers(subscription, rows, all_records, settings, *, refresh=False, allowed_sources=None,
                             on_number_started=None, on_number=None):
    if not rows:
        return
    performer = subscription["performer"]
    downloaded = reused = unavailable = failed = 0
    screenshot_saved = screenshot_reused = screenshot_failed = 0
    nfo_updated = nfo_failed = 0
    translation_unavailable = translation_reported = False

    def translate(fields):
        nonlocal translation_unavailable, translation_reported
        if translation_unavailable:
            return None
        try:
            if settings.get("debug_mode"):
                return azure_translator.translate_metadata(
                    fields, settings["azure_key"], settings.get("azure_region", ""),
                    on_response=lambda status, raw, elapsed, payload: log_http_json(
                        "Azure", urllib.parse.urlsplit(azure_translator.TRANSLATE_URL)._replace(scheme="", netloc="").geturl(),
                        status, raw, elapsed=elapsed, request_payload=payload, code=code,
                        settings=settings, subscription=performer,
                    ),
                    **({"actress_translations": actress_translations} if actress_translations else {}),
                )
            return azure_translator.translate_metadata(
                fields, settings["azure_key"], settings.get("azure_region", ""),
                **({"actress_translations": actress_translations} if actress_translations else {}),
            )
        except azure_translator.TranslationError as error:
            if not translation_reported:
                log_event(str(error), level="warning", event="dmm_translation_failed", subscription=performer)
            translation_reported = True
            translation_unavailable = error.unavailable
            return None

    translate_fields = translate if settings.get("azure_key") else None
    try:
        performers = {item["id"]: item["performer"] for item in list_subscriptions()}
        connection = connect_video_database()
        try:
            actress_translations = get_actress_translations(connection)
            sources = cover_sources(connection, subscription["id"], all_records, allowed_sources)
            details = {}
            token = settings.get("mteam_token", "")
            catalog = {}
            catalog_responses = {}
            catalog_logged = set()

            def log_catalog_reuse(dmm_code, source, elapsed=None):
                key = (dmm_code, code)
                if key in catalog_logged or catalog_responses.get(dmm_code) is None:
                    return
                catalog_logged.add(key)
                log_http_json("M-Team", "/dmm/dmmInfo", None, cache_source=source,
                              cached_data=catalog_responses[dmm_code], elapsed=elapsed, secrets=(token,),
                              request_payload={"dmmCode": dmm_code}, settings=settings, code=code, subscription=performer)

            def catalog_urls(dmm_code):
                if dmm_code not in catalog:
                    try:
                        def report_actresses(count):
                            message = f"{code} 已收录或核对 {count} 位女优。" if count else f"{code} 的 DMM 资料未返回有效女优名。"
                            log_event(message, event="dmm_actress_sync", subscription=performer)

                        catalog[dmm_code] = dmm_screenshot_urls(
                            connection, dmm_code, token, refresh=refresh, translate=translate_fields,
                            on_actresses=report_actresses if refresh else None,
                            allow_api_cache=settings.get("repair_use_api_cache", DEFAULT_SETTINGS["repair_use_api_cache"]),
                            settings=settings, code=code, subscription=performer, response_cache=catalog_responses,
                        )
                        catalog_logged.add((dmm_code, code))
                    except (MTeamRateLimitError, MTeamRequestInterrupted):
                        raise
                    except AppError as error:
                        catalog[dmm_code] = error
                else:
                    log_catalog_reuse(dmm_code, "本轮内存")
                result = catalog[dmm_code]
                if isinstance(result, AppError):
                    raise result
                return result

            indexed_codes = dict(connection.execute(
                "SELECT path, code FROM local_video_files WHERE subscription_id=?",
                (subscription["id"],),
            ))
            directory_numbers = {}
            for row in rows:
                check_requested_stop()
                before = (downloaded, screenshot_saved, failed + screenshot_failed + nfo_failed)
                code = row["code"]
                if not re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", code):
                    continue
                if on_number_started:
                    on_number_started(code)
                media_dirs = set()
                for file in row["files"]:
                    path = file["path"]
                    if allowed_sources is not None and (subscription["id"], path) not in allowed_sources:
                        continue
                    video = indexed_video_path(path, file["size"], file["mtime_ns"])
                    if video is not None:
                        media_dirs.add(video.parent)
                if not media_dirs:
                    if on_number:
                        screenshot_failed += 1
                        on_number(code, 0, 0, 1)
                    continue
                timings = screenshot_timings = None
                if settings.get("debug_mode"):
                    timings, screenshot_timings = {}, {}
                    log_event(f"{code} 开始处理本地资料（{len(media_dirs)} 个目录）。",
                              level="debug", event="debug_artwork", subscription=performer)
                    artwork_started = time.perf_counter()
                    covers_reused_before, screenshots_reused_before = reused, screenshot_reused
                    screenshots_failed_before = screenshot_failed
                image_sources = list(local_image_metadata(sources.get(code, []), performers))
                urls, dmm_code, screenshot_mteam_id = [], "", ""
                release_date = ""
                try:
                    with artwork_step(timings, "截图资料与翻译"):
                        urls, dmm_code, screenshot_mteam_id = select_screenshot_urls(image_sources, token, details, catalog_urls, code)
                except (MTeamRateLimitError, MTeamRequestInterrupted):
                    raise
                except (AppError, OSError, ValueError, sqlite3.Error) as error:
                    screenshot_failed += 1
                    if refresh:
                        log_event(f"{code} 截图及女优资料读取失败：{error}", level="warning",
                                  event="dmm_actress_sync", subscription=performer)
                    else:
                        log_debug(settings, f"{code} 截图资料读取失败：{error}", performer)
                if refresh and image_sources and not any(metadata.get("dmm_code") for metadata, _ in image_sources):
                    log_event(f"{code} 的 M-Team 详情缺少 DMM 编号，无法读取女优资料。",
                              event="dmm_actress_sync", subscription=performer)
                if refresh and token:
                    for metadata, _ in image_sources:
                        identifier = metadata.get("dmm_code")
                        if not identifier or identifier in catalog:
                            continue
                        try:
                            catalog_urls(identifier)
                        except (MTeamRateLimitError, MTeamRequestInterrupted):
                            raise
                        except AppError as error:
                            screenshot_failed += 1
                            log_event(f"{code} 女优资料读取失败：{error}", level="warning",
                                      event="dmm_actress_sync", subscription=performer)

                cover_sources_for_number = []
                gallery_cover_fallbacks = []
                dmm_source = next((
                    metadata for metadata, _ in image_sources
                    if metadata.get("dmm_code") and (not dmm_code or metadata["dmm_code"] == dmm_code)
                ), None)
                if dmm_source:
                    identifier = dmm_source["dmm_code"]
                    if identifier not in catalog_responses:
                        started = time.perf_counter()
                        catalog_responses[identifier] = cached_dmm_response(connection, identifier)
                        log_catalog_reuse(identifier, "SQLite", time.perf_counter() - started)
                    else:
                        log_catalog_reuse(identifier, "本轮内存")
                    response = catalog_responses[identifier]
                    dmm_info = result_data(response) if response is not None else None
                    if isinstance(dmm_info, dict):
                        release_date = str(dmm_info.get("releaseDate") or "")
                        for url in valid_detail_image_urls([dmm_info.get("pic1")]):
                            cover_sources_for_number.append((str(dmm_source["id"]), url))
                        gallery_cover_fallbacks = [(str(dmm_source["id"]), url) for url in dmm_gallery_cover_urls(dmm_info)]
                try:
                    with artwork_step(timings, "封面资料"):
                        source = select_cover_source(image_sources, token, details, code)
                        if source and all(source[1] != url for _identifier, url in cover_sources_for_number):
                            cover_sources_for_number.append(source)
                except (MTeamRateLimitError, MTeamRequestInterrupted):
                    raise
                except (AppError, OSError, ValueError) as error:
                    if not cover_sources_for_number and not gallery_cover_fallbacks:
                        failed += 1
                    log_debug(settings, f"{code} M-Team 封面资料读取失败：{error}", performer)
                for fallback in gallery_cover_fallbacks:
                    if all(fallback[1] != url for _identifier, url in cover_sources_for_number):
                        cover_sources_for_number.append(fallback)
                preferred_url = cover_sources_for_number[0][1] if cover_sources_for_number else ""
                artwork = {}
                downloaded_cover = completed_cover_source = cover_download_error = None
                for directory in sorted(media_dirs):
                    check_requested_stop()
                    images = {}
                    artwork[directory] = images
                    prefix = f"{code}-"
                    previous = connection.execute(
                        """SELECT source_id, source_url, filename, http_validator_json, preferred_source_url
                           FROM local_video_covers WHERE directory=? AND code=?""",
                        (str(directory), code),
                    ).fetchone()
                    cover = local_fanart_path(directory, code, previous[2]) if previous else None
                    if not cover_file_stat(cover):
                        cover = None
                    try:
                        if directory not in directory_numbers:
                            directory_numbers[directory] = {
                                indexed_codes.get(str(path)) or normalize_code(path.stem) or normalize_code(directory.name)
                                for path in directory.iterdir()
                                if path.suffix.casefold() in VIDEO_EXTENSIONS and path.is_file() and not path.is_symlink()
                            }
                        prefix = "" if directory_numbers[directory] == {code} else f"{code}-"
                        cover_stem = prefix + "fanart"
                        if preferred_url and (
                            not cover or refresh or previous[:2] not in cover_sources_for_number
                            or preferred_url not in (previous[1], previous[4])
                        ):
                            existing = read_existing_artwork(cover, previous[3]) if cover else None
                            if cover_download_error is not None:
                                raise cover_download_error
                            if downloaded_cover is None:
                                with artwork_step(timings, "封面请求"):
                                    try:
                                        completed_cover_source, downloaded_cover = download_cover_from_sources(cover_sources_for_number, existing)
                                        if completed_cover_source in gallery_cover_fallbacks and completed_cover_source[1] != preferred_url:
                                            log_event(f"{code} 首选封面无法下载，已改用 DMM 图集中的封面。",
                                                      event="local_cover_fallback", subscription=performer)
                                    except ValueError as error:
                                        cover_download_error = error
                                        raise
                            with artwork_step(timings, "封面核对与保存"):
                                cover, cleanup_error, saved = install_local_cover(
                                    connection, directory, code, cover_stem, completed_cover_source, previous, downloaded_cover, existing,
                                    preferred_url=preferred_url,
                                )
                            downloaded += int(saved)
                            reused += int(not saved)
                            if cleanup_error:
                                log_debug(settings, f"{code} 旧封面清理失败：{cleanup_error}", performer)
                        elif cover:
                            if cover.stem != cover_stem:
                                with artwork_step(timings, "封面迁移"):
                                    existing = read_existing_artwork(cover, previous[3])
                                    if existing is None:
                                        raise ValueError("原封面无法读取。")
                                    cover, _cleanup_error, _saved = install_local_cover(
                                        connection, directory, code, cover_stem, previous[:2], previous, existing, None,
                                        preferred_url=previous[4],
                                    )
                            reused += 1
                        else:
                            unavailable += 1
                    except (OSError, ValueError, sqlite3.Error, http.client.HTTPException) as error:
                        failed += 1
                        log_event(f"{code} 同目录封面处理失败：{error}", level="warning",
                                  event="local_cover_write_failed", subscription=performer)
                    if cover:
                        images["fanart"] = cover.name
                        try:
                            poster = sync_local_poster(
                                connection, directory, code, prefix + "poster", cover,
                                labels=local_poster_labels(
                                    row["files"], directory,
                                    settings.get("poster_language_watermark", True),
                                    settings.get("poster_resolution_watermark", True),
                                    settings.get("poster_year_watermark", True),
                                    release_date,
                                ),
                                poster_version=poster_generation_version(
                                    settings.get("poster_language_watermark", True),
                                    settings.get("poster_resolution_watermark", True),
                                    "top_left",
                                    settings.get("poster_year_watermark", True),
                                    release_date,
                                    language_position=settings.get("poster_language_watermark_position", "top_left"),
                                    resolution_position=settings.get("poster_resolution_watermark_position", "top_left"),
                                    year_position=settings.get("poster_year_watermark_position", "top_left"),
                                ),
                                watermark_position={
                                    "language": settings.get("poster_language_watermark_position", "top_left"),
                                    "resolution": settings.get("poster_resolution_watermark_position", "top_left"),
                                    "year": settings.get("poster_year_watermark_position", "top_left"),
                                },
                                validate_existing=refresh,
                                timings=timings,
                            )
                            if poster:
                                images["poster"] = poster.name
                        except (OSError, ValueError, sqlite3.Error) as error:
                            failed += 1
                            log_event(f"{code} 同目录海报处理失败：{error}", level="warning",
                                      event="local_cover_write_failed", subscription=performer)
                    try:
                        if dmm_code:
                            with connection:
                                connection.execute(
                                    """INSERT INTO local_video_covers(directory, code, source_id, source_url, filename, dmm_code)
                                       VALUES (?, ?, '', '', '', ?) ON CONFLICT(directory, code) DO UPDATE SET dmm_code=excluded.dmm_code
                                       WHERE dmm_code <> excluded.dmm_code""",
                                    (str(directory), code, dmm_code),
                                )
                        with artwork_step(timings, "截图核对与保存"):
                            saved, cached, errors = sync_video_screenshots(
                                connection, directory, code, urls, settings, performer, refresh,
                                prefix=prefix, timings=screenshot_timings, mteam_id=screenshot_mteam_id,
                            )
                        screenshot_saved += saved
                        screenshot_reused += cached
                        screenshot_failed += errors
                        images["screenshots"] = [path.name for _position, path, _stamp in local_screenshot_files(connection, directory, code)]
                    except (OSError, ValueError, sqlite3.Error) as error:
                        screenshot_failed += 1
                        log_debug(settings, f"{code} 截图处理失败：{error}", performer)
                with artwork_step(timings, "NFO 核对与写入"):
                    saved_nfos, errors = sync_dmm_nfos(
                        connection, row, all_records.get(subscription["id"], {}), subscription, settings, details,
                        catalog_urls, allowed_sources, artwork, actress_translations,
                    )
                nfo_updated += saved_nfos
                nfo_failed += errors
                if timings is not None:
                    elapsed = time.perf_counter() - artwork_started
                    steps = f"分步耗时：{format_artwork_timings(timings)}。"
                    if screenshot_timings:
                        steps += f"其中截图：{format_artwork_timings(screenshot_timings)}。"
                    log_event(
                        f"{code} 本地资料处理耗时 {elapsed:.2f} 秒。"
                        f"封面保存 {downloaded - before[0]} 张、复用 {reused - covers_reused_before} 张。"
                        f"截图保存 {screenshot_saved - before[1]} 张、复用 {screenshot_reused - screenshots_reused_before} 张、"
                        f"失败 {screenshot_failed - screenshots_failed_before} 张。"
                        f"NFO 更新 {saved_nfos} 个、失败 {errors} 个。"
                        + steps,
                        level="debug", event="debug_artwork", subscription=performer,
                    )
                if on_number:
                    on_number(code, downloaded - before[0], screenshot_saved - before[1], failed + screenshot_failed + nfo_failed - before[2])
        finally:
            connection.close()
    except (OSError, sqlite3.Error, RuntimeError) as error:
        log_event(f"封面检查失败：{error}", level="warning", event="local_cover_sync", subscription=performer)
        return False
    log_event(f"封面检查：保存 {downloaded} 张，复用 {reused} 张，暂无 {unavailable} 张，失败 {failed} 张。",
              level="warning" if failed else "info", event="local_cover_sync", subscription=performer)
    if screenshot_saved or screenshot_reused or screenshot_failed:
        log_event(f"截图检查：保存 {screenshot_saved} 张，复用 {screenshot_reused} 张，失败 {screenshot_failed} 张。",
                  level="warning" if screenshot_failed else "info", event="local_screenshot_sync", subscription=performer)
    if nfo_updated or nfo_failed:
        log_event(f"NFO 同步更新 {nfo_updated} 个，失败 {nfo_failed} 个。",
                  level="warning" if nfo_failed else "info", event="local_nfo_sync", subscription=performer)
    return True


def get_subscription_videos(subscription_id):
    started_at = time.perf_counter()
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    directory = subscription["download_dir"]
    sidecar_entries = {}
    videos = scan_local_releases(directory, sidecar_entries=sidecar_entries)
    video_count = sum(len(items) for items in videos.values())
    records = read_json(RECORDS_FILE, {}).get(subscription_id, {})
    rows = index_subscription_videos(subscription_id, videos, records, directory_entries=sidecar_entries)
    settings = get_settings()
    try:
        attach_local_cover_addresses(subscription_id, rows)
    except (OSError, sqlite3.Error, RuntimeError):
        pass
    if settings.get("debug_mode"):
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        log_event(f"本地影片扫描与索引耗时 {elapsed_ms:.1f} ms，共识别 {video_count} 个视频。", level="debug", event="debug_decision", subscription=subscription.get("performer", ""))
    return {"directory": directory, "video_count": video_count, "videos": rows}


def bind_subscription_video_mteam_id(subscription_id, code, file_path, mteam_id):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    code = normalize_code(code)
    if not code:
        raise AppError("番号格式无效。")
    identifier = str(mteam_id or "").strip()
    if not re.fullmatch(r"\d{5,}", identifier):
        raise AppError("M-Team ID 必须是至少 5 位数字。")
    if not isinstance(file_path, str) or not file_path or "\x00" in file_path:
        raise AppError("视频路径格式无效。")

    root = Path(subscription["download_dir"]).resolve()
    target = Path(file_path)
    if not target.is_absolute() or target.is_symlink():
        raise AppError("视频路径格式无效。")
    resolved = target.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as error:
        raise AppError("视频路径不在当前订阅目录内。") from error
    if resolved.suffix.casefold() not in VIDEO_EXTENSIONS or not resolved.is_file():
        raise AppError("视频文件不存在或格式不受支持。")

    videos = scan_local_releases(subscription["download_dir"])
    item = next((entry for entry in videos.get(code, ())
                 if Path(entry.get("path", "")).resolve() == resolved), None)
    if item is None:
        raise AppError("当前订阅中没有找到该视频文件或番号不匹配。")

    all_records = read_json(RECORDS_FILE, {})
    records = all_records.setdefault(subscription_id, {})
    record = records.setdefault(code, {"code": code})
    local_files = record.setdefault("local_files", {})
    record_path = next((key for key in local_files if Path(key).resolve() == resolved), str(resolved))
    previous = dict(local_files.get(record_path) or {})
    if str(previous.get("id") or "").isdigit():
        raise AppError("该视频已绑定 M-Team ID，请刷新列表后再操作。")
    previous["id"] = identifier
    previous["id_source"] = "manual"
    local_files[record_path] = previous
    write_json(RECORDS_FILE, all_records)
    index_subscription_videos(subscription_id, videos, records)
    log_event(
        f"{code}：手动绑定视频 {resolved.name} 到 M-Team ID {identifier}。",
        event="mteam_id_manually_bound", subscription=subscription["performer"],
    )
    return {"code": code, "path": str(resolved), "mteam_id": identifier, "message": f"已绑定 M-Team ID {identifier}。"}


def mteam_id_from_torrent_comment(comment):
    text = str(comment or "").strip()
    if re.fullmatch(r"\d{5,}", text):
        return text
    match = re.search(r"(?:https?://[^\s<>\"']+)?/detail/(\d{5,})(?:\b|/|$)", text, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"\b(?:m[- ]?team\s*(?:id)?\s*[:=#]?\s*)(\d{5,})\b", text, re.IGNORECASE)
    return match.group(1) if match else ""


def has_mteam_tracker(trackers):
    if not isinstance(trackers, list):
        return False
    for tracker in trackers:
        value = tracker.get("url", "") if isinstance(tracker, dict) else tracker
        value = str(value or "").casefold()
        if "m-team" in value or "manfuz" in value:
            return True
    return False


def repair_video_bindings(subscription_id, records, targets):
    """Read indexed per-file bindings once; older records may only have the JSON copy."""
    with closing(connect_video_database()) as database:
        indexed = {
            (code, str(Path(path).resolve())): (identifier, info_hash)
            for code, path, identifier, info_hash in database.execute(
                "SELECT code, path, mteam_id, torrent_hash FROM local_video_files WHERE subscription_id=?",
                (subscription_id,),
            )
        }
    files_by_code = {}
    bindings = {}
    for path, target in targets.items():
        code = target["code"]
        if code not in files_by_code:
            files = records.get(code, {}).get("local_files") or {}
            files_by_code[code] = {str(Path(key).resolve()): (key, value) for key, value in files.items()}
        record_path, saved = files_by_code[code].get(path, (path, {}))
        identifier, info_hash = indexed.get((code, path), ("", ""))
        bindings[path] = (record_path, saved, str(saved.get("id") or identifier or ""),
                          str(info_hash or saved.get("torrent_hash") or "").strip().lower())
    return bindings


def match_repair_hash_ids(targets, downloader, task_cache, settings, performer):
    hashes = {path: value[3] for path, value in targets.items()}
    tasks = repair_tasks_by_hash(downloader, task_cache, set(hashes.values()))
    metadata_cache = task_cache.setdefault("id_torrent_metadata", {})
    identifiers = {}
    for info_hash in tasks:
        check_requested_stop()
        try:
            if info_hash not in metadata_cache:
                metadata_cache[info_hash] = downloader.task_mteam_metadata(info_hash)
            properties, trackers = metadata_cache[info_hash]
            if has_mteam_tracker(trackers):
                identifier = mteam_id_from_torrent_comment(properties.get("comment", "") if isinstance(properties, dict) else "")
                if identifier:
                    identifiers[info_hash] = identifier
        except (AppError, OSError, AttributeError, TypeError, ValueError) as error:
            log_event(f"读取 qBittorrent 种子 {info_hash} 的注释失败：{error}", level="warning",
                      event="repair_downloader_failed", subscription=performer)
    matches = {path: identifiers[info_hash] for path, info_hash in hashes.items() if info_hash in identifiers}
    for path, info_hash in hashes.items():
        if path not in matches:
            reason = "任务不存在" if info_hash not in tasks else "未确认 M-Team Tracker 或有效种子注释"
            log_debug(settings, f"{Path(path).name}：按哈希 {info_hash} 查询，{reason}；不改用路径匹配。", performer)
    return matches


@measure_stage("match")
def match_qbittorrent_file_ids(targets, downloader, task_cache=None, progress_callback=None, settings=None, performer=""):
    """Use torrent file paths as the binding key; a number or title is only a prefilter."""
    cache = task_cache if task_cache is not None else {}
    tasks = check_task_snapshot(downloader, cache)
    file_cache = cache.setdefault("id_file_lists", {})
    metadata_cache = cache.setdefault("id_torrent_metadata", {})
    wanted_codes = {target["code"] for target in targets.values()}
    # Ancestors of all target files turn task/path overlap into one set lookup.
    target_ancestors = set(targets)
    for path in targets:
        target_ancestors.update(str(parent) for parent in Path(path).parents)
    matches, matched_hashes, ambiguous = {}, {}, set()
    checked = errors = 0
    if progress_callback:
        progress_callback("matching", 0, len(tasks), f"正在核对 {len(tasks)} 个下载任务。")
    for index, (info_hash, task) in enumerate(tasks.items(), 1):
        check_requested_stop()
        if progress_callback and (index % 25 == 0 or index == len(tasks)):
            progress_callback("matching", index, len(tasks), f"已核对 {index}/{len(tasks)} 个下载任务。")
        possible_codes = {normalize_code(task.get("name", "")), normalize_code(task.get("content_path", ""))} & wanted_codes
        content = Path(task["content_path"]).resolve() if task.get("content_path") else None
        performance_count("path_checks")
        path_overlap = content is not None and str(content) in target_ancestors
        if not possible_codes and not path_overlap:
            continue
        try:
            save_value = task.get("save_path", "")
            if not save_value or not Path(save_value).is_absolute():
                continue
            save_path = Path(save_value).resolve()
            if info_hash not in file_cache:
                file_cache[info_hash] = downloader.list_task_files(info_hash)
            else:
                performance_count("file_hits")
            task_video_paths = set()
            for file_info in file_cache[info_hash]:
                relative = str(file_info.get("name", "")).replace("\\", "/")
                if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts or Path(relative).suffix.casefold() not in VIDEO_EXTENSIONS:
                    continue
                task_video_paths.add(str((save_path / Path(relative)).resolve()))
            matched_targets = task_video_paths.intersection(targets)
            if not matched_targets:
                continue
            if info_hash not in metadata_cache:
                metadata_cache[info_hash] = downloader.task_mteam_metadata(info_hash)
            else:
                performance_count("metadata_hits")
            properties, trackers = metadata_cache[info_hash]
            checked += 1
            if not has_mteam_tracker(trackers):
                continue
            identifier = mteam_id_from_torrent_comment(properties.get("comment", "") if isinstance(properties, dict) else "")
            if not identifier:
                continue
            for path in matched_targets:
                if path in matches and matches[path] != identifier:
                    ambiguous.add(path)
                else:
                    matches[path] = identifier
                    matched_hashes[path] = info_hash
        except (AppError, OSError, TypeError, ValueError) as error:
            errors += 1
            log_debug(settings or {}, f"补全 M-Team ID 时跳过种子 {info_hash}：{error}", performer)
    return matches, matched_hashes, ambiguous, checked, errors


def bind_missing_local_mteam_ids(subscription, videos, records, downloader, task_cache=None, settings=None,
                                 *, priority_codes=(), deferred_details=None):
    targets = {}
    details = []
    for code, items in videos.items():
        local_files = records.get(code, {}).get("local_files") or {}
        existing_files = {
            os.path.normcase(os.path.realpath(path)): value
            for path, value in local_files.items() if value.get("id")
        }
        for item in items:
            path = Path(item["path"])
            path_key = str(path.resolve())
            item.pop("_id_binding_error", None)
            item.pop("_id_binding_missing", None)
            metadata = existing_files.get(os.path.normcase(os.path.realpath(path)))
            if metadata:
                item["mteam_id"] = str(metadata["id"])
                if metadata.get("metadata_complete") and metadata.get("rank"):
                    item.update({
                        "rank": list(metadata["rank"]), "rank_source": "M-Team",
                        "rank_title": metadata.get("title") or item.get("title", ""),
                    })
                elif metadata.get("binding_detail_pending"):
                    details.append(({"path": path, "code": code, "item": item}, metadata))
                continue
            targets[path_key] = {"path": path, "code": code, "item": item}
    token = (settings or {}).get("mteam_token", "")
    performer = subscription["performer"]
    if not targets:
        refresh_bound_local_details(details, token, performer, priority_codes, deferred_details)
        return
    # Lightweight downloader implementations may not expose the file/metadata API.
    file_api = downloader.downloader if isinstance(downloader, CheckDownloader) else downloader
    if not callable(getattr(file_api, "list_task_files", None)) or not callable(getattr(file_api, "task_mteam_metadata", None)):
        return
    log_event(f"发现 {len(targets)} 个本地视频未绑定 M-Team ID，正在按文件路径读取 qBittorrent 注释。", event="mteam_id_backfill_started", subscription=performer)
    try:
        matches, hashes, ambiguous, checked, errors = match_qbittorrent_file_ids(
            targets, downloader, task_cache, settings=settings, performer=performer,
        )
    except AppError as error:
        matches, hashes, ambiguous, checked, errors = {}, {}, set(), 0, 1
        log_event(f"自动补全 M-Team ID 失败：{error}；本轮保留未能核对的重复文件。", level="warning", event="mteam_id_backfill_failed", subscription=performer)
    filled = 0
    for path_key, target in targets.items():
        identifier = matches.get(path_key)
        if not identifier or path_key in ambiguous:
            item = target["item"]
            if path_key in ambiguous:
                item["_id_binding_error"] = "qBittorrent 文件匹配存在 ID 冲突"
            elif errors:
                item["_id_binding_error"] = "qBittorrent 查询有失败，无法确认此文件是否可绑定 M-Team ID"
            else:
                item["_id_binding_error"] = "未从 qBittorrent 找到可绑定的 M-Team 种子注释"
                item["_id_binding_missing"] = True
            continue
        record = records.setdefault(target["code"], {"code": target["code"]})
        local_files = record.setdefault("local_files", {})
        path_string = str(target["path"])
        # Discard grades that were not tied to this torrent ID.
        metadata = {"id": identifier, "torrent_hash": hashes[path_key], "id_source": "qbittorrent_file",
                    "binding_detail_pending": True}
        local_files[path_string] = metadata
        details.append((target, metadata))
        target["item"]["mteam_id"] = identifier
        if path_key != path_string:
            local_files.pop(path_key, None)
        filled += 1
    log_event(
        f"自动补全 M-Team ID：新增 {filled} 个，未匹配 {len(targets) - filled - len(ambiguous)} 个，匹配冲突 {len(ambiguous)} 个，读取失败 {errors} 个。",
        level="warning" if errors or ambiguous else "info", event="mteam_id_backfill", subscription=performer,
    )
    refresh_bound_local_details(details, token, performer, priority_codes, deferred_details)


def refresh_bound_local_details(details, token, performer, priority_codes=(), deferred_details=None):
    if not token:
        return
    for target, metadata in details:
        check_requested_stop()
        if deferred_details is not None and target["code"] not in priority_codes:
            deferred_details.append((target, metadata))
            continue
        path = target["path"]
        try:
            signature = path.stat()
            detail = mteam_detail(metadata["id"], token)
            enriched = enrich_candidate_from_detail({"id": metadata["id"], "code": target["code"], "title": target["item"].get("title") or path.name, "rank": [0, 0, 0]}, token, detail)
            if not metadata_is_complete(candidate_metadata(enriched)):
                raise AppError("M-Team 详情分级信息不完整")
            if not indexed_video_path(path, signature.st_size, signature.st_mtime_ns):
                raise AppError("本地文件在分级核对期间发生变化")
            metadata.update({**candidate_metadata(enriched), "size": signature.st_size, "mtime_ns": signature.st_mtime_ns, "rank_version": LOCAL_MTEAM_RANK_VERSION})
            target["item"].update({
                "rank": list(enriched["rank"]), "rank_source": "M-Team",
                "rank_title": enriched.get("title") or target["item"].get("title", ""),
            })
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except (AppError, OSError) as error:
            target["item"]["_id_binding_error"] = f"ID 已绑定，但分级核对失败：{error}"
            log_event(f"{target['code']}：已绑定 {path.name} 的 M-Team ID {metadata['id']}，分级核对失败：{error}", level="warning", event="mteam_id_backfill_failed", subscription=performer)
        metadata.pop("binding_detail_pending", None)


def backfill_subscription_mteam_ids(subscription_id, downloader=None, progress_callback=None):
    def progress(phase, completed, total, message):
        if progress_callback:
            progress_callback({"phase": phase, "completed": completed, "total": total, "message": message})

    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    downloader = downloader or Downloader(get_settings()["downloader"])
    if downloader.config.get("type") != "qbittorrent":
        raise AppError("补全 M-Team ID 目前需要使用 qBittorrent，因为 ID 保存在种子注释中。")

    directory = subscription["download_dir"]
    progress("scan", 0, 0, "正在扫描本地视频。")
    videos = scan_local_releases(directory)
    records_by_subscription = read_json(RECORDS_FILE, {})
    records = records_by_subscription.setdefault(subscription_id, {})
    database = connect_video_database()
    try:
        saved_ids = {
            str(path): str(identifier or "")
            for path, identifier in database.execute(
                "SELECT path, mteam_id FROM local_video_files WHERE subscription_id = ?", (subscription_id,)
            ).fetchall()
        }
    finally:
        database.close()

    targets = {}
    missing_count = 0
    for code, items in videos.items():
        record = records.get(code, {})
        local_files = record.get("local_files") or {}
        for item in items:
            path = Path(item["path"])
            path_key = str(path.resolve())
            per_file = local_files.get(str(path)) or local_files.get(path_key) or {}
            existing_id = per_file.get("id", "")
            if not existing_id and len(items) == 1:
                existing_id = (record.get("mteam_metadata") or {}).get("id", "")
            if not existing_id:
                existing_id = saved_ids.get(str(path), saved_ids.get(path_key, ""))
                if existing_id:
                    records.setdefault(code, record)
                    record.setdefault("local_files", {}).setdefault(str(path), {}).setdefault("id", existing_id)
            if not existing_id:
                missing_count += 1
            # Revalidate duplicate-number files even when an older release filled
            # the same ID into them. An exact torrent/file binding is authoritative.
            if not existing_id or len(items) > 1:
                targets[path_key] = {"path": path, "code": code, "existing_id": str(existing_id or "")}
    if not targets:
        write_json(RECORDS_FILE, records_by_subscription)
        index_subscription_videos(subscription_id, videos, records)
        summary = {"filled": 0, "already_present": sum(len(items) for items in videos.values()), "ambiguous": 0, "checked": 0, "errors": 0}
        progress("completed", 1, 1, "本地视频均已有 M-Team ID。")
        log_event("本地视频均已有 M-Team ID，无需补全。", event="mteam_id_backfill", subscription=subscription["performer"])
        return summary

    progress("downloader", 0, 0, "正在读取 qBittorrent 任务列表。")
    matches, matched_hashes, ambiguous, checked, errors = match_qbittorrent_file_ids(
        targets, downloader, progress_callback=progress, settings=get_settings(), performer=subscription["performer"],
    )

    filled = 0
    corrected = 0
    verified = 0
    token = get_settings().get("mteam_token", "")
    total_matches = len(matches)
    for index, (path_key, identifier) in enumerate(matches.items(), 1):
        if path_key in ambiguous:
            continue
        target = targets[path_key]
        record = records.setdefault(target["code"], {})
        local_files = record.setdefault("local_files", {})
        path_string = str(target["path"])
        previous = local_files.get(path_string) or local_files.get(path_key) or {}
        old_identifier = target["existing_id"]
        if old_identifier and old_identifier != identifier:
            corrected += 1
            # A changed ID invalidates all metadata and subtitle checks for the old torrent.
            per_file = {}
            log_event(f"{target['code']}：已修正 {target['path'].name} 的 M-Team ID（{old_identifier} → {identifier}）。", event="mteam_id_backfill_corrected", subscription=subscription["performer"])
        else:
            per_file = dict(previous)
        per_file.update({"id": identifier, "torrent_hash": matched_hashes[path_key], "id_source": "qbittorrent_file"})
        local_files[path_string] = per_file
        if path_key != path_string:
            local_files.pop(path_key, None)
        write_json(RECORDS_FILE, records_by_subscription)
        if token and (old_identifier != identifier or not per_file.get("metadata_complete")):
            try:
                detail = mteam_detail(identifier, token)
                enriched = enrich_candidate_from_detail(
                    {"id": identifier, "code": target["code"], "title": target["path"].name, "rank": [0, 0, 0]},
                    token, detail,
                )
                per_file.update(candidate_metadata(enriched))
            except MTeamRateLimitError:
                raise
            except AppError as error:
                log_debug(get_settings(), f"已补全 {target['code']} 的 M-Team ID {identifier}，但详情信息读取失败：{error}", subscription["performer"])
        if not old_identifier:
            filled += 1
        verified += 1
        progress("details", index, total_matches, f"已核对 {verified} 个文件：新增 {filled} 个 ID，修正 {corrected} 个 ID。")
    for index, (code, items) in enumerate(videos.items(), 1):
        record = records.get(code)
        if record and token:
            progress("subtitles", index, len(videos), f"正在检查字幕信息（{index}/{len(videos)}）：{code}。")
            _download_existing_local_subtitles(code, items, record, token, subscription["performer"])
    write_json(RECORDS_FILE, records_by_subscription)
    index_subscription_videos(subscription_id, videos, records)
    summary = {"filled": filled, "corrected": corrected, "verified": verified, "already_present": sum(len(items) for items in videos.values()) - missing_count, "ambiguous": len(ambiguous), "checked": checked, "errors": errors}
    log_event(
        f"M-Team ID 补全完成：新增 {filled} 个，修正 {corrected} 个，已有 ID {summary['already_present']} 个，候选冲突 {summary['ambiguous']} 个，已验证 {checked} 个种子，读取失败 {errors} 个。",
        event="mteam_id_backfill", subscription=subscription["performer"],
    )
    progress("completed", 1, 1, "M-Team ID 补全完成。")
    return summary


def get_subscription_video_subtitle(subscription_id, code):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    code = normalize_code(code)
    if not code:
        raise AppError("番号格式无效。")
    all_records = read_json(RECORDS_FILE, {})
    records = all_records.get(subscription_id, {})
    record = records.get(code)
    if not record:
        raise AppError("该订阅中没有此番号的记录。")
    metadata = record.get("mteam_metadata") or {}
    cached = str(metadata.get("subtitle") or metadata.get("smallDescr") or metadata.get("small_descr") or "")
    release = record.get("pending") or record.get("current") or {}
    title = str(metadata.get("title") or release.get("title") or "")
    if cached or metadata.get("subtitle_checked"):
        return {"subtitle": subtitle_display_text(cached, title)}
    identifier = metadata.get("id") or release.get("id")
    if not identifier or not str(identifier).isdigit():
        return {"subtitle": subtitle_display_text(cached, title)}
    detail = mteam_detail(identifier, get_settings().get("mteam_token", ""))
    subtitle = str(next((detail.get(key) for key in ("smallDescr", "small_descr", "subtitle", "subTitle") if detail.get(key)), "") or "")
    title = title or str(next((detail.get(key) for key in ("name", "title") if detail.get(key)), "") or "")
    record["mteam_metadata"] = {**metadata, "id": str(identifier), "title": title, "subtitle": subtitle, "subtitle_checked": True}
    write_json(RECORDS_FILE, all_records)
    return {"subtitle": subtitle_display_text(subtitle, title)}


def read_repair_jobs():
    return read_json(DATA_ROOT / "repair-jobs.json", {})


def save_repair_job(job):
    with file_lock(DATA_ROOT / "repair-jobs.lock"):
        jobs = read_repair_jobs()
        jobs[job["job_id"]] = job
        finished = [key for key, value in jobs.items() if value.get("state") in ("completed", "failed", "cancelled")]
        for key in finished[:-30]:
            jobs.pop(key, None)
        write_json(DATA_ROOT / "repair-jobs.json", jobs)


def public_repair_job(job):
    result = {key: value for key, value in job.items()
              if key not in ("targets", "detail_cache", "detail_errors", "image_results", "archive_plans", "image_current_code", "log_round_started")}
    if job.get("state") in ("queued", "running"):
        result["image_progress"] = {
            "current_code": job.get("image_current_code", "") if job.get("phase") == "images" else "",
            "results": {code: entry["errors"] for code, entry in job.get("image_results", {}).items()},
        }
    cooldown = read_json(MTEAM_LIMIT_FILE, {})
    if job.get("state") == "running" and cooldown.get("repair_job_id") == job["job_id"] and cooldown.get("retry_at", 0) > time.time():
        result.update({"phase": "waiting_retry", "retry_at": cooldown["retry_at"],
                       "retry_in": max(0, int(float(cooldown["retry_at"]) - time.time() + 0.999)),
                       "message": "M-Team 限流，冷却后继续修复当前文件。"})
    return result


def list_repair_jobs(subscription_id=None):
    jobs = read_repair_jobs().values()
    if subscription_id:
        jobs = (job for job in jobs if job.get("subscription_id") == subscription_id)
    return [public_repair_job(job) for job in jobs if job.get("state") in ("queued", "running", "completed", "failed", "cancelled")]


def queue_data_repair(subscription_id, file_path="", code=""):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    if not get_settings().get("mteam_token"):
        raise AppError("请先配置 M-Team 存取令牌。")
    if file_path:
        root = Path(subscription["download_dir"]).resolve()
        target = Path(file_path).resolve()
        try:
            target.relative_to(root)
        except ValueError as error:
            raise AppError("视频路径不在当前订阅目录内。") from error
        if not target.is_file() or target.is_symlink() or target.suffix.casefold() not in VIDEO_EXTENSIONS:
            raise AppError("视频文件不存在或格式不受支持。")
        if not normalize_code(code):
            raise AppError("番号格式无效。")
        file_path = str(target)
    with file_lock():
        jobs = read_repair_jobs()
        active = [value for value in jobs.values() if value.get("subscription_id") == subscription_id and value.get("state") in ("queued", "running")]
        for job in active:
            if job.get("path", "") == file_path or (file_path and not job.get("path")):
                return public_repair_job(job)
        if active and not file_path:
            raise AppError("此订阅仍有单视频修复任务，请等待完成后再修复全部数据。")
        requests = read_scan_requests()
        if len(requests) >= 100:
            raise AppError("后台任务队列已满，请稍后重试。")
        job = {"job_id": uuid.uuid4().hex, "subscription_id": subscription_id, "performer": subscription["performer"],
               "path": file_path, "code": normalize_code(code) if file_path else "", "scope": "file" if file_path else "subscription",
               "state": "queued", "phase": "queued", "completed": 0, "total": 0, "queued_at": now_iso(),
               "message": "数据修复已排队，等待后台处理。", "outcomes": {}, "errors": []}
        save_repair_job(job)
        requests.append({"action": "repair_data", "job_id": job["job_id"], "subscription_id": subscription_id, "created_at": now_iso()})
        write_json(REQUEST_FILE, requests)
    log_event("数据修复已加入后台队列。", event="repair_queued", subscription=subscription["performer"])
    return public_repair_job(job)


def repair_has_not_started(job):
    return job.get("state") == "queued" and not (job.get("started_at") or job.get("log_round_started"))


def pending_mteam_retry(cooldown):
    return bool(cooldown.get("retry_at") and cooldown.get("resume", True))


def priority_repair_id(cooldown):
    return cooldown.get("repair_job_id") if pending_mteam_retry(cooldown) else None


def queue_check_entry(request, names, *, state="queued"):
    subscription_id = request.get("subscription_id", "")
    return {
        "id": request["queue_id"] if state == "queued" else request["run_id"], "type": "check",
        "scope": "subscription" if subscription_id else "all", "subscription_id": subscription_id,
        "performer": (request.get("performer") or names.get(subscription_id, "已删除的订阅")) if subscription_id else "",
        "queued_at": request.get("created_at", ""), "started_at": request.get("started_at", ""),
        "completed_at": request.get("completed_at", ""), "trigger": request.get("trigger", ""),
        "state": state, "can_cancel": state == "queued", "can_sort": state == "queued",
    }


def queue_repair_entry(job):
    path = job.get("path")
    state = job["state"]
    if state == "running" and job.get("phase") == "waiting_retry":
        state = "waiting_retry"
    elif state == "queued" and not repair_has_not_started(job):
        state = "resuming"
    return {
        "id": job["job_id"], "type": "repair", "scope": "file" if path else "subscription",
        "subscription_id": job["subscription_id"], "performer": job["performer"],
        "code": job.get("code", ""), "filename": Path(path).name if path else "",
        "queued_at": job.get("queued_at", ""), "started_at": job.get("started_at", ""),
        "completed_at": job.get("completed_at", ""), "state": state, "can_cancel": state == "queued",
        "can_sort": state in ("queued", "resuming"),
    }


def queue_history_cutoff():
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).isoformat(timespec="seconds")


def save_completed_queue_task(entry):
    try:
        with closing(connect_log_database()) as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO completed_queue_tasks(id, completed_at, entry_json) VALUES (?, ?, ?)",
                (entry["id"], entry["completed_at"], json.dumps(entry, ensure_ascii=False)),
            )
            connection.execute("DELETE FROM completed_queue_tasks WHERE completed_at < ?", (queue_history_cutoff(),))
    except (sqlite3.Error, OSError) as error:
        print(f"AVSubscribe: cannot save completed task {entry['id']}: {error}", file=sys.stderr)


def completed_queue_tasks(status, jobs, names):
    cutoff = queue_history_cutoff()
    with closing(connect_log_database()) as connection:
        history = {identifier: json.loads(entry) for identifier, entry in connection.execute(
            """SELECT id, entry_json FROM completed_queue_tasks WHERE completed_at >= ?
               ORDER BY completed_at DESC, rowid DESC""", (cutoff,),
        )}
    # Older installations retain the latest check and a limited number of repair jobs.
    if status.get("state") == "completed" and status.get("run_id") and status.get("completed_at", "") >= cutoff:
        history.setdefault(status["run_id"], queue_check_entry(status, names, state="completed"))
    for job in jobs.values():
        if job.get("state") == "completed" and job.get("completed_at", "") >= cutoff:
            history.setdefault(job["job_id"], queue_repair_entry(job))
    return sorted(history.values(), key=lambda task: task["completed_at"], reverse=True)


def list_task_queue():
    names = {item["id"]: item["performer"] for item in list_subscriptions()}
    with file_lock():
        requests = read_scan_requests()
        if assign_check_queue_ids(requests):
            save_scan_requests(requests)
        jobs = read_repair_jobs()
        status = read_json(STATUS_FILE, {})
        cooldown = read_json(MTEAM_LIMIT_FILE, {})
    retry_job_id = priority_repair_id(cooldown)
    items = []
    for request in requests:
        if is_check_request(request):
            items.append(queue_check_entry(request, names))
        elif request.get("action") == "repair_data":
            job = jobs.get(request.get("job_id"), {})
            if job.get("state") == "queued" and job["job_id"] != retry_job_id:
                items.append(queue_repair_entry(job))
    active = []
    if status.get("run_id") and status.get("state") in ("running", "waiting_retry"):
        active.append(queue_check_entry(status, names, state=status["state"]))
    for job in jobs.values():
        if job.get("state") == "running":
            active.append(queue_repair_entry(public_repair_job(job)))
        elif job.get("state") == "queued" and job["job_id"] == retry_job_id:
            state = "waiting_retry" if float(cooldown["retry_at"]) > time.time() else "running"
            active.append(queue_repair_entry({**job, "state": "running", "phase": state}))
    completed = completed_queue_tasks(status, jobs, names)
    completed_ids = {task["id"] for task in completed}
    return {
        "items": [task for task in items if task["id"] not in completed_ids],
        "active": [task for task in active if task["id"] not in completed_ids], "completed": completed,
    }


def reorder_queued_tasks(payload):
    order = payload.get("order") if isinstance(payload, dict) else None
    if (not isinstance(order, list) or len(order) > 100
            or not all(isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{32}", identifier) for identifier in order)
            or len(set(order)) != len(order)):
        raise AppError("任务队列顺序无效。")
    with file_lock():
        requests = read_scan_requests()
        assigned_ids = assign_check_queue_ids(requests)
        jobs = read_repair_jobs()
        retry_job_id = priority_repair_id(read_json(MTEAM_LIMIT_FILE, {}))
        movable = {}
        for index, request in enumerate(requests):
            if is_check_request(request):
                movable[request["queue_id"]] = index
            elif request.get("action") == "repair_data":
                identifier = request.get("job_id")
                if identifier != retry_job_id and jobs.get(identifier, {}).get("state") == "queued":
                    movable[identifier] = index
        if movable.keys() != set(order):
            raise TaskQueueConflict("等待队列已变化，请刷新后重新排序。")
        if list(movable) != order:
            sorted_requests = [requests[movable[identifier]] for identifier in order]
            for index, request in zip(movable.values(), sorted_requests):
                requests[index] = request
            save_scan_requests(requests)
        elif assigned_ids:
            save_scan_requests(requests)
    return {"order": order}


def cancel_queued_task(identifier):
    if not re.fullmatch(r"[0-9a-f]{32}", identifier):
        raise AppError("无效的队列任务 ID。")
    names = {item["id"]: item["performer"] for item in list_subscriptions()}
    conflict = "任务已开始或已离开队列。"
    job = None
    with file_lock():
        requests = read_scan_requests()
        request = next((item for item in requests if (
            item.get("queue_id") == identifier if is_check_request(item)
            else item.get("action") == "repair_data" and item.get("job_id") == identifier
        )), None)
        if request is None:
            raise TaskQueueConflict(conflict)
        if is_check_request(request):
            subscription_id = request.get("subscription_id", "")
            performer = names.get(subscription_id, "")
            message = "已取消待执行的订阅检查。" if subscription_id else "已取消待执行的全局检查。"
            event = "check_queue_cancelled"
        else:
            job = read_repair_jobs().get(identifier, {})
            if not repair_has_not_started(job) or identifier == priority_repair_id(read_json(MTEAM_LIMIT_FILE, {})):
                raise TaskQueueConflict(conflict)
            performer = job["performer"]
            scope = f"单文件修复 · {Path(job['path']).name}" if job.get("path") else "整订阅修复"
            message = f"已取消待执行的{scope}。"
            event = "repair_cancelled"
            job.update(state="cancelled", phase="cancelled", completed_at=now_iso(), message=message)
            # A restart must not recover this job even if the queue rewrite is interrupted.
            save_repair_job(job)
        requests.remove(request)
        save_scan_requests(requests)
    log_event(message, event=event, subscription=performer)
    result = {"id": identifier, "state": "cancelled", "message": message, "status": get_status()}
    if job is not None:
        result["job"] = public_repair_job(job)
    return result


def plan_video_archive(root, videos, downloader, task_cache, records, *, repair_subscription_id=None):
    targets = {}
    ancestors = {}
    skipped = []
    for code, items in videos.items():
        check_requested_stop()
        try:
            destination = Path(release_download_directory(str(root), code))
        except AppError as error:
            skipped.extend(f"{Path(item['path']).name}：{error}" for item in items)
            continue
        for item in items:
            video = Path(item["path"])
            if video.is_symlink() or not video.is_file():
                continue
            video = video.resolve()
            if not video.is_relative_to(root) or video.is_relative_to(destination):
                continue
            signature = video.stat()
            targets[video] = {"code": code, "size": signature.st_size, "mtime_ns": signature.st_mtime_ns}
            for parent in video.parents:
                ancestors.setdefault(parent, set()).add(video)
    if not targets:
        return [], skipped

    bound = {}
    if repair_subscription_id is not None:
        bindings = repair_video_bindings(repair_subscription_id, records, {str(path): item for path, item in targets.items()})
        bound = {Path(path): value[3] for path, value in bindings.items() if value[3]}
    targets_by_hash = {}
    for video, info_hash in bound.items():
        targets_by_hash.setdefault(info_hash, set()).add(video)
    tasks = repair_tasks_by_hash(downloader, task_cache, set(targets_by_hash))
    if len(bound) < len(targets):
        tasks.update(check_task_snapshot(downloader, task_cache))
    file_lists = task_cache.setdefault("id_file_lists", {})
    owners = {}
    task_destinations = {}
    blocked = {}
    for info_hash, task in tasks.items():
        check_requested_stop()
        content_value = task.get("content_path")
        save_value = task.get("save_path")
        save = Path(save_value).resolve() if save_value and Path(save_value).is_absolute() else None
        if not content_value:
            code = normalize_code(task.get("name", ""))
            covered = {video for video in ancestors.get(save, ()) if code == targets[video]["code"]}
            content = None
        elif Path(content_value).is_absolute():
            content = Path(content_value).resolve()
            covered = {content} if content in targets else ancestors.get(content)
        else:
            content, covered = None, None
        if bound:
            covered = ((covered or set()) - bound.keys()) | targets_by_hash.get(info_hash, set())
        if not covered:
            continue
        matched = covered
        relative_files = []
        if save is not None:
            try:
                if info_hash not in file_lists:
                    file_lists[info_hash] = downloader.list_task_files(info_hash)
                relative_files = [Path(str(file["name"]).replace("\\", "/")) for file in file_lists[info_hash]]
                if not relative_files or any(path.anchor or not path.parts or ".." in path.parts for path in relative_files):
                    raise ValueError("种子文件清单为空或包含无效路径。")
                matched = {(save / path).resolve() for path in relative_files}.intersection(covered)
                if content in covered and content not in matched:
                    matched, relative_files = covered, []
            except (AppError, AttributeError, OSError, TypeError, KeyError, ValueError):
                relative_files = []
        for video in matched:
            owners.setdefault(video, set()).add(info_hash)
        if not matched:
            continue
        if task.get("failed") or not task.get("complete"):
            blocked[info_hash] = f"qBittorrent 任务尚未完成或不可用（{downloader_state_label(task.get('state'))}）"
            continue
        if save is None or not relative_files:
            blocked[info_hash] = "无法确认 qBittorrent 保存路径或种子文件清单，请检查下载器路径映射"
            continue
        sources = {path: (save / path).resolve() for path in relative_files}
        task_videos = {source for path, source in sources.items() if path.suffix.casefold() in VIDEO_EXTENSIONS}
        codes = {targets[video]["code"] for video in matched}
        if task_videos != matched or len(codes) != 1:
            blocked[info_hash] = "同一种子还包含当前迁移范围外的视频"
            continue
        if any(not source.is_relative_to(root) or source != save / path for path, source in sources.items()):
            blocked[info_hash] = "种子包含订阅目录外的文件或链接"
            continue
        destination = root / codes.pop()
        # qBittorrent keeps each file's relative path under the new save directory.
        task_destinations[info_hash] = (save, destination, relative_files, matched)

    plans = []

    def relocation(video, destination):
        return {**targets[video], "old": str(video), "new": str(destination),
                "sidecars": [str(path) for path in local_video_sidecars(video)]}

    for video, target in sorted(targets.items()):
        if video not in owners:
            if info_hash := bound.get(video):
                reason = ("已绑定的 qBittorrent 任务路径与本地文件不匹配，请检查路径映射"
                          if info_hash in tasks else "按已保存哈希未找到 qBittorrent 任务")
                skipped.append(f"{video.name}：{reason}，已保留原位置。")
                continue
            record = records.get(target["code"], {})
            local_files = record.get("local_files") or {}
            tracked = (local_files.get(str(video)) or {}).get("torrent_hash")
            if tracked and str(tracked).lower() in tasks:
                skipped.append(f"{video.name}：已绑定的 qBittorrent 任务路径与本地文件不匹配，请检查路径映射。")
                continue
            plans.append({"entries": [relocation(video, root / target["code"] / video.name)]})
    for info_hash, (save, destination, files, matched) in task_destinations.items():
        if any(owners[video] != {info_hash} for video in matched):
            continue
        plans.append({"hash": info_hash, "save_path": str(save), "location": str(destination),
                      "files": [str(destination / path) for path in files],
                      "entries": [relocation(video, destination / video.relative_to(save)) for video in sorted(matched)]})
    planned = {entry["old"] for plan in plans for entry in plan["entries"]}
    for video, hashes in owners.items():
        if str(video) not in planned:
            reason = "多个 qBittorrent 任务同时使用种子中的文件"
            if len(hashes) == 1:
                reason = blocked.get(next(iter(hashes)), reason)
            skipped.append(f"{video.name}：{reason}，已保留原位置。")
    return plans, skipped


def archive_local_files(pairs):
    linked = []
    try:
        for source, target in pairs:
            if source.is_symlink() or target.is_symlink():
                raise AppError(f"文件路径是符号链接：{source.name}。")
            if target.exists():
                if not source.samefile(target):
                    raise AppError(f"目标已存在同名文件：{target.name}。")
            else:
                os.link(source, target)
                linked.append(target)
    except (AppError, OSError):
        for target in linked:
            target.unlink(missing_ok=True)
        raise
    for source, _target in pairs:
        source.unlink(missing_ok=True)


def apply_video_archive_plan(plan, subscription, downloader, persist):
    root = Path(subscription["download_dir"]).resolve()
    entries = plan["entries"]
    for entry in entries:
        old, new = Path(entry["old"]), Path(entry["new"])
        if new.resolve() != new or not new.is_relative_to(root / entry["code"]):
            raise AppError("番号目录路径无效。")
        if not (indexed_video_path(old, entry["size"], entry["mtime_ns"])
                or indexed_video_path(new, entry["size"], entry["mtime_ns"])):
            raise AppError(f"影片已变化或消失：{old.name}。")
        for sidecar in map(Path, entry["sidecars"]):
            target = new.with_name(sidecar.name)
            if sidecar.is_symlink() or target.is_symlink():
                raise AppError(f"配套文件路径是符号链接：{sidecar.name}。")
            if sidecar.exists() and target.exists() and not sidecar.samefile(target):
                raise AppError(f"目标已存在同名配套文件：{target.name}。")
        if new.exists() and old.exists() and not new.samefile(old):
            raise AppError(f"目标已存在同名影片：{new.name}。")

    info_hash = plan.get("hash")
    if info_hash:
        location = Path(plan["location"])
        client = downloader.downloader if isinstance(downloader, CheckDownloader) else downloader
        task = client.list_tasks([info_hash]).get(info_hash)
        if not task or task.get("failed") or not task.get("save_path"):
            raise AppError("无法核对 qBittorrent 任务当前的保存路径。")
        current_location = Path(task["save_path"]).resolve()
        original_location = Path(plan["save_path"])
        # A restarted job can safely resend a request if the task is still at its original location.
        if plan.get("requested") and task.get("complete") and current_location == original_location:
            plan["requested"] = False
        if not plan.get("requested"):
            if not task.get("complete") or current_location != original_location:
                raise AppError("qBittorrent 任务状态或保存路径已变化，请重新检查。")
            for target in map(Path, plan["files"]):
                if target.exists() or target.is_symlink() or target.resolve() != target or not target.is_relative_to(location):
                    raise AppError(f"种子目标文件冲突：{target.name}。")
            # Persist intent before calling qBittorrent so an interrupted job can recover.
            plan["requested"] = True
            persist()
            downloader.set_location(info_hash, plan["location"])
        started = time.monotonic()
        while True:
            task = client.list_tasks([info_hash]).get(info_hash)
            if not task or task.get("failed"):
                raise AppError("qBittorrent 任务消失或报告移动失败。")
            moving = task.get("state") == "moving"
            if not moving and task.get("save_path") and Path(task["save_path"]).resolve() == location:
                if all(not Path(entry["old"]).exists() and
                       indexed_video_path(entry["new"], entry["size"], entry["mtime_ns"]) for entry in entries):
                    break
            if STOP_SCHEDULER:
                raise MTeamRequestInterrupted("后台调度器正在停止，影片归档等待恢复。")
            if time.monotonic() >= started + (120 if moving else 15):
                raise AppError("qBittorrent 尚未完成移动，请等待下载器完成后再修复。")
            time.sleep(0.5)
    for entry in entries:
        old, new = Path(entry["old"]), Path(entry["new"])
        if not info_hash:
            new.parent.mkdir(parents=True, exist_ok=True)
        pairs = [(sidecar, new.with_name(sidecar.name)) for sidecar in map(Path, entry["sidecars"]) if sidecar.exists()]
        if not info_hash and old.exists():
            pairs.append((old, new))
        archive_local_files(pairs)


def update_archived_video_records(all_records, entry):
    old, new = entry["old"], entry["new"]
    for subscription_records in all_records.values():
        record = subscription_records.get(entry["code"], {})
        files = record.get("local_files", {})
        old_key = next((path for path in files if str(Path(path).resolve()) == old), None)
        if old_key:
            files.setdefault(new, files[old_key])
            del files[old_key]
        for release in (record.get("current"), record.get("pending")):
            if not release:
                continue
            if "local_paths" in release:
                release["local_paths"] = [new if str(Path(path).resolve()) == old else path for path in release["local_paths"]]
            if release.get("verified_local_path") and str(Path(release["verified_local_path"]).resolve()) == old:
                release["verified_local_path"] = new


@measure_stage("archive")
def archive_subscription_videos(subscription, videos, downloader, task_cache, all_records, job=None, progress=None):
    performer = subscription["performer"]
    root = Path(subscription["download_dir"]).resolve()
    repair_job = job
    if job is None:
        job = {}

    def persist():
        if repair_job is not None:
            save_repair_job(repair_job)

    if "archive_plans" not in job:
        try:
            plans, warnings = plan_video_archive(
                root, videos, downloader, task_cache, all_records.get(subscription["id"], {}),
                repair_subscription_id=subscription["id"] if repair_job is not None else None,
            )
        except (AppError, OSError) as error:
            plans, warnings = [], [f"无法核对影片归档路径：{error}"]
        job["archive_plans"] = plans
        job["archive_failed"] = len(warnings)
        for message in warnings:
            log_event(message, level="warning", event="repair_archive_skipped", subscription=performer)
        persist()
    plans = job["archive_plans"]
    if plans and progress:
        progress("archive", 0, len(plans), "正在将已有影片归档到番号目录。")
    elif plans:
        log_event(f"正在将 {len(plans)} 组已有影片归档到番号目录。", event="repair_archive_started", subscription=performer)
    if plans:
        database = connect_video_database()
    else:
        database = None
    try:
        for index, plan in enumerate(plans, 1):
            if not plan.get("done"):
                check_requested_stop()
                if STOP_SCHEDULER:
                    raise MTeamRequestInterrupted("后台调度器正在停止，影片归档等待恢复。")
                try:
                    apply_video_archive_plan(plan, subscription, downloader, persist)
                    with database:
                        for entry in plan["entries"]:
                            update_archived_video_records(all_records, entry)
                            database.execute("UPDATE OR IGNORE local_video_files SET path=? WHERE code=? AND path=?",
                                             (entry["new"], entry["code"], entry["old"]))
                    write_json(RECORDS_FILE, all_records)
                    job["archived"] = job.get("archived", 0) + len(plan["entries"])
                    for entry in plan["entries"]:
                        if entry["old"] == job.get("path"):
                            job["archived_path"] = entry["new"]
                except MTeamRequestInterrupted:
                    raise
                except (AppError, OSError, sqlite3.Error) as error:
                    job["archive_failed"] += len(plan["entries"])
                    log_event(f"{plan['entries'][0]['code']} 归档未完成：{error}", level="warning",
                              event="repair_archive_failed", subscription=performer)
                plan["done"] = True
            if progress:
                progress("archive", index, len(plans), f"已处理 {index}/{len(plans)} 组影片归档。")
    finally:
        if database is not None:
            database.close()
    # Discard the pre-move task paths and cached local scan.
    if any(plan.get("hash") for plan in plans):
        task_cache.clear()
    if plans:
        invalidate_local_scans(str(root))
    if plans or job["archive_failed"]:
        log_event(f"影片归档完成：已迁移 {job.get('archived', 0)} 个，未迁移 {job['archive_failed']} 个。",
                  level="warning" if job["archive_failed"] else "info", event="repair_archive_completed", subscription=performer)
    return bool(plans)


def repair_subscription_data(job, downloader=None):
    subscription = next((item for item in list_subscriptions() if item.get("id") == job["subscription_id"]), None)
    if subscription is None:
        raise AppError("订阅已删除，无法继续修复。")
    settings = get_settings()
    token = settings.get("mteam_token", "")
    if not token:
        raise AppError("请先配置 M-Team 存取令牌。")
    performer = subscription["performer"]

    def progress(phase, completed, total, message):
        changed = job.get("phase") != phase
        job.update({"phase": phase, "completed": completed, "total": total, "message": message, "updated_at": now_iso()})
        save_repair_job(job)
        if changed:
            log_event(message, event="repair_progress", subscription=performer)

    def problem(path, message, state="failed"):
        job.setdefault("outcomes", {}).setdefault(path, {})["state"] = state
        job["outcomes"][path]["message"] = message
        job.setdefault("errors", []).append(f"{Path(path).name}：{message}")
        job["errors"] = job["errors"][-100:]
        log_event(f"{Path(path).name}：{message}", level="warning", event="repair_file_failed", subscription=performer)

    scan_started = time.perf_counter()
    log_event(
        f"修复阶段开始：扫描本地目录 {subscription['download_dir']}。",
        event="repair_scan_started", subscription=performer,
    )
    progress("scan", 0, 0, "正在扫描修复范围内的本地视频。")
    videos = scan_local_releases(subscription["download_dir"])
    all_records = read_json(RECORDS_FILE, {})
    records = all_records.setdefault(subscription["id"], {})
    downloader = downloader or Downloader(settings["downloader"])
    task_cache = {}
    if "targets" not in job:
        archive_videos = videos
        if job.get("path"):
            code = job["code"]
            archive_videos = {code: [item for item in videos.get(code, ()) if str(Path(item["path"]).resolve()) == job["path"]]}
        if archive_subscription_videos(subscription, archive_videos, downloader, task_cache, all_records, job, progress):
            videos = scan_local_releases(subscription["download_dir"])
    scanned = {str(Path(item["path"]).resolve()): {"code": code, "item": item} for code, items in videos.items() for item in items}
    log_event(
        f"修复阶段完成：目录扫描识别 {len(scanned)} 个视频、{len(videos)} 个番号，耗时 {time.perf_counter() - scan_started:.2f} 秒。",
        event="repair_scan_completed", subscription=performer,
    )
    if "targets" not in job:
        selected_path = job.get("archived_path") or job.get("path")
        selected = {path: value for path, value in scanned.items() if not selected_path or path == selected_path}
        if selected_path and (not selected or selected[selected_path]["code"] != job.get("code")):
            raise AppError("当前订阅中没有找到该视频文件或番号不匹配。")
        job["targets"] = {path: {"code": value["code"], "size": Path(path).stat().st_size, "mtime_ns": Path(path).stat().st_mtime_ns} for path, value in selected.items()}
        save_repair_job(job)
    targets = job["targets"]
    job.setdefault("outcomes", {})
    if not job.get("ids_checked"):
        match_started = time.perf_counter()
        log_event(
            f"修复阶段开始：核对 {len(targets)} 个目标文件的 M-Team ID。",
            event="repair_matching_started", subscription=performer,
        )
        progress("matching", 0, len(targets), "正在逐文件核对 qBittorrent 注释中的 M-Team ID。")
        bindings = repair_video_bindings(subscription["id"], records, targets)
        by_hash = {path: binding for path, binding in bindings.items() if binding[3]}
        by_path = {path: value for path, value in targets.items() if path not in by_hash}
        log_event(f"qBittorrent 核对方式：{len(by_hash)} 个文件按已保存哈希查询，{len(by_path)} 个无哈希文件按路径匹配。",
                  event="repair_progress", subscription=performer)
        matches, hashes, ambiguous = {}, {}, set()

        def report_downloader_error(error):
            message = f"qBittorrent 查询失败，将沿用已有逐文件 ID：{error}"
            job.setdefault("errors", []).append(message)
            log_event(message, level="warning", event="repair_downloader_failed", subscription=performer)

        if by_hash:
            try:
                matches.update(match_repair_hash_ids(by_hash, downloader, task_cache, settings, performer))
                hashes.update((path, by_hash[path][3]) for path in matches)
            except (AppError, OSError) as error:
                report_downloader_error(error)
        if by_path:
            try:
                path_matches, path_hashes, ambiguous, _checked, _errors = match_qbittorrent_file_ids(
                    by_path, downloader, task_cache=task_cache, progress_callback=progress,
                    settings=settings, performer=performer,
                )
                matches.update(path_matches)
                hashes.update(path_hashes)
            except (AppError, OSError) as error:
                report_downloader_error(error)

        for path, target in targets.items():
            files = records.setdefault(target["code"], {"code": target["code"]}).setdefault("local_files", {})
            saved_key, previous, old_id, stored_hash = bindings[path]
            outcome = job["outcomes"].setdefault(path, {})
            if path in ambiguous:
                problem(path, "多个种子对该文件给出不同 ID，保留原数据并跳过。", "skipped")
                continue
            manual_id = old_id if previous.get("id_source") == "manual" else ""
            identifier = manual_id or str(matches.get(path) or old_id)
            if not identifier.isdigit():
                reason = "未能从已绑定的种子确认 M-Team ID" if stored_hash else "未按路径匹配到种子"
                problem(path, f"{reason}，且没有逐文件 M-Team ID，已跳过。", "skipped")
                continue
            updated = dict(previous) if identifier == old_id else {}
            updated["id"] = identifier
            if info_hash := hashes.get(path) or stored_hash:
                updated["torrent_hash"] = info_hash
            if path in matches and not manual_id:
                updated.update({"torrent_hash": hashes[path], "id_source": "qbittorrent_file"})
            files[saved_key] = updated
            target.update({"id": identifier, "record_path": saved_key})
            outcome.update({"filled": not old_id, "corrected": bool(old_id and old_id != identifier), "state": "pending"})
            if outcome["corrected"]:
                log_event(f"{target['code']}：已修正逐文件 ID {old_id} → {identifier}。", event="repair_id_corrected", subscription=performer)
        write_json(RECORDS_FILE, all_records)
        job["ids_checked"] = True
        save_repair_job(job)
        identified = sum(bool(value.get("id")) for value in targets.values())
        log_event(
            f"修复阶段完成：ID 核对 {len(targets)} 个文件，取得 {identified} 个可用 ID，耗时 {time.perf_counter() - match_started:.2f} 秒。",
            event="repair_matching_completed", subscription=performer,
        )
    detail_cache = job.setdefault("detail_cache", {})
    detail_errors = job.setdefault("detail_errors", {})
    for index, (path, target) in enumerate(targets.items(), 1):
        outcome = job["outcomes"].setdefault(path, {})
        if outcome.get("state") in ("failed", "skipped", "completed"):
            continue
        try:
            actual = Path(path).stat()
            if path not in scanned or actual.st_size != target["size"] or actual.st_mtime_ns != target["mtime_ns"]:
                raise AppError("修复期间文件已变化，保留现有数据，请重新执行修复。")
            identifier = target["id"]
            code = target["code"]
            item = scanned[path]["item"]
            record = records[code]
            files = record["local_files"]
            saved_key = target["record_path"]
            if not outcome.get("details_done"):
                log_event(
                    f"正在读取影片详情：{code}，M-Team ID {identifier}，文件 {index}/{len(targets)}。",
                    event="repair_detail_started", subscription=performer,
                )
                progress("details", index - 1, len(targets), f"正在刷新 {index}/{len(targets)}：{code} 的信息与 MediaInfo。")
                if identifier in detail_errors:
                    raise AppError(detail_errors[identifier])
                if identifier not in detail_cache:
                    try:
                        detail = mteam_detail(
                            identifier, token, force_refresh=not settings["repair_use_api_cache"],
                        )
                        enriched = enrich_candidate_from_detail({"id": identifier, "code": code,
                            "title": detail.get("name") or detail.get("title") or code, "rank": [0, 0, 0]}, token, detail)
                        detail_cache[identifier] = candidate_metadata(enriched)
                    except MTeamRateLimitError:
                        raise
                    except MTeamRequestInterrupted:
                        raise
                    except AppError as error:
                        detail_errors[identifier] = str(error)
                        save_repair_job(job)
                        raise
                    save_repair_job(job)
                previous = files.get(saved_key, {})
                refreshed = detail_cache[identifier]
                files[saved_key] = {**previous, **refreshed, "size": actual.st_size,
                    "mtime_ns": actual.st_mtime_ns, "rank_version": LOCAL_MTEAM_RANK_VERSION}
                if previous.get("dmm_code") and not refreshed.get("dmm_code"):
                    files[saved_key]["dmm_code"] = previous["dmm_code"]
                write_json(RECORDS_FILE, all_records)
                outcome["details_done"] = True
                save_repair_job(job)
                log_event(
                    f"影片详情已保存：{code}，M-Team ID {identifier}，中文等级 {detail_cache[identifier].get('rank', [0, 0, 0])[1]}。",
                    event="repair_detail_completed", subscription=performer,
                )
            metadata = files[saved_key]
            if not outcome.get("subtitles_done"):
                log_event(
                    f"正在判断字幕：{code}，中文等级 {metadata.get('rank', [0, 0, 0])[1]}，配套字幕 {'存在' if local_video_sidecars_subtitles(path) else '缺失'}。",
                    event="repair_subtitle_check", subscription=performer,
                )
                progress("subtitles", index - 1, len(targets), f"正在检查 {index}/{len(targets)}：{code} 的配套字幕。")
                if metadata.get("rank", [0, 0, 0])[1] == 1 and not local_video_sidecars_subtitles(path):
                    try:
                        result = mteam_subtitle_download(code, identifier, [Path(path)], token)
                        metadata["subtitle_check"] = {**result, "state": result["status"], "checked_epoch": time.time(),
                            "checked_at": now_iso(), "video_paths": [path], "version": SUBTITLE_CHECK_VERSION}
                        outcome["subtitle_downloaded"] = result["status"] == "downloaded"
                        log_event(f"{code} 字幕修复：" + ("已下载中文字幕。" if outcome["subtitle_downloaded"] else "未找到可下载的中文字幕。"), event="repair_subtitle", subscription=performer)
                    except MTeamRateLimitError:
                        raise
                    except (AppError, OSError) as error:
                        outcome["subtitle_failed"] = True
                        problem(path, f"信息已刷新，字幕下载失败：{error}", "partial")
                outcome["subtitles_done"] = True
                write_json(RECORDS_FILE, all_records)
            outcome["state"] = "partial" if outcome.get("subtitle_failed") else "completed"
            log_event(f"单文件修复完成：{Path(path).name}，状态 {outcome['state']}。", event="repair_file_completed", subscription=performer)
            progress("details", index, len(targets), f"已处理 {index}/{len(targets)} 个视频。")
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except (AppError, OSError) as error:
            problem(path, str(error))
            save_repair_job(job)
    invalidate_local_scans(subscription["download_dir"])
    videos = scan_local_releases(subscription["download_dir"])
    rows = index_subscription_videos(subscription["id"], videos, records)
    write_json(RECORDS_FILE, all_records)
    image_results = job.setdefault("image_results", {})
    image_targets = {
        path: target for path, target in targets.items()
        if path in scanned and job["outcomes"].get(path, {}).get("details_done")
        and job["outcomes"][path].get("state") in ("completed", "partial")
    }
    image_codes = {target["code"] for target in image_targets.values()}
    image_rows = [row for row in rows if row["code"] in image_codes and row["code"] not in image_results]
    image_failed = 0
    if image_rows:
        total_images = len(image_results) + len(image_rows)

        def start_images(code):
            job["image_current_code"] = code
            progress("images", len(image_results), total_images, f"正在核对 {code} 的封面和截图。")

        def finish_images(code, covers, screenshots, errors):
            image_results[code] = {"covers": covers, "screenshots": screenshots, "errors": errors}
            job.pop("image_current_code", None)
            progress("images", len(image_results), total_images, f"已检查 {len(image_results)}/{total_images} 个番号的封面和截图。")

        try:
            allowed_sources = {(subscription["id"], str(Path(scanned[path]["item"]["path"]))) for path in image_targets}
            if not sync_subscription_covers(subscription, image_rows, all_records, settings, refresh=True,
                                            allowed_sources=allowed_sources, on_number_started=start_images, on_number=finish_images):
                image_failed = 1
        finally:
            write_json(RECORDS_FILE, all_records)
    outcomes = list(job["outcomes"].values())
    return {"total": len(targets), "filled": sum(bool(value.get("filled")) for value in outcomes),
        "archived": job.get("archived", 0), "archive_failed": job.get("archive_failed", 0),
        "corrected": sum(bool(value.get("corrected")) for value in outcomes),
        "refreshed": sum(bool(value.get("details_done")) for value in outcomes),
        "skipped": sum(value.get("state") == "skipped" for value in outcomes),
        "failed": sum(value.get("state") in ("failed", "partial") for value in outcomes),
        "subtitles_downloaded": sum(bool(value.get("subtitle_downloaded")) for value in outcomes),
        "covers_downloaded": sum(value["covers"] for value in image_results.values()),
        "screenshots_downloaded": sum(value["screenshots"] for value in image_results.values()),
        "image_failed": image_failed + sum(value["errors"] for value in image_results.values())}


def local_video_sidecars_subtitles(path):
    return [value for value in local_video_sidecars(path) if value.suffix.casefold() in SUBTITLE_EXTENSIONS]


def run_data_repair_request(request, downloader=None):
    job = read_repair_jobs().get(request.get("job_id"))
    if not job or job.get("state") not in ("queued", "running"):
        return
    previous = {name: getattr(MTEAM_POLL_CACHE, name, None)
                for name in ("active", "performer", "repair_job_id", "execution")}
    previous["round_id"] = getattr(MTEAM_POLL_CACHE, "round_id", "")
    scope_label = f"单文件修复 · {Path(job['path']).name}" if job.get("path") else "整订阅修复"
    separator_scope = f"单文件修复 · {job['code']}" if job.get("path") else scope_label
    MTEAM_POLL_CACHE.active = {"details": {}, "options": {}}
    MTEAM_POLL_CACHE.performer = job["performer"]
    MTEAM_POLL_CACHE.repair_job_id = job["job_id"]
    MTEAM_POLL_CACHE.execution = CheckContext()
    MTEAM_POLL_CACHE.round_id = f"repair-{job['job_id']}"
    try:
        resuming = job.get("log_round_started", False)
        if not resuming:
            log_event(f"本轮修复开始 · {separator_scope}", event="run_separator", subscription=job["performer"])
            job["log_round_started"] = True
        job.update({"state": "running", "started_at": job.get("started_at") or now_iso()})
        save_repair_job(job)
        log_event(
            f"{'继续' if resuming else '开始'}修复数据：{scope_label}，已保存目标 {len(job.get('targets', {}))} 个。",
            event="repair_resumed" if resuming else "repair_started", subscription=job["performer"],
        )
        log_event("正在检查此修复任务是否处于 M-Team 限流冷却。", event="repair_cooldown_check", subscription=job["performer"])
        cooldown = read_json(MTEAM_LIMIT_FILE, {})
        if cooldown.get("repair_job_id") == job["job_id"] and float(cooldown.get("retry_at", 0) or 0) > time.time():
            retry_at = float(cooldown["retry_at"])
            context = check_context()
            log_event(
                f"修复任务仍在 M-Team 限流冷却中，约 {max(0, int(retry_at - time.time() + 0.999))} 秒后继续当前请求。",
                event="repair_retry_waiting", subscription=job["performer"],
            )
            while retry_at > time.time() and not STOP_SCHEDULER:
                job.update({"phase": "waiting_retry", "retry_at": retry_at, "message": "M-Team 限流冷却中，恢复后继续当前修复。"})
                save_repair_job(job)
                time.sleep(min(5, retry_at - time.time()))
            if context is not None and time.time() >= retry_at:
                context.resume_after_wait()
            if STOP_SCHEDULER:
                raise MTeamRequestInterrupted("后台调度器正在停止，修复任务保留并等待恢复。")
        summary = repair_subscription_data(job, downloader)
        job.update({"state": "completed", "phase": "completed", "summary": summary, "completed": summary["total"],
            "total": summary["total"], "completed_at": now_iso(),
            "message": f"数据修复完成：归档 {summary['archived']} 个，未归档 {summary['archive_failed']} 个。新增 ID {summary['filled']} 个，修正 {summary['corrected']} 个，刷新 {summary['refreshed']} 个，字幕下载 {summary['subtitles_downloaded']} 个，跳过 {summary['skipped']} 个，失败 {summary['failed']} 个。封面保存 {summary['covers_downloaded']} 张，截图保存 {summary['screenshots_downloaded']} 张，图片失败 {summary['image_failed']} 项。"})
        job.pop("detail_cache", None)
        job.pop("detail_errors", None)
        job.pop("archive_plans", None)
        log_event(job["message"], event="repair_completed", subscription=job["performer"])
    except MTeamRequestInterrupted as error:
        job.update({"state": "queued", "message": str(error)})
    except Exception as error:
        job.update({"state": "failed", "message": f"数据修复失败：{error}", "completed_at": now_iso()})
        log_event(job["message"], level="error", event="repair_failed", subscription=job["performer"])
    finally:
        try:
            save_repair_job(job)
            if job["state"] == "completed":
                save_completed_queue_task(queue_repair_entry(job))
            if job["state"] in ("completed", "failed"):
                outcome = "完成" if job["state"] == "completed" else "失败"
                log_event(f"本轮修复结束 · {separator_scope} · {outcome}",
                          event="run_separator", subscription=job["performer"])
                if read_json(MTEAM_LIMIT_FILE, {}).get("repair_job_id") == job["job_id"]:
                    MTEAM_LIMIT_FILE.unlink(missing_ok=True)
        finally:
            for name, value in previous.items():
                setattr(MTEAM_POLL_CACHE, name, value)


def recover_data_repairs():
    with file_lock():
        jobs = read_repair_jobs()
        requests = read_scan_requests()
        requests = [item for item in requests if item.get("action") != "repair_data"
                    or jobs.get(item.get("job_id"), {}).get("state") in ("queued", "running")]
        for job in jobs.values():
            if job.get("state") not in ("queued", "running"):
                continue
            if not any(value.get("job_id") == job["job_id"] for value in requests):
                requests.append({"action": "repair_data", "job_id": job["job_id"], "subscription_id": job["subscription_id"],
                                 "created_at": job.get("queued_at", "")})
            job.update({"state": "queued", "message": "后台恢复后继续未完成的数据修复。"})
            save_repair_job(job)
        save_scan_requests(requests)


def get_subscription_video_cover(subscription_id, code, file_path):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    target = Path(str(file_path or "")).resolve()
    try:
        target.relative_to(Path(subscription["download_dir"]).resolve())
    except ValueError as error:
        raise AppError("视频路径不在当前订阅目录内。") from error
    videos = scan_local_releases(subscription["download_dir"])
    items = videos.get(normalize_code(code), [])
    if not any(Path(item["path"]).resolve() == target for item in items):
        raise AppError("当前订阅中没有找到该视频文件。")
    all_records = read_json(RECORDS_FILE, {})
    record = all_records.get(subscription_id, {}).get(code, {})
    files = record.get("local_files") or {}
    key = next((key for key in files if Path(key).resolve() == target), str(target))
    metadata = files.get(key) or (record.get("mteam_metadata") if len(items) == 1 else {}) or {}
    if metadata.get("cover_checked"):
        return {"cover_url": metadata.get("cover_url", ""), "cover_checked": True}
    identifier = str(metadata.get("id", ""))
    token = get_settings().get("mteam_token", "")
    if not identifier.isdigit() or not token:
        raise AppError("缺少逐文件 M-Team ID 或存取令牌，请先修复数据。")
    signature = target.stat()
    image_metadata = dict(metadata)
    read_image_detail(image_metadata, subscription["performer"], token, {}, normalize_code(code))
    image_metadata = {key: image_metadata[key] for key in (
        "cover_url", "cover_checked", "screenshot_urls", "dmm_code",
        "cover_source_mteam_id", "screenshot_source_mteam_id",
        "dmm_detail_checked", "dmm_lookup_checked", "dmm_source_mteam_id",
    ) if key in image_metadata}
    cover = image_metadata["cover_url"]
    with file_lock():
        all_records = read_json(RECORDS_FILE, {})
        record = all_records.get(subscription_id, {}).get(code, {})
        files = record.setdefault("local_files", {})
        current = files.get(key) or (record.get("mteam_metadata") if len(items) == 1 else {}) or {}
        actual = target.stat()
        if str(current.get("id", "")) != identifier or (actual.st_size, actual.st_mtime_ns) != (signature.st_size, signature.st_mtime_ns):
            raise AppError("视频记录已变化，请重新加载后查看封面。")
        files[key] = {**current, **image_metadata}
        write_json(RECORDS_FILE, all_records)
        index_subscription_videos(subscription_id, videos, all_records.get(subscription_id, {}))
    return {"cover_url": cover, "cover_checked": True}


def get_subscription_video_nfo(subscription_id, code, file_path):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    if not isinstance(file_path, str) or "\x00" in file_path:
        raise AppError("视频路径格式无效。")
    target = Path(file_path)
    if not target.is_absolute() or target.suffix.casefold() not in VIDEO_EXTENSIONS:
        raise AppError("视频路径格式无效。")
    root = Path(subscription["download_dir"]).resolve()
    resolved = target.resolve()
    if not resolved.is_relative_to(root):
        raise AppError("视频路径不在当前订阅目录内。")
    with closing(connect_video_database()) as connection:
        indexed = connection.execute(
            "SELECT size, mtime_ns FROM local_video_files WHERE subscription_id=? AND code=? AND path=?",
            (subscription_id, code, str(target)),
        ).fetchone()
    if indexed is None or indexed_video_path(target, *indexed) is None:
        raise AppError("未找到当前版本的视频，请刷新列表后重试。")
    nfo = video_nfo_path(resolved)
    original = nfo_signature(nfo)
    if original is None:
        raise AppError("该视频的同名 NFO 文件不存在。")
    if original.st_size > MAX_NFO_BYTES:
        raise AppError("NFO 文件超过 1 MiB，无法预览。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(nfo, flags), "rb") as stream:
        current = os.fstat(stream.fileno())
        if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
            raise AppError("NFO 文件已变化，请重新打开。")
        if current.st_size > MAX_NFO_BYTES:
            raise AppError("NFO 文件超过 1 MiB，无法预览。")
        raw = stream.read(MAX_NFO_BYTES + 1)
    if len(raw) > MAX_NFO_BYTES:
        raise AppError("NFO 文件超过 1 MiB，无法预览。")
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return {"name": nfo.name, "content": raw.decode(encoding, errors="replace")}


def get_subscription_video_file_info(subscription_id, code, file_path):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    code = normalize_code(code)
    if not code:
        raise AppError("番号格式无效。")
    root = Path(subscription["download_dir"]).resolve()
    target = Path(str(file_path or "")).resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise AppError("视频路径不在当前订阅目录内。") from error
    videos = scan_local_releases(subscription["download_dir"])
    items = videos.get(code, [])
    item = next((value for value in items if Path(value.get("path", "")).resolve() == target), None)
    if item is None:
        raise AppError("当前订阅中没有找到该视频文件。")
    all_records = read_json(RECORDS_FILE, {})
    records = all_records.get(subscription_id, {})
    record = records.get(code, {})
    local_files = record.get("local_files") or {}
    path_key = str(target)
    metadata = local_files.get(path_key) or local_files.get(str(Path(item["path"]))) or {}
    mediainfo = str(metadata.get("mediainfo", "") or "")
    checked = bool(metadata.get("mediainfo_checked", False))
    if not checked:
        identifier = str(metadata.get("id", ""))
        if not identifier and len(items) == 1:
            identifier = str((record.get("mteam_metadata") or {}).get("id", ""))
        if not identifier.isdigit():
            raise AppError("该视频没有 M-Team ID，无法读取详情 MediaInfo。")
        token = get_settings().get("mteam_token", "")
        if not token:
            raise AppError("请先配置 M-Team 存取令牌。")
        detail = mteam_detail(identifier, token)
        mediainfo = detail_mediainfo(detail)
        record = records.setdefault(code, {"code": code})
        local_files = record.setdefault("local_files", {})
        metadata = local_files.setdefault(path_key, {"id": identifier})
        metadata["mediainfo"] = mediainfo
        metadata["mediainfo_checked"] = True
        write_json(RECORDS_FILE, all_records)
    return {"path": str(target), "mediainfo": localize_mediainfo(mediainfo), "mediainfo_checked": True}


def get_subscription_video_hardlinks(subscription_id, code, file_path):
    subscriptions = {item["id"]: Path(item["download_dir"]).resolve() for item in list_subscriptions()}
    root = subscriptions.get(subscription_id)
    if root is None:
        raise AppError("订阅不存在。")
    if not isinstance(file_path, str) or "\x00" in file_path:
        raise AppError("视频路径格式无效。")
    target = Path(file_path)
    if not target.is_absolute() or not target.resolve().is_relative_to(root):
        raise AppError("视频路径不在当前订阅目录内。")
    code = normalize_code(code)
    with closing(connect_video_database()) as connection:
        indexed = connection.execute(
            "SELECT size, mtime_ns FROM local_video_files WHERE subscription_id=? AND code=? AND path=?",
            (subscription_id, code, str(target)),
        ).fetchone()
        if indexed is None or indexed_video_path(target, *indexed) is None:
            raise AppError("未找到当前版本的视频，请刷新列表后重试。")
        signature = target.lstat()
        candidates = connection.execute(
            "SELECT subscription_id, path FROM local_video_files WHERE code=?", (code,),
        ).fetchall()

    paths = {target.resolve()}
    for owner_id, filename in candidates:
        directory = subscriptions.get(owner_id)
        if directory is None:
            continue
        path = Path(filename)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(signature, info):
                continue
            resolved = path.resolve(strict=True)
            if resolved.is_relative_to(directory):
                paths.add(resolved)
        except (OSError, RuntimeError):
            continue
    return {"paths": sorted(map(str, paths)), "count": len(paths)}


def localize_mediainfo(value):
    sections = {
        "general": "常规", "video": "视频", "audio": "音频", "text": "字幕",
        "menu": "菜单", "image": "图像", "other": "其他",
    }
    fields = {
        "complete name": "完整名称", "folder name": "文件夹名称", "file name": "文件名",
        "file extension": "文件扩展名", "format": "格式", "format profile": "格式配置",
        "codec id": "编码标识", "codec id/info": "编码标识/说明", "file size": "文件大小",
        "duration": "时长", "overall bit rate mode": "总体码率模式", "overall bit rate": "总体码率",
        "frame rate": "帧率", "frame rate mode": "帧率模式", "encoded date": "编码日期",
        "tagged date": "标记日期", "writing application": "封装程序", "writing library": "编码库",
        "unique id": "唯一标识", "bit rate": "码率", "maximum bit rate": "最大码率",
        "width": "宽度", "height": "高度", "display aspect ratio": "显示宽高比",
        "aspect ratio": "宽高比", "bit depth": "位深", "bits/(pixel*frame)": "每像素每帧位数",
        "stream size": "流大小", "source stream size": "源流大小", "language": "语言",
        "default": "默认轨道", "forced": "强制轨道", "channel(s)": "声道数",
        "channel layout": "声道布局", "sampling rate": "采样率", "compression mode": "压缩模式",
        "delay relative to video": "相对视频延迟", "count of elements": "元素数量",
        "count of events": "事件数量", "muxing mode": "封装模式", "writing application": "封装程序",
        "writing library": "封装库", "format/info": "格式/说明", "format settings": "格式设置",
        "format settings, cabac": "格式设置，CABAC", "format settings, reference frames": "格式设置，参考帧",
        "color space": "色彩空间", "chroma subsampling": "色度抽样", "color range": "色彩范围",
        "color primaries": "色彩基色", "transfer characteristics": "传递特性",
        "matrix coefficients": "矩阵系数", "scan type": "扫描方式", "scan order": "扫描顺序",
        "title": "标题", "id": "轨道编号", "type": "类型", "codec": "编码器",
        "codec/info": "编码器/说明", "service kind": "服务类型", "channel positions": "声道位置",
        "channel positions": "声道位置", "original source medium": "原始来源介质",
        "complete name": "完整名称", "other": "其他信息",
    }
    language_values = {
        "japanese": "日语", "chinese": "中文", "english": "英语", "korean": "韩语",
        "french": "法语", "german": "德语", "spanish": "西班牙语", "undetermined": "未指定",
    }
    value_terms = (
        (r"\bpixels\b", "像素"), (r"\bchannels\b", "声道"),
        (r"\bchannel\b", "声道"), (r"\bfps\b", "帧/秒"),
        (r"\bbits\b", "位"), (r"\bbytes\b", "字节"),
    )
    output = []
    for line in str(value or "").splitlines():
        stripped = line.strip()
        section_key = stripped.rstrip(":").casefold()
        if section_key in sections and ":" not in stripped:
            output.append(line[:len(line) - len(line.lstrip())] + sections[section_key])
            continue
        match = re.match(r"^(\s*)([^:]+?)(\s*:\s*)(.*)$", line)
        if not match:
            output.append(line)
            continue
        indent, key, separator, field_value = match.groups()
        localized_key = fields.get(key.strip().casefold(), key.strip())
        localized_value = language_values.get(field_value.strip().casefold(), field_value)
        for pattern, replacement in value_terms:
            localized_value = re.sub(pattern, replacement, localized_value, flags=re.IGNORECASE)
        output.append(f"{indent}{localized_key}{separator}{localized_value}")
    return "\n".join(output)


def refresh_subscription_video_file(subscription_id, code, file_path):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    code = normalize_code(code)
    if not code:
        raise AppError("番号格式无效。")
    token = get_settings().get("mteam_token", "")
    if not token:
        raise AppError("请先配置 M-Team 存取令牌。")
    root = Path(subscription["download_dir"]).resolve()
    target = Path(str(file_path or "")).resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise AppError("视频路径不在当前订阅目录内。") from error
    if not target.is_file() or target.suffix.casefold() not in VIDEO_EXTENSIONS:
        raise AppError("视频文件不存在或格式不受支持。")

    videos = scan_local_releases(subscription["download_dir"])
    items = videos.get(code, [])
    item = next((value for value in items if Path(value.get("path", "")).resolve() == target), None)
    if item is None:
        raise AppError("当前订阅中没有找到该视频文件。")
    all_records = read_json(RECORDS_FILE, {})
    records = all_records.setdefault(subscription_id, {})
    record = records.setdefault(code, {"code": code})
    local_files = record.setdefault("local_files", {})
    path_key = str(target)
    previous = local_files.get(path_key) or local_files.get(str(Path(item["path"]))) or {}
    identifier = str(previous.get("id", ""))
    if not identifier and len(items) == 1:
        metadata = record.get("mteam_metadata") or {}
        identifier = str(metadata.get("id", ""))
    if not identifier and len(items) == 1:
        for release in (record.get("pending"), record.get("current")):
            if release and release.get("id"):
                identifier = str(release["id"])
                break
    if not identifier.isdigit():
        raise AppError("该视频没有 M-Team ID，请先使用“补全 M-Team ID”。")
    detail = mteam_detail(identifier, token, force_refresh=True)
    candidate = {
        "id": identifier, "code": code, "title": previous.get("title") or item.get("title") or target.name,
        "rank": previous.get("rank") or item.get("rank", [0, 0, 0]),
        "resolution": previous.get("resolution", ""), "video_codec": previous.get("video_codec", ""),
    }
    enriched = enrich_candidate_from_detail(candidate, token, detail)
    stat = target.stat()
    refreshed = {
        **candidate_metadata(enriched), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
        "rank_version": LOCAL_MTEAM_RANK_VERSION,
    }
    for key in ("torrent_hash", "id_source", "dmm_code", "dmm_lookup_checked", "dmm_source_mteam_id"):
        if previous.get(key):
            refreshed[key] = previous[key]
    if previous.get("subtitle_check"):
        refreshed["subtitle_check"] = previous["subtitle_check"]
    local_files[path_key] = refreshed
    record["local_files"] = local_files
    write_json(RECORDS_FILE, all_records)
    rows = index_subscription_videos(subscription_id, videos, records)
    row = next((value for value in rows if value.get("code") == code), {})
    file_row = next((value for value in row.get("files", []) if value.get("path") == path_key), {})
    return {"code": code, "file": file_row, "message": "视频信息已刷新。"}


def refresh_subscription_videos(subscription_id):
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    if subscription is None:
        raise AppError("订阅不存在。")
    token = get_settings().get("mteam_token", "")
    if not token:
        raise AppError("请先配置 M-Team 存取令牌。")
    videos = scan_local_releases(subscription["download_dir"])
    all_records = read_json(RECORDS_FILE, {})
    records = all_records.setdefault(subscription_id, {})
    refreshed = 0
    skipped = 0
    failed = 0
    for code, items in videos.items():
        record = records.setdefault(code, {"code": code})
        local_files = record.setdefault("local_files", {})
        for item in items:
            path = Path(item["path"])
            path_key = str(path)
            previous = local_files.get(path_key) or {}
            identifier = str(previous.get("id", ""))
            if not identifier and len(items) == 1:
                identifier = str((record.get("mteam_metadata") or {}).get("id", ""))
            if not identifier.isdigit():
                skipped += 1
                continue
            try:
                detail = mteam_detail(identifier, token)
                enriched = enrich_candidate_from_detail({
                    "id": identifier, "code": code,
                    "title": previous.get("title") or item.get("title") or path.name,
                    "rank": previous.get("rank") or item.get("rank", [0, 0, 0]),
                    "resolution": previous.get("resolution", ""),
                    "video_codec": previous.get("video_codec", ""),
                }, token, detail)
                stat = path.stat()
                refreshed_file = {
                    **candidate_metadata(enriched), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                    "rank_version": LOCAL_MTEAM_RANK_VERSION,
                }
                if previous.get("subtitle_check"):
                    refreshed_file["subtitle_check"] = previous["subtitle_check"]
                local_files[path_key] = refreshed_file
                refreshed += 1
            except MTeamRateLimitError:
                raise
            except (AppError, OSError):
                failed += 1
    write_json(RECORDS_FILE, all_records)
    index_subscription_videos(subscription_id, videos, records)
    log_event(
        f"已刷新当前女优视频信息：成功 {refreshed} 个，跳过 {skipped} 个，失败 {failed} 个。",
        event="local_video_info_refreshed", subscription=subscription["performer"],
    )
    return {"refreshed": refreshed, "skipped": skipped, "failed": failed, "message": "视频信息刷新完成。"}


def best_candidates(items):
    chosen = {}
    for item in items:
        existing = chosen.get(item["code"])
        if existing is None or candidate_sort_key(item) > candidate_sort_key(existing):
            chosen[item["code"]] = item
    return chosen


def allows_subscription_language(subscription, candidate):
    rank = candidate.get("rank") or ()
    return not subscription.get("exclude_non_chinese", True) or (len(rank) > 1 and rank[1] in (1, 2))


def allows_subscription_resolution(subscription, candidate):
    rank = candidate.get("rank") or ()
    return not subscription.get("only_4k", False) or bool(rank and rank[0] == 2)


def candidate_sort_key(candidate):
    return local_wash_rank(candidate.get("rank")), candidate.get("seeders", 0), candidate.get("created", "")


def verified_candidate_language(candidate, detail):
    metadata = dict(detail)
    if "labelsNew" not in metadata and "labels" in metadata:
        metadata["labelsNew"] = metadata["labels"]
    language = release_rank("", metadata, require_chinese_evidence=True)[1]
    if language or "labelsNew" in metadata or "hasChineseSubtitle" in metadata:
        return language
    if re.search(r"(?:非|无|無)\s*(?:中文|中字)|(?:no|non)[\s-]+chinese",
                 " ".join(str(metadata.get(key, "")) for key in ("smallDescr", "subtitle", "subtitleType", "subtitleLanguage", "language")),
                 re.IGNORECASE):
        return 0
    return candidate["rank"][1]


def select_chinese_candidate(items, token, *, only_4k=False):
    ordered = sorted(items, key=candidate_sort_key, reverse=True)
    eligible = [item for item in ordered if item["rank"][1] in (1, 2) or item.get("metadata_complete") is False]
    best = None
    for item in eligible:
        check_requested_stop()
        try:
            if item.get("metadata_complete") is False:
                candidate = enrich_candidate_from_detail(item, token, item.get("_mteam_detail"))
                detail = candidate["_mteam_detail"]
            elif len(eligible) > 1 and item.get("metadata_complete") is True:
                detail = item.get("_mteam_detail") or mteam_detail(item["id"], token)
                candidate = enrich_candidate_from_detail(item, token, detail) if only_4k else {**item, "_mteam_detail": detail}
            else:
                candidate = item
                detail = None
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except AppError:
            continue
        if only_4k and candidate["rank"][0] != 2:
            continue
        language = verified_candidate_language(item, detail) if detail is not None else item["rank"][1]
        if language in (1, 2):
            rank = list(candidate["rank"])
            rank[1] = language
            candidate = {**candidate, "rank": rank}
            if best is None or candidate_sort_key(candidate) > candidate_sort_key(best):
                best = candidate
        if best is not None and candidate_sort_key(best) >= candidate_sort_key(item):
            break
    return best


def local_file_variant_tokens(value):
    stem = Path(str(value)).stem
    code_match = FC2_CODE_RE.search(stem) or CODE_RE.search(stem)
    if code_match:
        stem = stem[:code_match.start()] + " " + stem[code_match.end():]
    return [token for token in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", stem.casefold()) if len(token) > 1]


def match_local_file_candidates(items, candidates):
    scores = {}
    for item in items:
        path = Path(item["path"])
        local_tokens = local_file_variant_tokens(path.name)
        if not local_tokens:
            continue
        local_set = set(local_tokens)
        for candidate in candidates:
            title_tokens = local_file_variant_tokens(candidate.get("title", ""))
            title_set = set(title_tokens)
            if not local_set.issubset(title_set):
                continue
            identifier = str(candidate.get("id", ""))
            if not identifier:
                continue
            scores[(str(path), identifier)] = sum(len(token) for token in local_set) + len(local_set) * 10
    by_file = {}
    by_candidate = {}
    for (path, identifier), score in scores.items():
        by_file.setdefault(path, []).append((score, identifier))
        by_candidate.setdefault(identifier, []).append((score, path))
    assignments = {}
    for path, matches in by_file.items():
        best_score = max(score for score, _identifier in matches)
        best = {identifier for score, identifier in matches if score == best_score}
        if len(best) != 1:
            continue
        identifier = next(iter(best))
        candidate_matches = by_candidate.get(identifier, [])
        if max(score for score, _path in candidate_matches) != best_score:
            continue
        if sum(score == best_score for score, _path in candidate_matches) != 1:
            continue
        assignments[path] = identifier
    return assignments


def cache_local_file_mteam_metadata(subscription, local_releases, search_results, records, token, force_refresh=False):
    candidates_by_code = {}
    for candidate in search_results:
        candidates_by_code.setdefault(candidate["code"], []).append(candidate)
    for code, items in local_releases.items():
        check_requested_stop()
        record = records.get(code)
        if record is None:
            continue
        saved_files = record.get("local_files") or {}
        current_files = {}
        candidates = candidates_by_code.get(code, [])
        assignments = match_local_file_candidates(items, candidates)
        used_ids = set()
        for item in items:
            path = str(Path(item["path"]))
            try:
                stat = Path(path).stat()
            except OSError:
                continue
            previous = saved_files.get(path, {})
            if not force_refresh and previous.get("id") and previous.get("rank_version") == LOCAL_MTEAM_RANK_VERSION and previous.get("size") == stat.st_size and previous.get("mtime_ns") == stat.st_mtime_ns:
                current_files[path] = previous
                used_ids.add(str(previous["id"]))
                continue
            identifier = ""
            candidate = None
            # A file-level M-Team ID is authoritative. Refresh its detail directly,
            # even when the current search page no longer contains that torrent.
            if previous.get("id"):
                identifier = str(previous["id"])
                candidate = {
                    "id": identifier, "code": code,
                    "title": previous.get("title") or item.get("title") or code,
                    "rank": previous.get("rank") or item.get("rank", [0, 0, 0]),
                    "resolution": previous.get("resolution", ""),
                    "video_codec": previous.get("video_codec", ""),
                }
            if candidate is None:
                identifier = assignments.get(path, "")
                candidate = next((value for value in candidates if str(value["id"]) == identifier), None)
            if candidate is None and len(items) == 1:
                metadata = record.get("mteam_metadata") or {}
                identifier = str(metadata.get("id", ""))
                candidate = next((value for value in candidates if str(value["id"]) == identifier), None)
                if candidate is None and identifier:
                    candidate = {
                        "id": identifier, "code": code,
                        "title": metadata.get("title") or item.get("title") or code,
                        "rank": metadata.get("rank") or item.get("rank", [0, 0, 0]),
                        "resolution": metadata.get("resolution", ""),
                        "video_codec": metadata.get("video_codec", ""),
                    }
            if candidate is None or identifier in used_ids:
                if previous:
                    current_files[path] = previous
                continue
            try:
                detail = mteam_detail(candidate["id"], token)
                enriched = enrich_candidate_from_detail(candidate, token, detail)
            except MTeamRateLimitError:
                raise
            except AppError:
                if previous:
                    current_files[path] = previous
                    used_ids.add(identifier)
                continue
            current_files[path] = {
                **candidate_metadata(enriched), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                "rank_version": LOCAL_MTEAM_RANK_VERSION,
            }
            used_ids.add(identifier)
        record["local_files"] = current_files


def apply_local_file_mteam_ranks(code, items, record_sources):
    for item in items:
        path_key = str(Path(item["path"]).resolve())
        matches = []
        for records in record_sources:
            for saved_path, metadata in (records.get(code, {}).get("local_files") or {}).items():
                if metadata.get("id") and str(Path(saved_path).resolve()) == path_key:
                    matches.append(metadata)
        identifiers = {str(metadata["id"]) for metadata in matches}
        if len(identifiers) != 1:
            continue
        metadata = matches[0]
        rank = apply_mediainfo_rank(metadata.get("rank") or [], metadata.get("mediainfo", ""))
        if len(rank) != 3 or any(not isinstance(value, int) or value not in (0, 1, 2) for value in rank):
            continue
        if rank[1] == 0 and (item.get("metadata") or {}).get("subtitle_available"):
            rank[1] = 1
        item.update({"rank": rank, "mteam_id": next(iter(identifiers)), "rank_source": "M-Team"})


def record_state(item, state, message=""):
    return {**item, "state": state, "message": message, "updated_at": now_iso()}


def rank_dimension_labels(rank):
    rank = tuple(rank or (0, 0, 0))
    resolution = {0: "其他分辨率", 1: "1080p", 2: "4K"}.get(rank[0], "其他分辨率")
    language = {0: "非中文", 1: "中文字幕", 2: "内嵌中文"}.get(rank[1], "非中文")
    return resolution, language


def describe_version_rank(rank):
    if not rank or len(rank) < 2:
        return "分级未知"
    codec = {1: "x264", 2: "x265"}.get(rank[2] if len(rank) > 2 else None, "其他编码")
    return " · ".join((*rank_dimension_labels(rank), codec))


def describe_search_candidate(candidate, position=None):
    prefix = f"候选 {position} · " if position is not None else ""
    identifier = candidate.get("id") or "未知"
    completeness = candidate.get("metadata_complete")
    detail_status = {True: "详情分级完整", False: "详情分级待核对"}.get(completeness, "详情状态未知")
    title = " ".join(str(candidate.get("title") or "").split())[:120] or "无标题"
    return (
        f"{prefix}M-Team ID {identifier}；版本等级：{describe_version_rank(candidate.get('rank'))}；"
        f"{detail_status}；主标题：《{title}》"
    )


def describe_candidate_check(code, candidate, local_items, record):
    lines = [
        f"{code} 正在核对候选版本",
        f"候选版本 · {describe_version_rank(candidate.get('rank'))}（M-Team ID {candidate.get('id') or '未知'}）",
    ]
    if candidate.get("metadata_complete") is False:
        lines.append("候选分级尚需核对详情")
    if not local_items:
        lines.append("本地未发现该番号的视频")
    local_files = (record or {}).get("local_files") or {}
    local_files_by_resolved_path = {
        os.path.normcase(os.path.realpath(path)): metadata
        for path, metadata in local_files.items()
    }
    for item in local_items:
        metadata = local_files_by_resolved_path.get(os.path.normcase(os.path.realpath(item["path"])), {})
        mteam_id = item.get("mteam_id") or metadata.get("id")
        identifier = f"M-Team ID {mteam_id}" if mteam_id else "未绑定 M-Team ID"
        source = item.get("rank_source") or "NFO/MediaInfo"
        filename = f" · {Path(item['path']).name}" if len(local_items) > 1 else ""
        lines.append(f"本地版本 · {describe_version_rank(item.get('rank'))}（{identifier}，依据 {source}）{filename}")
    states = {"completed": "已完成", "downloading": "下载中", "upgrading": "洗版下载中",
              "submitted": "已提交", "missing": "任务丢失", "failed": "失败"}
    for key, label in (("current", "当前记录"), ("pending", "待下载版本")):
        release = (record or {}).get(key)
        if not release or (key == "current" and local_items and not release.get("id") and release.get("state") == "completed"):
            continue
        identifier = f"M-Team ID {release['id']}" if release.get("id") else ""
        details = (states.get(release.get("state"), "状态未知"), identifier, describe_version_rank(release.get("rank")))
        lines.append(f"{label} · " + " · ".join(part for part in details if part))
    return "\n".join(lines)


def wash_rank(rank):
    return local_wash_rank(rank)[:2]


def local_wash_rank(rank):
    # Stored ranks remain (resolution, language, codec).
    resolution, language, codec = (tuple(rank or ()) + (0, 0, 0))[:3]
    return language, resolution, codec


def local_wash_reason(old_rank, new_rank):
    old_rank = tuple(old_rank or (0, 0, 0))
    new_rank = tuple(new_rank or (0, 0, 0))
    if old_rank == new_rank:
        return "版本等级相同，清理重复文件并保留一个版本"
    labels = ("中文等级", "分辨率", "编码")
    old_values = (*reversed(rank_dimension_labels(old_rank)), {0: "其他编码", 1: "x264", 2: "x265"}.get(old_rank[2], "其他编码"))
    new_values = (*reversed(rank_dimension_labels(new_rank)), {0: "其他编码", 1: "x264", 2: "x265"}.get(new_rank[2], "其他编码"))
    changes = [f"{label}：{old} → {new}" for label, old, new in zip(labels, old_values, new_values) if old != new]
    return "；".join(changes) or "版本优先级提高"


def prepare_local_wash_metadata(releases, record_sources, token, performer, force_refresh=False):
    """Resolve duplicate files individually before allowing a destructive comparison."""
    prepared = dict(releases)
    for code, items in releases.items():
        if len(items) < 2:
            continue
        prepared[code] = [{key: value for key, value in item.items() if key != "_wash_skip_reason"} for item in items]
        reasons = []
        unbound_reasons = []
        bound = 0
        for item in prepared[code]:
            path = Path(item["path"])
            if item.get("_id_binding_error") and not item.get("_id_binding_missing"):
                reasons.append(f"{path.name}：{item['_id_binding_error']}，保留文件")
                continue
            path_key = str(path.resolve())
            matches = []
            number_only_id = False
            for records in record_sources:
                record = records.get(code, {})
                number_only_id |= bool((record.get("mteam_metadata") or {}).get("id"))
                for saved_path, metadata in (record.get("local_files") or {}).items():
                    if metadata.get("id") and str(Path(saved_path).resolve()) == path_key:
                        matches.append((record, saved_path, metadata))
            identifiers = {str(metadata["id"]) for _record, _saved_path, metadata in matches}
            if len(identifiers) > 1:
                reasons.append(f"{path.name} 的逐文件 M-Team ID 冲突")
                continue
            if not matches:
                if item.get("_id_binding_missing"):
                    unbound_reasons.append(f"{path.name}：{item['_id_binding_error']}")
                elif number_only_id:
                    unbound_reasons.append(f"{path.name} 缺少逐文件 M-Team ID，不能套用番号级绑定")
                item.pop("mteam_id", None)
                item["rank_source"] = "NFO/文件名"
                continue
            bound += 1
            _record, _saved_path, previous = matches[0]
            identifier = str(previous["id"])
            try:
                stat = path.stat()
                fresh = (
                    not force_refresh and metadata_is_complete(previous)
                    and previous.get("rank_version") == LOCAL_MTEAM_RANK_VERSION
                    and previous.get("size") == stat.st_size
                    and previous.get("mtime_ns") == stat.st_mtime_ns
                )
                metadata = previous
                if not fresh:
                    if not token:
                        raise AppError("未配置 M-Team 令牌，无法核对文件等级")
                    detail = mteam_detail(identifier, token)
                    candidate = {
                        "id": identifier, "code": code,
                        "title": previous.get("title") or item.get("title") or path.name,
                        "rank": previous.get("rank") or item.get("rank", [0, 0, 0]),
                    }
                    enriched = enrich_candidate_from_detail(candidate, token, detail)
                    if not metadata_is_complete(candidate_metadata(enriched)):
                        raise AppError("M-Team 详情分级信息不完整")
                    metadata = {
                        **previous, **candidate_metadata(enriched),
                        "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                        "rank_version": LOCAL_MTEAM_RANK_VERSION,
                    }
                    for owner_record, owner_path, _previous in matches:
                        owner_record["local_files"][owner_path] = dict(metadata)
                rank = apply_mediainfo_rank(metadata.get("rank") or [], metadata.get("mediainfo", ""))
                if len(rank) != 3 or any(not isinstance(value, int) or value not in (0, 1, 2) for value in rank):
                    raise AppError("缓存的版本等级无效")
                if rank[1] == 0 and (item.get("metadata") or {}).get("subtitle_available"):
                    rank[1] = 1
                item.update({"rank": rank, "mteam_id": identifier, "rank_source": "M-Team", "_wash_signature": (stat.st_size, stat.st_mtime_ns)})
            except MTeamRateLimitError:
                raise
            except (AppError, OSError, TypeError, ValueError) as error:
                reasons.append(f"{path.name}（M-Team ID {identifier}）核对失败：{error}")
        if not bound:
            reasons.extend(unbound_reasons)
        if reasons:
            for item in prepared[code]:
                item["_wash_skip_reason"] = "；".join(dict.fromkeys(reasons))
    return prepared


def local_wash_description(item):
    identifier = item.get("mteam_id") or "未绑定"
    source = item.get("rank_source") or "NFO/文件名"
    rank = describe_version_rank(item.get("rank") or (0, 0, 0))
    return f"{Path(item['path']).name}（M-Team ID {identifier}，{rank}，依据：{source}）"


def local_video_torrent_hashes(video_path):
    target = str(Path(video_path).resolve())
    connection = connect_video_database()
    try:
        rows = connection.execute(
            "SELECT DISTINCT torrent_hash FROM local_video_files WHERE path=? AND torrent_hash<>''",
            (target,),
        ).fetchall()
        if not rows:
            target_key = os.path.normcase(os.path.realpath(target))
            rows = [
                (info_hash,) for path, info_hash in connection.execute(
                    "SELECT path, torrent_hash FROM local_video_files WHERE torrent_hash<>''"
                )
                if os.path.normcase(os.path.realpath(path)) == target_key
            ]
        return sorted({str(row[0]).strip().lower() for row in rows if row[0]})
    finally:
        connection.close()


def save_local_video_torrent_hash(video_path, info_hash):
    info_hash = str(info_hash or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40,64}", info_hash):
        return
    target_key = os.path.normcase(os.path.realpath(video_path))
    connection = connect_video_database()
    try:
        with connection:
            rows = connection.execute(
                "SELECT subscription_id, code, path FROM local_video_files WHERE torrent_hash=''"
            ).fetchall()
            connection.executemany(
                """UPDATE local_video_files SET torrent_hash=?
                   WHERE subscription_id=? AND code=? AND path=? AND torrent_hash=''""",
                ((info_hash, subscription_id, code, path)
                 for subscription_id, code, path in rows
                 if os.path.normcase(os.path.realpath(path)) == target_key),
            )
    finally:
        connection.close()


def local_task_for_video(video_path, tasks, downloader=None):
    stored_hashes = local_video_torrent_hashes(video_path)
    if stored_hashes:
        # An indexed hash is authoritative. Do not fall back to path heuristics if
        # qBittorrent no longer has that task; otherwise a different seed can match.
        return [(info_hash, tasks[info_hash]) for info_hash in stored_hashes if info_hash in (tasks or {})]

    video = Path(video_path).resolve()
    matches = []
    code = normalize_code(video.stem) or next(
        (normalize_code(parent.name) for parent in video.parents if normalize_code(parent.name)), ""
    )
    for info_hash, task in (tasks or {}).items():
        content_path = str(task.get("content_path", "") or "")
        content = Path(content_path).resolve() if content_path else None
        if content == video:
            matches.append((str(info_hash).lower(), task))
            continue
        if content and content.is_dir():
            try:
                video.relative_to(content)
            except ValueError:
                continue
            matches.append((str(info_hash).lower(), task))
            continue
        if content and content.is_file():
            continue
        task_code = normalize_code(task.get("name", "")) or normalize_code(content_path)
        save_path = Path(str(task.get("save_path", "") or ""))
        if (not code or task_code != code or not save_path.is_absolute()
                or not callable(getattr(downloader, "list_task_files", None))):
            continue
        for file_info in downloader.list_task_files(str(info_hash).lower()):
            relative = str(file_info.get("name", "")).replace("\\", "/")
            relative_path = Path(relative)
            if (not relative or relative_path.is_absolute() or ".." in relative_path.parts
                    or relative_path.suffix.casefold() not in VIDEO_EXTENSIONS):
                continue
            if (save_path / relative_path).resolve() == video:
                matches.append((str(info_hash).lower(), task))
                break
    if len(matches) == 1:
        save_local_video_torrent_hash(video, matches[0][0])
    return matches


def remove_local_release_task(video_path, downloader, tasks, all_records, *, retained_path):
    matches = local_task_for_video(video_path, tasks, downloader)
    if not matches:
        return ""
    if len(matches) != 1:
        raise AppError("多个下载器任务都关联到此视频，已保留任务和本地文件。")
    info_hash, task = matches[0]
    if not task.get("complete"):
        raise AppError("对应下载任务尚未完成，已保留任务和本地文件。")
    content_path = Path(str(task.get("content_path", "") or "")).resolve()
    if content_path == Path(retained_path).resolve():
        return ""
    if content_path.is_dir():
        contained_videos = [item.resolve() for item in list_local_video_files(str(content_path))]
        if contained_videos != [Path(video_path).resolve()]:
            raise AppError("对应种子还包含其他视频文件，为避免整种删除其他影片，已保留该任务和本地文件。")
    references = []
    for subscription_id, items in (all_records or {}).items():
        for code, record in items.items():
            for field in ("current", "pending"):
                release = record.get(field)
                if release and str(release.get("hash", "")).lower() == info_hash:
                    references.append((subscription_id, code, record, field, release))
    if len(references) > 1:
        raise AppError("该下载任务被多个订阅记录共用，已保留任务和本地文件。")
    downloader.remove(info_hash, True)
    for _subscription_id, _code, record, field, _release in references:
        record.pop(field, None)
        if not record.get("current") and not record.get("pending"):
            record.pop("shared_local", None)
    return info_hash


@measure_stage("wash")
def wash_local_duplicate_releases(download_dir, releases, performer="", downloader=None, tasks=None, all_records=None,
                                  allowed_dirs=None):
    kept = {}
    for code, items in releases.items():
        if len(items) < 2:
            kept[code] = items
            continue
        skip_reason = next((item.get("_wash_skip_reason") for item in items if item.get("_wash_skip_reason")), "")
        if skip_reason:
            kept[code] = items
            log_event(f"跳过 {code} 本地洗版，保留全部文件：{skip_reason}", level="warning", event="local_wash_skipped", subscription=performer)
            continue
        ranked = [(local_wash_rank(item.get("rank")), item) for item in items]
        best_rank, winner = max(
            ranked, key=lambda entry: (bool(entry[1].get("mteam_id")), entry[0], str(entry[1]["path"])),
        )
        remaining = []
        for rank, item in ranked:
            if item is winner:
                remaining.append(item)
                continue
            replace_unbound = bool(winner.get("mteam_id")) and not item.get("mteam_id")
            if not replace_unbound and rank[:2] == (0, 0) and best_rank[:2] != (0, 0):
                remaining.append(item)
                continue
            try:
                if Path(item["path"]).resolve() == Path(winner["path"]).resolve():
                    continue
                for checked_item in (winner, item):
                    checked_path = Path(checked_item["path"])
                    stat = checked_path.stat()
                    if not checked_path.is_file() or (checked_item.get("_wash_signature") and checked_item["_wash_signature"] != (stat.st_size, stat.st_mtime_ns)):
                        raise AppError("比较后视频文件发生变化，已停止清理")
                if isinstance(downloader, CheckDownloader):
                    tasks = downloader.list_tasks()
                removed_hash = remove_local_release_task(
                    item["path"], downloader, tasks, all_records, retained_path=winner["path"],
                ) if downloader else ""
                remove_local_releases([item["path"]], download_dir, code, allowed_dirs or [download_dir])
                task_note = f"并已从 qBittorrent 删除任务及其已下载文件 {removed_hash}" if removed_hash else ""
                reason = (
                    "补绑后仍无逐文件 M-Team ID，优先保留已绑定版本" if replace_unbound
                    else local_wash_reason(item.get("rank"), winner.get("rank"))
                )
                log_event(
                    f"本地洗版原因：{reason}；保留：{local_wash_description(winner)}；已删除文件 {local_wash_description(item)}及其 NFO/字幕。{task_note}",
                    subscription=performer,
                    event="local_wash_completed",
                )
            except (AppError, OSError) as error:
                remaining.append(item)
                log_event(
                    f"本地洗版失败，未删除 {Path(item['path']).name}：{error}",
                    level="error",
                    subscription=performer,
                    event="local_wash_failed",
                )
        if remaining:
            kept[code] = remaining
    return kept


def upgrade_reason(old_rank, new_rank):
    old_values = reversed(rank_dimension_labels(old_rank))
    new_values = reversed(rank_dimension_labels(new_rank))
    labels = ("中文等级", "分辨率")
    changes = [f"{label}：{old} → {new}" for label, old, new in zip(labels, old_values, new_values) if old != new]
    return "；".join(changes) or "版本优先级提高"


def copy_release_to_subscription(source, download_dir):
    invalidate_local_scans(download_dir)
    if not isinstance(source, str):
        raise AppError("下载器没有提供有效的资源路径，无法为此订阅创建硬链接。")
    source_path = Path(source)
    if not source_path.is_absolute():
        raise AppError("下载器没有提供有效的资源路径，无法为此订阅创建硬链接。")
    target_root = Path(download_dir)
    if not source_path.exists():
        raise AppError("共享下载任务已完成，但找不到源文件，无法创建硬链接。")
    target = target_root / source_path.name
    if target.resolve().parent != target_root.resolve():
        raise AppError("资源名称无效，已拒绝在订阅目录之外创建硬链接。")
    if source_path.resolve() == target.resolve():
        return
    created_files = []
    created_directories = []
    def create_hardlink(source_file, target_file):
        if target_file.exists():
            try:
                if os.path.samefile(source_file, target_file):
                    return
            except OSError:
                pass
            raise AppError(f"订阅目录已存在同名文件，未覆盖：{target_file.name}")
        try:
            os.link(source_file, target_file)
        except OSError as error:
            if error.errno == errno.EXDEV:
                raise AppError("共享任务源目录与订阅目录位于不同文件系统，无法硬链接；已停止处理，未复制文件。") from error
            raise
        created_files.append(target_file)
    try:
        target_root.mkdir(parents=True, exist_ok=True)
        if source_path.is_dir():
            if source_path.is_symlink():
                raise AppError("共享任务源目录是符号链接，已拒绝创建链接。")
            try:
                target.resolve().relative_to(source_path.resolve())
            except ValueError:
                pass
            else:
                raise AppError("订阅目标目录位于共享任务源目录内，已拒绝递归链接。")
            def on_walk_error(error):
                raise error
            for current, directories, filenames in os.walk(source_path, onerror=on_walk_error, followlinks=False):
                source_dir = Path(current)
                target_dir = target / source_dir.relative_to(source_path)
                if not target_dir.exists():
                    target_dir.mkdir(parents=True)
                    created_directories.append(target_dir)
                for name in directories:
                    if (source_dir / name).is_symlink():
                        raise AppError(f"共享任务包含符号链接目录，已拒绝处理：{name}")
                for name in filenames:
                    source_file = source_dir / name
                    if source_file.is_symlink():
                        raise AppError(f"共享任务包含符号链接文件，已拒绝处理：{name}")
                    create_hardlink(source_file, target_dir / name)
        else:
            create_hardlink(source_path, target)
    except (OSError, AppError) as error:
        for path in reversed(created_files):
            path.unlink(missing_ok=True)
        for path in reversed(created_directories):
            try:
                path.rmdir()
            except OSError:
                pass
        if isinstance(error, AppError):
            raise
        raise AppError(f"共享任务已完成，但无法创建硬链接：{error}") from error


def link_local_release_to_subscription(source, download_dir, code):
    invalidate_local_scans(download_dir)
    source_path = Path(source)
    if source_path.is_symlink() or not source_path.is_file() or source_path.suffix.casefold() not in VIDEO_EXTENSIONS:
        raise AppError("数据库中的来源影片已不存在或不是有效视频文件。")
    target_root = Path(release_download_directory(download_dir, code))
    target_root.mkdir(parents=True, exist_ok=True)
    target_root = target_root.resolve()
    sources = [source_path]
    source_stem = source_path.stem.casefold()
    try:
        for sibling in source_path.parent.iterdir():
            if not sibling.is_file() or sibling.is_symlink() or sibling == source_path:
                continue
            if sibling.suffix.casefold() not in SUBTITLE_EXTENSIONS | {".nfo"}:
                continue
            sibling_stem = sibling.stem.casefold()
            if sibling_stem == source_stem or (sibling.suffix.casefold() in SUBTITLE_EXTENSIONS and normalize_code(sibling.stem) == code):
                sources.append(sibling)
    except OSError:
        pass

    created = []
    target_video = None
    try:
        for item in sources:
            target = target_root / item.name
            if target.resolve().parent != target_root:
                raise AppError("来源文件名无效，已拒绝在订阅目录外创建链接。")
            if target.exists():
                if item == source_path:
                    try:
                        if os.path.samefile(item, target):
                            target_video = target
                            continue
                    except OSError:
                        pass
                    raise AppError("订阅目录中已有同名文件，无法安全创建硬链接。")
                continue
            try:
                os.link(item, target)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                raise AppError("影片与订阅目录位于不同文件系统，无法硬链接；为避免整文件复制，已停止复用。") from error
            else:
                created.append(target)
            if item == source_path:
                target_video = target
    except (OSError, AppError) as error:
        for path in created:
            path.unlink(missing_ok=True)
        if isinstance(error, AppError):
            raise
        raise AppError(f"无法将已有影片链接到订阅目录：{error}") from error
    if target_video is None:
        raise AppError("未能在订阅目录创建影片硬链接。")
    return {"path": str(target_video)}


def propagate_coappearance_release(active, code, all_records):
    subscription_ids = active.get("shared_subscription_ids") or []
    if not subscription_ids:
        return
    source_items = find_local_releases(active.get("download_dir", ""), code)
    source_video = next((Path(item["path"]) for item in source_items if Path(item["path"]).is_file()), None)
    if source_video is None:
        raise AppError("新版已完成，但无法在当前订阅目录找到可共享的影片文件。")
    subscriptions = {item.get("id"): item for item in list_subscriptions() if item.get("id")}
    for subscription_id in subscription_ids:
        owner = subscriptions.get(subscription_id)
        if not owner or owner.get("download_dir") == active.get("download_dir"):
            continue
        linked = link_local_release_to_subscription(source_video, owner["download_dir"], code)
        linked_paths = [linked["path"]]
        subscription_records = (all_records or {}).setdefault(subscription_id, {})
        record = subscription_records.setdefault(code, {"code": code})
        pending = record.get("pending")
        if pending and str(pending.get("id", "")) == str(active.get("id", "")):
            record.pop("pending", None)
        record["current"] = record_state({
            "id": "", "code": code, "title": active.get("title", code),
            "rank": list(active.get("rank", [0, 0, 0])),
            "hash": "", "owns_task": False, "local_existing": True,
            "local_paths": linked_paths, "download_dir": owner["download_dir"], "progress": 100,
        }, "completed", "共演订阅已同步更高版本影片硬链接。")
        if active.get("id"):
            record["mteam_metadata"] = candidate_metadata(active)
        log_event(
            f"{code} 已将洗版后的影片硬链接同步到共演订阅目录：{owner['performer']}。",
            event="coappearance_wash_synced", subscription=owner["performer"],
        )


@measure_stage("sync")
def poll_downloader_records(downloader, records, results, all_records=None, performer="", token="", *, deferred_subtitles=None):
    if not records:
        return
    def report(message, event):
        progress = getattr(downloader, "_progress", None)
        if callable(progress):
            progress(message, event)

    hashes = {
        str(release.get("hash", "")).lower()
        for item in records.values()
        for release in (item.get("pending"), item.get("current"))
        if release and release.get("hash") and not release.get("local_existing")
        and release.get("state") not in ("failed", "superseded")
    }
    context = check_context()
    task_generation = context.generation if context is not None else 0
    tasks = downloader.list_tasks(hashes) if hashes else {}
    batched = isinstance(downloader, CheckDownloader) and bool(hashes)
    snapshot_at = downloader.snapshot_timestamp(hashes) if batched else None
    snapshot_revision = downloader.revision if batched else 0
    processable = sum(
        1 for item in records.values()
        if (active := (item.get("pending") or item.get("current")))
        and not (active.get("local_existing") and not item.get("pending"))
        and active.get("state") not in ("superseded", "failed")
    )
    if processable:
        report(f"正在处理下载任务状态（{processable} 个任务）。", "task_status_started")
    for item in records.values():
        check_requested_stop()
        pending = item.get("pending")
        active = pending or item.get("current")
        if active and active.get("local_existing") and not pending:
            results.append({"code": item.get("code", ""), "title": active.get("title", ""), "state": "completed", "progress": 100, "message": active.get("message", "本地已存在该番号。")})
            continue
        if not active or active.get("state") in ("superseded", "failed"):
            continue
        code = item.get("code") or active.get("code") or "未知番号"
        if batched and (
            not downloader._fresh(snapshot_at) or task_generation != downloader.context.generation
            or snapshot_revision != downloader.revision
        ):
            tasks = downloader.list_tasks(hashes)
            task_generation = downloader.context.generation
            snapshot_at = downloader.snapshot_timestamp(hashes)
            snapshot_revision = downloader.revision
        if active.get("state") == "completed" and not pending and active.get("download_dir"):
            directory = active["download_dir"]
            try:
                local_files = find_local_releases(directory, code)
            except AppError as error:
                active["message"] = f"下载任务曾标记完成，但无法核对本地文件：{error}"
                report(f"{code} 已完成记录无法核对本地文件，保留记录并跳过重新提交。", "completed_file_check_failed")
                continue
            if not local_files:
                message = "下载任务曾标记完成，但订阅目录中没有识别到该番号的视频，将重新检查并提交。"
                if active.get("owns_task", True):
                    task = tasks.get(str(active.get("hash", "")).lower())
                    if task:
                        if not active.get("completed_missing_recheck_requested"):
                            try:
                                location = downloader.recheck(active["hash"], release_download_directory(active["download_dir"], code))
                                active["completed_missing_recheck_requested"] = True
                                active["state"] = "downloading"
                                active["message"] = f"qBittorrent 中仍有该任务，但订阅目录缺少视频；已切换到订阅目录并执行强制校验。{f'下载器路径：{location}。' if location else ''}"
                                active["updated_at"] = now_iso()
                                report(f"{code} 的已完成任务仍存在，但订阅目录没有视频；已切换下载器目录并触发强制校验。", "completed_missing_files_recheck")
                            except AppError as error:
                                active["message"] = f"{message} 强制校验失败：{error}"
                                report(f"{code} 的已完成任务仍存在，但强制校验失败：{error}", "completed_missing_files_recheck_failed")
                        else:
                            active["state"] = "downloading"
                            active["message"] = "已请求强制校验，等待下载器检查并补齐缺失文件。"
                        results.append({"code": code, "title": active.get("title", ""), "state": "downloading", "progress": active.get("progress", 0), "message": active["message"]})
                    else:
                        item.pop("current", None)
                        item.pop("last_error", None)
                        item.pop("retry_after", None)
                        results.append({"code": code, "title": active.get("title", ""), "state": "missing", "message": message})
                        report(message, "completed_file_missing")
                    continue
        task = tasks.get(str(active.get("hash", "")).lower()) if active.get("state") != "completed" or not active.get("owns_task", True) else {"complete": True, "progress": 1}
        if task is None:
            active["state"] = "missing"
            active["message"] = "下载器中找不到该任务，请检查下载器任务列表。"
            if pending:
                item.pop("pending", None)
                item.pop("last_error", None)
                item.pop("retry_after", None)
                results.append({"code": item.get("code", ""), "title": active.get("title", ""), "state": "missing", "message": active["message"]})
            continue
        if task.get("state") == "missingFiles":
            recheck_now = not active.get("missing_files_recheck_requested")
            if recheck_now:
                location = downloader.recheck(active["hash"], release_download_directory(active.get("download_dir", ""), code))
                active["missing_files_recheck_requested"] = True
            active["state"] = "downloading"
            active["message"] = "qBittorrent 报告任务数据缺失，已触发强制校验并请求补下载缺失数据。" if recheck_now else "qBittorrent 任务数据仍在校验或等待补下载。"
            active["updated_at"] = now_iso()
            if recheck_now:
                report(f"{code} 的 qBittorrent 任务数据缺失，已触发强制校验和补下载。", "missing_files_recheck")
            results.append({"code": code, "title": active.get("title", ""), "state": "downloading", "progress": active.get("progress", 0), "message": active["message"]})
            continue
        active.pop("missing_files_recheck_requested", None)
        if task.get("failed"):
            active["state"] = "failed"
            active["message"] = task.get("error", "下载器报告任务失败。")
            try:
                report(f"正在移除下载器报告失败的任务：{code}。", "failed_task_removal_started")
                downloader.remove(active["hash"], True)
                report(f"失败任务已移除：{code}。", "failed_task_removal_completed")
            except AppError:
                pass
            if pending:
                item["last_error"] = active["message"]
                item["retry_after"] = time.time() + 3600
                item.pop("pending", None)
            else:
                item["last_error"] = active["message"]
                item["retry_after"] = time.time() + 3600
                item.pop("current", None)
            results.append({"code": item.get("code", ""), "title": active.get("title", ""), "state": "failed", "message": active["message"]})
            continue
        active["progress"] = round(float(task.get("progress", 0)) * 100, 2)
        active["state"] = "completed" if task.get("complete") else ("upgrading" if pending else "downloading")
        active["updated_at"] = now_iso()
        active.pop("copy_required", None)
        if active["state"] == "completed" and not active.get("owns_task", True):
            verified_path = existing_task_release_in_subscription(
                task, active.get("download_dir", ""), code, downloader, active.get("hash", ""),
            )
            task_file_present = bool(verified_path)
            if not task_file_present:
                new_directory_warning = not active.get("directory_warning_logged")
                active["message"] = "下载器中的相同任务已完成，但订阅目录没有找到该任务对应的视频；保留旧版，不自动硬链接。"
                if new_directory_warning:
                    active["directory_warning_logged"] = True
                if not active.get("directory_recheck_requested") and not active.get("existing_task_recheck_requested") and not active.get("existing_task_recheck_skipped_paused"):
                    try:
                        location = downloader.recheck(active["hash"], release_download_directory(active.get("download_dir", ""), code))
                        active["directory_recheck_requested"] = True
                        active["state"] = "downloading"
                        active["message"] += " 已切换到女优订阅对应的下载器目录并执行强制校验。"
                        location_message = f"下载器目录 {location}" if location else "原下载器目录"
                        warning = f"订阅目录中未找到 {code}，已将 qBittorrent 任务切换到{location_message}并执行强制校验。"
                        log_event(warning, level="warning", event="existing_task_directory_recheck", subscription=performer)
                    except AppError as error:
                        active["message"] += f" 强制校验未能启动：{error}"
                        warning = f"订阅目录中未找到 {code}；尝试校验下载器中的同一任务失败：{error}"
                        log_event(warning, level="warning", event="existing_task_directory_missing", subscription=performer)
                elif active.get("existing_task_recheck_skipped_paused"):
                    active["message"] += " 任务保持暂停，未自动移动或校验；已保留旧版。"
                else:
                    active["message"] += " 已请求切换目录并强制校验；校验完成且目标文件出现后再清理旧版。"
                active["state"] = "downloading"
                active["updated_at"] = now_iso()
            else:
                verified_stat = Path(verified_path).stat()
                active["verified_local_path"] = verified_path
                active["verified_local_signature"] = {"size": verified_stat.st_size, "mtime_ns": verified_stat.st_mtime_ns}
                active.pop("directory_warning_logged", None)
                active.pop("directory_recheck_requested", None)
                active.pop("completed_missing_recheck_requested", None)
        if active["state"] == "completed" and pending:
            if active.get("shared_subscription_ids"):
                try:
                    propagate_coappearance_release(active, code, all_records)
                except (AppError, OSError) as error:
                    active["state"] = "cleanup_failed"
                    active["message"] = f"新版已下载完成，共演订阅同步硬链接失败，旧版保留：{error}"
                    report(f"{code} 共演订阅洗版同步失败，保留旧版并等待重试：{error}", "coappearance_wash_sync_failed")
                    results.append({"code": code, "title": active.get("title", ""), "state": "cleanup_failed", "progress": active.get("progress", 0), "message": active["message"]})
                    continue
            old = item.get("current")
            still_referenced = False
            if old:
                if old.get("local_existing"):
                    try:
                        remove_local_releases(old.get("local_paths", []), old["download_dir"], item.get("code", ""), old.get("local_roots"))
                        if active.get("shared_subscription_ids"):
                            subscriptions = {sub.get("id"): sub for sub in list_subscriptions() if sub.get("id")}
                            for subscription_id in active["shared_subscription_ids"]:
                                owner = subscriptions.get(subscription_id)
                                if not owner:
                                    continue
                                linked = scan_local_releases(owner["download_dir"]).get(code, [])
                                sibling_record = (all_records or {}).get(subscription_id, {}).get(code, {})
                                sibling_current = sibling_record.get("current") or {}
                                if linked and sibling_current.get("local_existing"):
                                    best_linked = max(linked, key=lambda entry: local_wash_rank(entry["rank"]))
                                    sibling_current["local_paths"] = [entry["path"] for entry in linked]
                                    sibling_current["rank"] = list(active.get("rank", best_linked["rank"]))
                                    sibling_current["title"] = active.get("title", best_linked["title"])
                    except AppError as error:
                        active["state"] = "cleanup_failed"
                        active["message"] = str(error)
                        results.append({"code": item.get("code", ""), "title": active.get("title", ""), "state": "cleanup_failed", "progress": active.get("progress", 0), "message": active["message"]})
                        continue
                elif old.get("hash") and old.get("hash") != active.get("hash"):
                    still_referenced = any(
                        release.get("hash") == old["hash"]
                        for subscription_items in (all_records or {}).values()
                        for other in subscription_items.values()
                        if other is not item
                        for release in (other.get("current"), other.get("pending"))
                        if release
                    )
                    if not still_referenced and old.get("owns_task", True):
                        try:
                            report(f"新版已完成，正在清理旧下载任务和数据：{code}。", "old_task_cleanup_started")
                            downloader.remove(old["hash"], True)
                            report(f"旧下载任务和数据已清理：{code}。", "old_task_cleanup_completed")
                        except AppError as error:
                            active["state"] = "cleanup_failed"
                            active["message"] = f"新版已下载完成，旧版本清理失败：{error}"
                            results.append({"code": item.get("code", ""), "title": active.get("title", ""), "state": "cleanup_failed", "progress": active.get("progress", 0), "message": active["message"]})
                            continue
                    elif still_referenced and old.get("owns_task", True):
                        owner_transferred = False
                        for subscription_items in (all_records or {}).values():
                            for other in subscription_items.values():
                                if other is item:
                                    continue
                                for reference in (other.get("current"), other.get("pending")):
                                    if reference and reference.get("hash") == old["hash"]:
                                        reference["owns_task"] = True
                                        old["owns_task"] = False
                                        owner_transferred = True
                                        break
                                if owner_transferred:
                                    break
                old["state"] = "superseded"
                if old.get("local_existing"):
                    old["message"] = "本地旧版文件已删除。"
                elif still_referenced:
                    old["message"] = "已由更高优先级版本替换，其他订阅仍在使用该任务。"
                elif old.get("owns_task") is False:
                    old["message"] = "已由更高优先级版本替换。原任务由其他用户或流程创建，未自动删除。"
                elif old.get("hash") and old.get("hash") != active.get("hash"):
                    old["message"] = "已由更高优先级版本替换，旧任务和数据已删除。"
                else:
                    old["message"] = "已由更高优先级版本替换。"
            item["current"] = active
            item.pop("pending", None)
            if active.get("owns_task", True):
                item["current"]["message"] = "下载完成。"
            elif active.get("already_installed"):
                item["current"]["message"] = "已确认 qBittorrent 中已有的新版本文件在订阅目录，旧版已完成替换。"
            else:
                item["current"]["message"] = "qBittorrent 已有的新版本经校验并在订阅目录确认，旧版已完成替换。"
        if active["state"] == "completed" and token and not active.get("local_existing"):
            subtitle_args = (active, code, token, performer, item.get("mteam_metadata"))
            if deferred_subtitles is None:
                _download_release_subtitles(*subtitle_args)
            else:
                deferred_subtitles.append(subtitle_args)
        results.append({"code": item.get("code", ""), "title": active.get("title", ""), "state": active["state"], "progress": active.get("progress", 0), "message": active.get("message", "")})


def _download_release_subtitles(active, code, token, performer, mteam_metadata=None):
    ranks = [active.get("rank", [0, 0, 0]), (mteam_metadata or {}).get("rank", [])]
    chinese_ranks = [rank[1] for rank in ranks if isinstance(rank, (list, tuple)) and len(rank) > 1]
    if not chinese_ranks or 2 in chinese_ranks or 1 not in chinese_ranks:
        return
    try:
        local_files = find_local_releases(active.get("download_dir", ""), code)
    except AppError as error:
        log_event(f"{code} 字幕检查跳过：无法读取影片目录：{error}", level="warning", event="subtitle_directory_unavailable", subscription=performer)
        return
    videos = [Path(item["path"]) for item in local_files if item.get("path") and Path(item["path"]).is_file()]
    if not videos:
        return
    pending_videos = [
        video for video in videos
        if not any(video.parent.glob(f"{video.stem}.MT.*"))
    ]
    if not pending_videos:
        return
    prior = active.get("subtitle_check") or {}
    current_paths = sorted(str(path) for path in pending_videos)
    same_files = prior.get("video_paths") == current_paths and prior.get("version") == SUBTITLE_CHECK_VERSION
    state = prior.get("state")
    checked_at = float(prior.get("checked_epoch", 0) or 0) if same_files else 0
    retry_interval = 24 * 3600 if state == "not_found" else 3600 if state == "failed" else 0
    if retry_interval and time.time() - checked_at < retry_interval:
        return
    try:
        torrent_id = active.get("id")
        if not torrent_id:
            active["subtitle_check"] = {"state": "failed", "message": "缺少影片 M-Team ID。", "checked_at": now_iso(), "checked_epoch": time.time(), "video_paths": current_paths, "version": SUBTITLE_CHECK_VERSION}
            log_event(f"{code} 字幕检查跳过：记录中没有影片 M-Team ID。", level="warning", event="subtitle_id_missing", subscription=performer)
            return
        result = mteam_subtitle_download(code, torrent_id, pending_videos, token)
    except MTeamRateLimitError:
        raise
    except AppError as error:
        active["subtitle_check"] = {
            "state": "failed", "message": str(error), "checked_at": now_iso(),
            "checked_epoch": time.time(), "video_paths": current_paths, "version": SUBTITLE_CHECK_VERSION,
        }
        log_event(f"{code} 外挂字幕下载失败：{error}", level="warning", event="subtitle_download_failed", subscription=performer)
        return
    active["subtitle_check"] = {
        **result, "state": result["status"], "checked_at": now_iso(), "checked_epoch": time.time(), "video_paths": current_paths, "version": SUBTITLE_CHECK_VERSION,
    }
    if result["status"] == "downloaded":
        log_event(
            f"{code} 已下载 M-Team 外挂字幕（下载量 {result['downloads']}）：{', '.join(Path(path).name for path in result['files'])}。",
            event="subtitle_download_completed", subscription=performer,
        )
    else:
        log_event(f"{code} 在 M-Team 字幕区没有找到可下载的中文字幕。", event="subtitle_not_found", subscription=performer)


def _download_existing_local_subtitles(code, local_items, record, token, performer):
    """Download bound external subtitles for local files whose M-Team metadata is cached."""
    local_files = record.get("local_files") or {}
    for item in local_items:
        if item.get("_id_binding_error"):
            continue
        video = Path(item.get("path", ""))
        if not video.is_file():
            continue
        metadata = local_files.get(str(video)) or (record.get("mteam_metadata") if len(local_items) == 1 else {}) or {}
        identifier = str(metadata.get("id", "")).strip()
        rank = metadata.get("rank") or item.get("rank") or [0, 0, 0]
        # Rank 2 means embedded Chinese; it must never trigger an external subtitle request.
        if not identifier or not isinstance(rank, (list, tuple)) or len(rank) < 2 or rank[1] not in (0, 1):
            continue
        if any(sidecar.suffix.casefold() in SUBTITLE_EXTENSIONS for sidecar in local_video_sidecars(video)):
            continue
        non_chinese = rank[1] == 0
        prior = metadata.get("subtitle_check") or {}
        paths = [str(video)]
        if prior.get("video_paths") == paths and prior.get("version") == SUBTITLE_CHECK_VERSION:
            checked_epoch = float(prior.get("checked_epoch", 0) or 0)
            retry_interval = 0 if non_chinese else 24 * 3600 if prior.get("state") == "not_found" else 3600 if prior.get("state") == "failed" else 0
            if retry_interval and time.time() - checked_epoch < retry_interval:
                continue
        try:
            result = mteam_subtitle_download(code, identifier, [video], token)
        except MTeamRateLimitError:
            raise
        except AppError as error:
            metadata["subtitle_check"] = {
                "state": "failed", "message": str(error), "checked_at": now_iso(),
                "checked_epoch": time.time(), "video_paths": paths, "version": SUBTITLE_CHECK_VERSION,
            }
            log_event(f"{code} 外挂字幕下载失败：{error}", level="warning", event="subtitle_download_failed", subscription=performer)
            continue
        metadata["subtitle_check"] = {
            **result, "state": result["status"], "checked_at": now_iso(),
            "checked_epoch": time.time(), "video_paths": paths, "version": SUBTITLE_CHECK_VERSION,
        }
        if result["status"] == "downloaded":
            updated_rank = list(rank)
            updated_rank[1] = max(1, updated_rank[1])
            metadata["rank"] = updated_rank
            metadata["subtitle_available"] = True
            record.setdefault("local_files", {})[str(video)] = metadata
            if non_chinese:
                try:
                    enriched = enrich_candidate_from_detail({
                        **metadata, "id": identifier, "code": code,
                        "title": metadata.get("title") or item.get("title") or video.name,
                    }, token)
                    metadata.update(candidate_metadata(enriched))
                    metadata["rank"][1] = max(1, metadata["rank"][1])
                except MTeamRateLimitError:
                    raise
                except AppError as error:
                    log_event(f"{code} 字幕已下载，详情刷新失败：{error}", level="warning", event="subtitle_metadata_failed", subscription=performer)
            log_event(
                f"{code} 已为本地影片下载 M-Team 外挂字幕（下载量 {result['downloads']}）：{', '.join(Path(path).name for path in result['files'])}。",
                event="subtitle_download_completed", subscription=performer,
            )
        else:
            log_event(f"{code} 在 M-Team 字幕区没有找到可下载的中文字幕。", event="subtitle_not_found", subscription=performer)


class MTeamFreeleechGate:
    def __init__(self, candidates, token):
        self.token = token
        self.initial = {str(item["id"]): item.get("_search_promotions") for item in candidates}
        self.refreshed = {}

    def require(self, candidate):
        identifier = str(candidate["id"])
        prefix = f"M-Team ID {identifier} 暂缓提交"
        initial = self.initial.get(identifier)
        if initial is None:
            raise MTeamFreeleechDeferred(f"{prefix}：搜索结果缺少免费状态。")
        query = (initial.keyword, initial.uncensored_only)
        snapshot = self.refreshed.get(query, initial)
        if snapshot.needs_refresh(identifier):
            check_requested_stop()
            try:
                _, snapshot = mteam_search_page(initial.keyword, self.token, uncensored_only=initial.uncensored_only)
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except AppError as error:
                raise MTeamFreeleechDeferred(f"{prefix}：刷新搜索结果失败。{error}") from error
            self.refreshed[query] = snapshot
        offer = snapshot.offers.get(identifier)
        if offer is None:
            raise MTeamFreeleechDeferred(f"{prefix}：刷新搜索结果后找不到该种子。")
        now = time.time()
        expiries = mteam_promotions.freeleech_expiries(offer, now)
        if not any(now < end for end in expiries):
            reason = "免费活动已结束" if expiries else "搜索结果未确认该种子当前免费"
            raise MTeamFreeleechDeferred(f"{prefix}：{reason}。")


def submit_candidate(subscription, candidate, token, downloader, item, *, minimum_grade=None, freeleech_gate=None):
    context = check_context()
    generation = context.generation if context is not None else 0
    root = subscription["download_dir"]
    code = candidate["code"]
    if not allows_subscription_language(subscription, candidate):
        raise NonChineseCandidateError("已开启排除非中文影片，跳过未确认有中文的版本。")
    scanned = context.scans.get(os.path.realpath(root)) if context is not None else None
    signatures = None
    if scanned is not None:
        signatures = candidate_file_signatures(scanned.get(code, ()))
    detail = candidate.get("_mteam_detail") or mteam_detail(candidate["id"], token)
    if not detail_contains_performer(detail, subscription["performer"]):
        raise PerformerMismatchError(f"M-Team 详情中未找到女优关键字“{subscription['performer']}”，已跳过 {candidate['code']}。")
    clean_candidate = {key: value for key, value in candidate.items() if not key.startswith("_")}
    if subscription.get("only_4k"):
        verified = enrich_candidate_from_detail(candidate, token, detail)
        if not allows_subscription_resolution(subscription, verified):
            raise CandidateFilterError(f"{code} · M-Team ID {candidate['id']}：详情核对后未确认是 4K，已跳过下载。")
        clean_candidate["resolution"] = verified["resolution"]
    if subscription.get("exclude_non_chinese", True):
        language = verified_candidate_language(candidate, detail)
        if language not in (1, 2):
            raise NonChineseCandidateError("M-Team 详情未确认有中文，未提交下载。")
        clean_candidate["rank"] = list(candidate["rank"])
        clean_candidate["rank"][1] = language
        if minimum_grade is not None and wash_rank(clean_candidate["rank"]) <= minimum_grade:
            raise NonChineseCandidateError("详情核对后的版本等级未高于现有版本，已跳过洗版。")
    if not clean_candidate.get("subtitle"):
        clean_candidate["subtitle"] = str(next((detail.get(key) for key in ("smallDescr", "small_descr", "subtitle", "subTitle") if detail.get(key)), "") or "")
    clean_candidate["subtitle_checked"] = True
    if freeleech_gate is not None:
        freeleech_gate.require(candidate)
    torrent_data = fetch_torrent(candidate["id"], token)
    check_requested_stop()
    while True:
        if freeleech_gate is not None:
            freeleech_gate.require(candidate)
        if context is None or context.generation == generation:
            break
        generation = context.generation
        if signatures is not None and signatures != candidate_file_signatures(find_local_releases(root, code)):
            raise AppError(f"{code} 的本地文件在限流等待期间发生变化，下轮将重新判断是否提交。")
        hashes = [release["hash"] for key in ("current", "pending")
                  if (release := (item or {}).get(key)) and release.get("hash")]
        if hashes and isinstance(downloader, CheckDownloader):
            downloader.list_tasks(hashes)
    check_requested_stop()
    download_dir = release_download_directory(subscription["download_dir"], candidate["code"])
    added = downloader.add(torrent_data, candidate["title"], download_dir)
    if isinstance(added, dict):
        info_hash = added["hash"]
        owns_task = bool(added.get("owned", False))
    else:
        info_hash = added
        owns_task = True
    if owns_task:
        message = "已提交到下载器。"
    else:
        existing = added.get("existing_task", {}) if isinstance(added, dict) else {}
        location = existing.get("content_path") or existing.get("save_path")
        already_installed = bool(existing_task_release_in_subscription(
            existing, subscription["download_dir"], candidate["code"], downloader, added.get("hash", ""),
        ))
        if already_installed:
            message = "qBittorrent 任务对应文件已在订阅目录；复用现有文件，不重复添加或创建硬链接。"
        else:
            message = "qBittorrent 中已有该种子，未重复添加；正在确认订阅目录中的目标文件，不自动硬链接。"
            if location:
                message += f" 下载器保存位置：{location}。"
        log_debug(get_settings(), f"qBittorrent 已有 {candidate['code']} 的相同种子，保存位置 {location or '未知'}，订阅目录文件已存在={already_installed}。", subscription["performer"])
        if isinstance(added, dict) and added.get("recheck_requested"):
            mapped = added.get("recheck_location")
            message += " 检测到任务数据缺失，已将任务目录切换为下载器路径并请求 qBittorrent 校验补下载。"
            if mapped:
                message += f" 当前下载器目录：{mapped}。"
        elif isinstance(added, dict) and added.get("recheck_skipped_paused"):
            message += " 检测到任务数据缺失，但下载任务已暂停；未自动启动，请在 qBittorrent 中恢复任务。"
    release = record_state({**clean_candidate, "hash": info_hash, "progress": 0, "owns_task": owns_task, "download_dir": subscription["download_dir"], "copy_required": False}, "downloading", message)
    if not owns_task and isinstance(added, dict):
        release["already_installed"] = already_installed
        release["existing_task_recheck_requested"] = bool(added.get("recheck_requested"))
        release["existing_task_recheck_skipped_paused"] = bool(added.get("recheck_skipped_paused"))
    return release


def candidate_file_signatures(items):
    signatures = {}
    for item in items:
        path = Path(item["path"])
        try:
            stamp = path.lstat()
        except FileNotFoundError:
            continue
        signatures[path] = (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns)
    return signatures


def existing_task_release_in_subscription(task, download_dir, code, downloader=None, info_hash=""):
    content_value = str((task or {}).get("content_path", "") or "")
    if not content_value:
        return False
    content = Path(content_value).resolve()
    root = Path(download_dir).resolve()
    try:
        content.relative_to(root)
    except ValueError:
        return False
    if not content.exists():
        return False
    try:
        releases = find_local_releases(str(root), code)
    except AppError:
        return ""
    local_paths = {str(Path(item["path"]).resolve()) for item in releases}
    if content.is_file():
        return str(content) if str(content) in local_paths else ""
    if not content.is_dir() or not info_hash or not callable(getattr(downloader, "list_task_files", None)):
        return ""
    save_value = str((task or {}).get("save_path", "") or "")
    if not save_value:
        return ""
    save_path = Path(save_value).resolve()
    try:
        torrent_files = downloader.list_task_files(info_hash)
    except (AppError, OSError, TypeError, ValueError):
        return ""
    for file_info in torrent_files:
        relative = str(file_info.get("name", "")).replace("\\", "/")
        relative_path = Path(relative)
        if not relative or relative_path.is_absolute() or ".." in relative_path.parts or relative_path.suffix.casefold() not in VIDEO_EXTENSIONS:
            continue
        target = (save_path / relative_path).resolve()
        if str(target) not in local_paths or not target.is_file():
            continue
        file_code = normalize_code(target.stem)
        if not file_code:
            file_code = next((normalize_code(parent.name) for parent in target.parents if normalize_code(parent.name)), "")
        if file_code == code:
            return str(target)
    return ""


def verified_local_candidate_file(current, download_dir, code):
    value = str((current or {}).get("verified_local_path", ""))
    if not value:
        return False
    path = Path(value)
    root = Path(download_dir).resolve()
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        stat = resolved.stat()
    except (OSError, ValueError):
        return False
    expected = (current or {}).get("verified_local_signature") or {}
    return (
        resolved.is_file()
        and normalize_code(resolved.stem) == code
        and int(expected.get("size", -1)) == stat.st_size
        and int(expected.get("mtime_ns", -1)) == stat.st_mtime_ns
    )


def bind_verified_candidate_to_local_file(current, candidate, local_items, record, download_dir, code):
    if not verified_local_candidate_file(current, download_dir, code):
        return False
    verified_path = str(Path(current["verified_local_path"]).resolve())
    item = next((value for value in local_items if str(Path(value["path"]).resolve()) == verified_path), None)
    if item is None:
        return False
    path = Path(verified_path)
    stat = path.stat()
    rank = apply_mediainfo_rank(candidate.get("rank", [0, 0, 0]), candidate.get("mediainfo", ""))
    metadata = {
        **(record.get("local_files") or {}).get(verified_path, {}),
        **candidate_metadata({**candidate, "rank": rank}),
        "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
        "rank_version": LOCAL_MTEAM_RANK_VERSION,
    }
    metadata.setdefault("id_source", "verified_qbittorrent_task")
    record.setdefault("local_files", {})[verified_path] = metadata
    record["mteam_metadata"] = candidate_metadata({**candidate, "rank": rank})
    item.update({"mteam_id": str(candidate["id"]), "rank": rank, "rank_source": "M-Team"})
    current["rank"] = rank
    current["title"] = candidate.get("title", current.get("title", code))
    return True


def search_subscription_releases(keywords, token, performer, *, uncensored_only=False):
    search_results = []
    seen_search_results = set()
    for keyword in keywords:
        check_requested_stop()
        log_event(f"正在搜索 M-Team：{keyword}。", event="mteam_search_started", subscription=performer)
        matched_results = mteam_search(keyword, token, uncensored_only=uncensored_only)
        log_event(f"搜索“{keyword}”返回 {len(matched_results)} 条资源。", event="mteam_search_completed", subscription=performer)
        for item in matched_results:
            unique_id = str(item.get("id", "") or "")
            identity = ("id", unique_id) if unique_id else ("candidate", item.get("code", ""), item.get("title", ""))
            if identity in seen_search_results:
                continue
            seen_search_results.add(identity)
            search_results.append(item)
    return search_results


def mteam_labels_contain(labels, expected):
    label_fields = ("name", "label", "labelName", "label_name", "tag", "text", "title", "value")
    container_fields = ("data", "items", "labels", "list", "tags")
    found = []

    def collect(value):
        if isinstance(value, dict):
            for key in label_fields:
                item = value.get(key)
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
            for key in container_fields:
                if key in value:
                    collect(value[key])
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect(item)
        elif isinstance(value, str) and value.strip():
            found.append(value.strip())

    collect(labels)
    target = expected.casefold()
    return any(item.casefold() == target for item in found)


def uncensored_keyword_match(text, keywords):
    normalized = str(text or "").casefold()
    for keyword in keywords:
        terms = [term.casefold() for term in keyword.split() if term]
        if terms and all(term in normalized for term in terms):
            return True
    return False


def filter_uncensored_release_candidates(items, keywords, token, performer="", settings=None):
    keywords = normalize_uncensored_keywords(keywords)
    accepted = []
    rejected_no_label = 0
    rejected_no_keyword = 0
    detail_failures = 0
    details = {}
    for original in items:
        check_requested_stop()
        candidate = dict(original)
        # Production search results always carry labels_new (possibly empty).
        # Preserve callers that already supply normalized candidates without raw
        # search metadata; they cannot be evaluated by this M-Team-specific gate.
        if "labels_new" not in candidate:
            accepted.append(candidate)
            continue
        if not mteam_labels_contain(candidate.get("labels_new", []), "AI破解"):
            rejected_no_label += 1
            log_debug(settings or {}, f"{candidate.get('code', '未知番号')} 候选 {candidate.get('id', '')} 跳过：labelsNew 不含 AI破解 标签。", performer)
            continue
        small_descr = str(candidate.get("small_descr", "") or "")
        if uncensored_keyword_match(small_descr, keywords):
            accepted.append(candidate)
            continue

        identifier = str(candidate.get("id", "") or "")
        try:
            detail = candidate.get("_mteam_detail") or details.get(identifier)
            if detail is None:
                detail = mteam_detail(identifier, token)
                details[identifier] = detail
            descr = str(detail.get("descr") or detail.get("description") or "")
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except AppError as error:
            detail_failures += 1
            log_debug(settings or {}, f"{candidate.get('code', '未知番号')} 候选 {identifier} 跳过：详情 descr 读取失败（{error}）。", performer)
            continue

        if uncensored_keyword_match(f"{small_descr}\n{descr}", keywords):
            candidate["_mteam_detail"] = detail
            accepted.append(candidate)
        else:
            rejected_no_keyword += 1
            log_debug(settings or {}, f"{candidate.get('code', '未知番号')} 候选 {identifier} 跳过：smallDescr 与详情 descr 均不满足识别关键字条件。", performer)

    if rejected_no_label or rejected_no_keyword or detail_failures:
        log_event(
            f"LTX 无码破解筛选：通过 {len(accepted)} 条，缺少 AI破解 标签 {rejected_no_label} 条，关键字不匹配 {rejected_no_keyword} 条，详情读取失败 {detail_failures} 条。",
            event="uncensored_candidate_filter", subscription=performer,
        )
    return accepted


def filter_4k_release_candidates(items, settings, performer):
    accepted = []
    for candidate in items:
        check_requested_stop()
        detail = candidate.get("_mteam_detail")
        resolution_rank = explicit_resolution_rank(candidate.get("resolution"))
        if detail is not None or resolution_rank != candidate["rank"][0]:
            try:
                candidate = enrich_candidate_from_detail(candidate, settings["mteam_token"], detail)
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except AppError as error:
                log_debug(settings, f"{candidate['code']} 核对 4K 分辨率失败：{error}", performer)
                continue
        if candidate["rank"][0] == 2:
            accepted.append(candidate)

    skipped = len(items) - len(accepted)
    if skipped:
        log_event(f"仅下载4K影片：跳过 {skipped} 条非 4K 或分辨率未确认的候选。",
                  event="mteam_4k_candidate_filter", subscription=performer)
    return accepted


def process_subscription(subscription, records, settings, downloader, results, refresh_existing_info=False,
                         local_scan_cache=None, local_task_cache=None, *, on_submission=None, deferred_subtitles=None):
    if deferred_subtitles is None:
        deferred_subtitles = []
    if local_task_cache is None:
        local_task_cache = {}
    skip_new_downloads = subscription.get("skip_new_downloads", False)
    uncensored_only = subscription.get("uncensored_only", True)
    only_4k = subscription.get("only_4k", False)
    subscriptions_by_id = {item.get("id"): item for item in list_subscriptions() if item.get("id")}
    subscriptions_by_id[subscription["id"]] = subscription
    subscription_records = records.setdefault(subscription["id"], {})
    local_dirs = [subscription["download_dir"]]
    local_subscriptions = [subscription]
    if settings.get("local_multi_disk_wash", False):
        performer_key = normalized_performer_name(subscription.get("performer", ""))
        local_subscriptions.extend(
            item for item in list_subscriptions()
            if item.get("id") != subscription["id"]
            and normalized_performer_name(item.get("performer", "")) == performer_key
        )
        local_dirs.extend(
            item.get("download_dir", "") for item in local_subscriptions
        )
    local_dirs = list(dict.fromkeys(directory for directory in local_dirs if directory))
    local_releases = {}
    scans_by_directory = {}
    log_event(f"开始扫描本地目录，共 {len(local_dirs)} 个。", event="local_scan_started", subscription=subscription["performer"])
    for directory in local_dirs:
        check_requested_stop()
        cache_key = os.path.realpath(directory)
        if settings.get("cleanup_orphan_sidecars", False):
            removed_sidecars, removed_dirs = cleanup_orphan_sidecars(
                directory, excluded_dirs=[settings.get("subtitle_collection_dir", "")],
            )
            if removed_sidecars or removed_dirs:
                invalidate_local_scans(directory)
                if local_scan_cache is not None:
                    local_scan_cache.pop(cache_key, None)
                log_event(
                    f"自动清理：孤立配套文件 {len(removed_sidecars)} 个，空目录 {len(removed_dirs)} 个。",
                    event="orphan_sidecars_cleaned",
                    subscription=subscription["performer"],
                )
        if check_context() is not None:
            scanned = scan_local_releases(directory)
        elif local_scan_cache is not None and cache_key not in local_scan_cache:
            local_scan_cache[cache_key] = scan_local_releases(directory)
            scanned = local_scan_cache[cache_key]
        else:
            scanned = local_scan_cache[cache_key] if local_scan_cache is not None else scan_local_releases(directory)
        scans_by_directory[cache_key] = scanned
    own_scan_key = os.path.realpath(subscription["download_dir"])
    search_results = []
    candidate_results = []
    submission_options = {}
    if skip_new_downloads:
        log_event("已开启「仅刮削不下载」，跳过订阅搜索，处理本地影片资料并同步已有下载任务。",
                  event="local_scan_downloads_disabled", subscription=subscription["performer"])
    else:
        keywords = subscription_search_keywords(subscription)
        search_results = search_subscription_releases(
            keywords, settings["mteam_token"], subscription["performer"], uncensored_only=uncensored_only,
        )
        candidate_results = search_results
        if settings.get("block_vr_videos"):
            candidate_results = [
                item for item in search_results
                if "VR" not in item["code"].upper() and "【VR】" not in item["title"].upper()
            ]
            blocked_vr_count = len(search_results) - len(candidate_results)
            if blocked_vr_count:
                log_event(f"屏蔽VR视频：已跳过 {blocked_vr_count} 条下载候选。",
                          event="mteam_vr_candidate_filter", subscription=subscription["performer"])
        if uncensored_only:
            candidate_results = filter_uncensored_release_candidates(
                candidate_results, settings.get("uncensored_keywords", ["LTX"]), settings["mteam_token"],
                subscription["performer"], settings,
            )
        if only_4k:
            candidate_results = filter_4k_release_candidates(candidate_results, settings, subscription["performer"])
        if settings.get("freeleech_only"):
            submission_options["freeleech_gate"] = MTeamFreeleechGate(candidate_results, settings["mteam_token"])
    context = check_context()
    candidates = best_candidates(candidate_results)
    blacklist = set(subscription.get("blacklist", []))
    blocked_codes = sorted(candidates.keys() & blacklist)
    candidates = {code: candidate for code, candidate in candidates.items() if code not in blacklist}
    deferred_details = []
    for directory in local_dirs:
        check_requested_stop()
        cache_key = os.path.realpath(directory)
        scanned = scans_by_directory[cache_key]
        if context is not None and cache_key not in context.scans:
            scanned = scan_local_releases(directory)
        scans_by_directory[cache_key] = scanned
    local_code_counts = {}
    if settings.get("local_multi_disk_wash", False):
        for scanned in scans_by_directory.values():
            for code, items in scanned.items():
                local_code_counts[code] = local_code_counts.get(code, 0) + len(items)
    duplicate_codes = {code for code, count in local_code_counts.items() if count > 1}
    for directory in local_dirs:
        cache_key = os.path.realpath(directory)
        scanned = scans_by_directory[cache_key]
        directory_owners = [
            owner for owner in local_subscriptions
            if os.path.realpath(owner.get("download_dir", "")) == cache_key
        ]
        for owner in directory_owners:
            owner_records = records.setdefault(owner["id"], {})
            bind_missing_local_mteam_ids(owner, scanned, owner_records, downloader, local_task_cache, settings,
                                         priority_codes=candidates.keys() | duplicate_codes, deferred_details=deferred_details)
        for code, items in scanned.items():
            local_releases.setdefault(code, []).extend(items)
    if settings.get("local_multi_disk_wash", False):
        duplicates = {code for code, items in local_releases.items() if len(items) > 1}
        if duplicates:
            local_before = sum(len(local_releases[code]) for code in duplicates)
            log_event(
                f"本地洗版阶段开始：核对 {len(duplicates)} 个有重复文件的番号。",
                event="local_wash_phase_started", subscription=subscription["performer"],
            )
            local_records = [records.get(owner["id"], {}) for owner in local_subscriptions]
            local_releases = prepare_local_wash_metadata(
                local_releases, local_records, settings.get("mteam_token", ""),
                subscription["performer"], refresh_existing_info,
            )
            tasks = check_task_snapshot(downloader, local_task_cache)
            local_releases = wash_local_duplicate_releases(
                local_dirs[0], local_releases, subscription["performer"], downloader,
                tasks, records, allowed_dirs=local_dirs,
            )
            kept_paths = {
                str(Path(item["path"]).resolve())
                for items in local_releases.values() for item in items
            }
            for cache_key, scanned in scans_by_directory.items():
                for code, items in list(scanned.items()):
                    retained = [item for item in items if str(Path(item["path"]).resolve()) in kept_paths]
                    if retained:
                        scanned[code] = retained
                    else:
                        scanned.pop(code, None)
                if local_scan_cache is not None:
                    local_scan_cache[cache_key] = scanned
            local_after = sum(len(local_releases.get(code, ())) for code in duplicates)
            log_event(
                f"本地洗版阶段完成：核对 {len(duplicates)} 个番号，清理 {local_before - local_after} 个本地版本。",
                event="local_wash_phase_completed", subscription=subscription["performer"],
            )
    log_event(f"本地扫描完成，识别到 {sum(len(items) for items in local_releases.values())} 个视频、{len(local_releases)} 个番号。", event="local_scan_completed", subscription=subscription["performer"])
    refresh_codes = set(subscription_records) | set(local_releases)
    search_by_code = {}
    for item in candidate_results:
        search_by_code.setdefault(item.get("code", ""), []).append(item)
    if not skip_new_downloads:
        for code in sorted(refresh_codes):
            hits = search_by_code.get(code, [])
            if not hits:
                log_debug(settings, f"{code} 搜索诊断：此番号存在本地文件或订阅记录，但 M-Team 本轮搜索没有返回该番号候选。", subscription["performer"])
                continue
            summaries = "\n".join(describe_search_candidate(item, index) for index, item in enumerate(hits, 1))
            log_debug(settings, f"{code} 搜索诊断：找到 {len(hits)} 个候选。\n{summaries}", subscription["performer"])
        log_debug(settings, f"搜索词“{'；'.join(keywords)}”合并解析出 {len(candidates)} 个番号：{', '.join(sorted(candidates)) or '无'}。", subscription["performer"])
        for code in sorted(candidates.keys() & refresh_codes):
            check_requested_stop()
            chosen = candidates[code]
            log_debug(settings, f"{code} 候选选择：{describe_search_candidate(chosen)}。", subscription["performer"])
        if blocked_codes:
            log_debug(settings, f"黑名单过滤番号：{', '.join(blocked_codes)}。", subscription["performer"])
    refreshed_existing = {}
    def refresh_local_rank(code):
        check_requested_stop()
        record = subscription_records.get(code)
        if not record:
            return
        saved = record.get("mteam_metadata") or {}
        current = record.get("current") or {}
        identifier = saved.get("id") or current.get("id")
        current_rank = current.get("rank", saved.get("rank", [0, 0, 0]))
        needs_rank_lookup = wash_rank(current_rank) == (0, 0)
        if not identifier or not str(identifier).isdigit() or not (refresh_existing_info or needs_rank_lookup):
            return
        seed = {
            "id": str(identifier), "code": code,
            "title": saved.get("title") or current.get("title") or code,
            "rank": saved.get("rank") or current.get("rank", [0, 0, 0]),
            "resolution": saved.get("resolution", ""),
            "video_codec": saved.get("video_codec", ""),
            "metadata_complete": False,
        }
        try:
            refreshed = enrich_candidate_from_detail(seed, settings["mteam_token"])
            record["mteam_metadata"] = candidate_metadata(refreshed)
            if current and (refresh_existing_info or needs_rank_lookup):
                current["rank"] = list(refreshed["rank"])
                current["resolution"] = refreshed.get("resolution", current.get("resolution", ""))
                current["video_codec"] = refreshed.get("video_codec", current.get("video_codec", ""))
            refreshed_existing[code] = refreshed
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except AppError:
            return
    candidate_generation = context.generation if context is not None else 0
    excluded_language = 0
    for code, candidate in candidates.items():
        check_requested_stop()
        if context is not None and context.generation != candidate_generation:
            for directory in local_dirs:
                scans_by_directory[os.path.realpath(directory)] = scan_local_releases(directory)
            local_releases.clear()
            for scanned in scans_by_directory.values():
                for local_code, items in scanned.items():
                    local_releases.setdefault(local_code, []).extend(items)
            candidate_generation = context.generation
        if subscription.get("exclude_non_chinese", True):
            chosen = select_chinese_candidate(search_by_code[code], settings["mteam_token"], only_4k=only_4k)
            if chosen is None:
                excluded_language += 1
                log_debug(settings, f"跳过 {code}：搜索结果未确认有中文版本。", subscription["performer"])
                continue
            candidate = candidates[code] = chosen
        if code in refresh_codes:
            refresh_local_rank(code)
        record = subscription_records.get(code)
        if record:
            record.pop("shared_local", None)
        if settings.get("debug_mode"):
            log_debug(settings, describe_candidate_check(code, candidate, local_releases.get(code, []), record), subscription["performer"])
        saved_metadata = (record or {}).get("mteam_metadata") or {}
        saved_complete = metadata_is_complete(saved_metadata)
        same_saved_id = bool(saved_metadata.get("id")) and str(saved_metadata.get("id", "")) == str(candidate.get("id", ""))
        same_saved_candidate = saved_complete and same_saved_id and candidate.get("metadata_complete") is not False
        force_refresh = refresh_existing_info and code in refresh_codes
        cached_refresh = refreshed_existing.get(code)
        already_refreshed = cached_refresh and str(cached_refresh.get("id", "")) == str(candidate.get("id", ""))
        refreshed = bool(already_refreshed)
        rank_mismatch_refreshed = False
        if already_refreshed:
            candidate = cached_refresh
            candidates[code] = candidate
        elif force_refresh or (candidate.get("metadata_complete") is False and not same_saved_candidate and "_mteam_detail" not in candidate):
            try:
                candidate = enrich_candidate_from_detail(candidate, settings["mteam_token"])
                candidates[code] = candidate
                refreshed = True
            except MTeamRateLimitError:
                raise
            except AppError:
                pass
        elif same_saved_candidate:
            saved_rank = tuple(saved_metadata.get("rank", [0, 0, 0]))
            search_rank = tuple(candidate.get("rank", [0, 0, 0]))
            verification = record.get("rank_verification") or {}
            verification_key = [str(candidate["id"]), subscription["performer"], list(search_rank), list(saved_rank)]
            verified_at = verification.get("checked_at", 0)
            reuse_verified = (
                search_rank != saved_rank
                and verification.get("key") == verification_key
                and isinstance(verified_at, (int, float))
                and 0 <= time.time() - verified_at < MTEAM_RANK_RECHECK_SECONDS
            )
            if search_rank != saved_rank and not reuse_verified:
                log_debug(settings, f"{code} 的 M-Team ID {candidate['id']} 搜索分级 {search_rank} 与缓存 {saved_rank} 不一致，强制核对详情 MediaInfo。", subscription["performer"])
                try:
                    detail = mteam_detail(candidate["id"], settings["mteam_token"], force_refresh=True)
                    if not detail_contains_performer(detail, subscription["performer"]):
                        raise PerformerMismatchError(f"M-Team 详情中未找到女优关键字“{subscription['performer']}”，已跳过 {code}。")
                    candidate = enrich_candidate_from_detail(candidate, settings["mteam_token"], detail)
                    candidates[code] = candidate
                    refreshed = True
                    rank_mismatch_refreshed = True
                    record["mteam_metadata"] = candidate_metadata(candidate)
                    if metadata_is_complete(record["mteam_metadata"]):
                        verification_key[-1] = list(candidate["rank"])
                        record["rank_verification"] = {"key": verification_key, "checked_at": time.time()}
                    for tracked in (record.get("pending"), record.get("current")):
                        if tracked and str(tracked.get("id", "")) == str(candidate.get("id", "")):
                            tracked["rank"] = list(candidate["rank"])
                            tracked["resolution"] = candidate.get("resolution", tracked.get("resolution", ""))
                            tracked["video_codec"] = candidate.get("video_codec", tracked.get("video_codec", ""))
                except MTeamRateLimitError:
                    raise
                except AppError as error:
                    log_event(f"{code} 同一 M-Team ID 的缓存分级与搜索分级不一致，详情核对失败，保留现有版本：{error}", level="warning", event="rank_mismatch_detail_failed", subscription=subscription["performer"])
                    continue
            else:
                if reuse_verified:
                    performance_count("rank_recheck_hits")
                candidate = {
                    **candidate,
                    "rank": saved_metadata.get("rank", candidate["rank"]),
                    "resolution": saved_metadata.get("resolution", candidate.get("resolution", "")),
                    "video_codec": saved_metadata.get("video_codec", candidate.get("video_codec", "")),
                    "metadata_complete": True,
                }
                candidates[code] = candidate
        if record and same_saved_id and not saved_complete:
            for tracked in (record.get("pending"), record.get("current")):
                if tracked and str(tracked.get("id", "")) == str(candidate.get("id", "")):
                    tracked["rank"] = list(candidate["rank"])
                    tracked["resolution"] = candidate.get("resolution", tracked.get("resolution", ""))
                    tracked["video_codec"] = candidate.get("video_codec", tracked.get("video_codec", ""))
        if local_releases.get(code) and (record is None or (not record.get("current") and not record.get("pending"))):
            found = local_releases[code]
            best_local = max(found, key=lambda item: local_wash_rank(item["rank"]))
            current = record_state({
                "id": "", "code": code, "title": best_local["title"], "rank": best_local["rank"],
                "hash": "", "owns_task": False, "local_existing": True,
                "local_paths": [item["path"] for item in found], "download_dir": subscription["download_dir"], "progress": 100,
            }, "completed", "订阅目录中已存在该番号，已标记为完成。")
            record = record or {"code": code}
            record["current"] = current
            subscription_records[code] = record
        if record and (record.get("current") or {}).get("local_existing"):
            local_items = local_releases.get(code, [])
            if local_items:
                best_local = max(local_items, key=lambda item: local_wash_rank(item["rank"]))
                record["current"].update({
                    "title": best_local["title"], "rank": best_local["rank"],
                    "local_paths": [item["path"] for item in local_items],
                    "local_roots": local_dirs if settings.get("local_multi_disk_wash", False) else [subscription["download_dir"]],
                })
            existing_paths = record["current"].get("local_paths", [])
            if not any(Path(value).is_file() for value in existing_paths) and record["current"].get("owns_task", True):
                record.pop("current", None)
                record.pop("shared_local", None)
        if record and local_releases.get(code):
            cache_local_file_mteam_metadata(
                subscription, {code: local_releases[code]}, search_results,
                {code: record}, settings["mteam_token"], refresh_existing_info,
            )
            path_record_sources = [records.get(owner.get("id"), {}) for owner in local_subscriptions]
            apply_local_file_mteam_ranks(code, local_releases[code], path_record_sources)
            current_local = record.get("current") or {}
            if current_local.get("local_existing") and local_releases[code]:
                best_local = max(local_releases[code], key=lambda item: local_wash_rank(item["rank"]))
                current_local["rank"] = list(best_local["rank"])
                current_local["title"] = best_local["title"]
        if record and not record.get("pending") and (record.get("current") or {}).get("state") == "missing":
            record.pop("current", None)
            record.pop("last_error", None)
            record.pop("retry_after", None)
        if not allows_subscription_language(subscription, candidate):
            excluded_language += 1
            log_debug(settings, f"跳过 {code}：核对后未确认有中文版本。", subscription["performer"])
            continue
        if not allows_subscription_resolution(subscription, candidate):
            log_debug(settings, f"跳过 {code}：详情核对后未确认是 4K。", subscription["performer"])
            continue
        indexed_siblings = find_indexed_local_releases(code, subscription["id"])
        coappearance_releases = []
        if indexed_siblings:
            try:
                detail = candidate.get("_mteam_detail") or mteam_detail(candidate["id"], settings["mteam_token"])
                shared_rank = list(candidate["rank"])
                shared_rank[1] = verified_candidate_language(candidate, detail)
                for sibling in indexed_siblings:
                    owner = subscriptions_by_id.get(sibling["subscription_id"])
                    if (owner and allows_subscription_language(owner, {"rank": shared_rank})
                            and allows_subscription_resolution(owner, {"rank": shared_rank})
                            and detail_contains_performer(detail, owner.get("performer", ""))):
                        coappearance_releases.append({**sibling, "download_dir": owner["download_dir"]})
            except MTeamRateLimitError:
                raise
            except AppError as error:
                log_event(f"{code} 共演订阅版本核验失败，暂不纳入跨订阅洗版：{error}", level="warning", event="coappearance_rank_check_failed", subscription=subscription["performer"])
        eligible_shared = [
            item for item in coappearance_releases
            if allows_subscription_language(subscription, item) and allows_subscription_resolution(subscription, item)
        ]
        if eligible_shared and not local_releases.get(code) and (record is None or record.get("current") is None):
            shared = max(eligible_shared, key=lambda item: (local_wash_rank(item["rank"]), item["mtime_ns"]))
            try:
                link_local_release_to_subscription(shared["path"], subscription["download_dir"], code)
                own_scan_key = os.path.realpath(subscription["download_dir"])
                refreshed_local = scan_local_releases(subscription["download_dir"])
                if local_scan_cache is not None:
                    local_scan_cache[own_scan_key] = refreshed_local
                scans_by_directory[own_scan_key] = refreshed_local
                local_releases[code] = refreshed_local.get(code, [])
                if not local_releases[code]:
                    raise AppError("影片已创建链接，但无法从目标目录识别其番号。")
                best_local = max(local_releases[code], key=lambda item: local_wash_rank(item["rank"]))
                record = record or {"code": code}
                record["current"] = record_state({
                    "id": "", "code": code, "title": best_local["title"], "rank": best_local["rank"],
                    "hash": "", "owns_task": False, "local_existing": True,
                    "local_paths": [item["path"] for item in local_releases[code]],
                    "download_dir": subscription["download_dir"], "progress": 100,
                }, "completed", "已复用其他订阅的共演影片，参与跨订阅洗版比较。")
                subscription_records[code] = record
            except AppError as error:
                log_event(f"{code} 无法复用共演订阅中的本地影片：{error}", level="warning", event="coappearance_link_failed", subscription=subscription["performer"])
        coappearance_releases = [
            item for item in coappearance_releases
            if not subscriptions_by_id[item["subscription_id"]].get("skip_new_downloads", False)
        ]
        if record and (record.get("current") or {}).get("local_existing") and coappearance_releases:
            current_local = record["current"]
            all_local_paths = list(dict.fromkeys([
                *current_local.get("local_paths", []),
                *(item["path"] for item in coappearance_releases),
            ]))
            roots = list(dict.fromkeys([
                *current_local.get("local_roots", [subscription["download_dir"]]),
                *(item["download_dir"] for item in coappearance_releases),
            ]))
            current_local["local_paths"] = all_local_paths
            current_local["local_roots"] = roots
            current_local["shared_subscription_ids"] = list(dict.fromkeys(item["subscription_id"] for item in coappearance_releases))
            best_shared = max(coappearance_releases, key=lambda item: (local_wash_rank(item["rank"]), item["mtime_ns"]))
            if local_wash_rank(best_shared["rank"]) > local_wash_rank(current_local.get("rank")):
                current_local["rank"] = list(best_shared["rank"])
                current_local["title"] = candidate["title"]
        coappearance_ids = {item["subscription_id"] for item in coappearance_releases}
        shared_pending = next((
            other_record.get("pending")
            for owner_id, subscription_items in records.items()
            if owner_id in coappearance_ids and owner_id != subscription["id"]
            for other_record in [subscription_items.get(code, {})]
            if other_record.get("pending")
            and str(other_record["pending"].get("id", "")) == str(candidate.get("id", ""))
            and allows_subscription_language(subscription, other_record["pending"])
            and allows_subscription_resolution(subscription, other_record["pending"])
        ), None)
        if shared_pending:
            shared_pending_ids = set(shared_pending.get("shared_subscription_ids") or [])
            shared_pending_ids.add(subscription["id"])
            shared_pending["shared_subscription_ids"] = sorted(shared_pending_ids)
            message = "共演订阅已在下载此版本；完成后会同步硬链接到当前目录。"
            log_event(f"{code} {message}", event="coappearance_upgrade_reused", subscription=subscription["performer"])
            results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "upgrading", "message": message})
            continue
        if record is not None:
            if code not in refreshed_existing and ((force_refresh and refreshed) or (not saved_complete and (not saved_metadata or same_saved_id))):
                record["mteam_metadata"] = candidate_metadata(candidate)
        if record is None:
            try:
                pending = submit_candidate(subscription, candidate, settings["mteam_token"], downloader, None, **submission_options)
                subscription_records[code] = {"code": code, "current": pending, "mteam_metadata": candidate_metadata(pending)}
                if on_submission:
                    on_submission()
                results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "downloading", "message": pending.get("message", "已提交到下载器。")})
            except (PerformerMismatchError, CandidateFilterError, MTeamFreeleechDeferred) as error:
                results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "skipped", "message": str(error)})
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except AppError as error:
                subscription_records[code] = {"code": code, "last_error": str(error), "retry_after": time.time() + 3600, "mteam_metadata": candidate_metadata(candidate)}
                results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "failed", "message": str(error)})
            continue
        current = record.get("pending") or record.get("current")
        if record.get("pending"):
            pending = record["pending"]
            if str(candidate.get("id", "")) == str(pending.get("id", "")):
                log_debug(settings, f"跳过 {code}：相同 M-Team ID 已在待下载/洗版任务中跟踪。", subscription["performer"])
                if local_wash_rank(candidate["rank"]) > local_wash_rank(pending.get("rank")):
                    pending["rank"] = list(candidate["rank"])
                    pending["resolution"] = candidate.get("resolution", pending.get("resolution", ""))
                    pending["video_codec"] = candidate.get("video_codec", pending.get("video_codec", ""))
                    record["mteam_metadata"] = candidate_metadata(candidate)
                continue
            if wash_rank(candidate["rank"]) > wash_rank(pending["rank"]):
                reason = upgrade_reason(pending["rank"], candidate["rank"])
                replacement = None
                try:
                    replacement = submit_candidate(
                        subscription, candidate, settings["mteam_token"], downloader, record,
                        minimum_grade=wash_rank(pending["rank"]), **submission_options,
                    )
                    if replacement.get("hash") != pending.get("hash"):
                        downloader.remove(pending["hash"], True)
                    record["pending"] = replacement
                    if coappearance_releases:
                        record["pending"]["shared_subscription_ids"] = list(dict.fromkeys(item["subscription_id"] for item in coappearance_releases))
                    record["pending"]["upgrade_reason"] = reason
                    record["pending"]["message"] = f"发现更高优先级版本（{reason}），已替换待下载版本。"
                    if on_submission:
                        on_submission()
                    results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "upgrading", "message": record["pending"]["message"]})
                except (PerformerMismatchError, CandidateFilterError, MTeamFreeleechDeferred) as error:
                    results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "skipped", "message": str(error)})
                except (MTeamRateLimitError, MTeamRequestInterrupted):
                    raise
                except AppError as error:
                    if replacement and replacement.get("hash") != pending.get("hash"):
                        try:
                            downloader.remove(replacement["hash"], True)
                        except AppError:
                            pass
                    pending["message"] = f"更高版本提交失败，当前下载继续：{error}"
            continue
        current = record.get("current")
        if current is None:
            if time.time() < record.get("retry_after", 0):
                log_debug(settings, f"跳过 {code}：仍在失败重试冷却期，剩余约 {int(record['retry_after'] - time.time())} 秒。", subscription["performer"])
                continue
            try:
                record["current"] = submit_candidate(subscription, candidate, settings["mteam_token"], downloader, record, **submission_options)
                record.pop("last_error", None)
                record.pop("retry_after", None)
                if on_submission:
                    on_submission()
            except (PerformerMismatchError, CandidateFilterError, MTeamFreeleechDeferred) as error:
                results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "skipped", "message": str(error)})
            except (MTeamRateLimitError, MTeamRequestInterrupted):
                raise
            except AppError as error:
                record["last_error"] = str(error)
                record["retry_after"] = time.time() + 3600
                results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "failed", "message": str(error)})
            continue
        local_items = local_releases.get(code, [])
        installed_ids = {str(item.get("mteam_id", "")) for item in local_items if item.get("mteam_id")}
        candidate_id = str(candidate.get("id", ""))
        same_tracked_id = bool(candidate_id) and str(current.get("id", "")) == candidate_id
        verified_installed = (
            same_tracked_id and current.get("state") == "completed"
            and current.get("owns_task") is False
            and verified_local_candidate_file(current, subscription["download_dir"], code)
        )
        if same_tracked_id and (not local_items or candidate_id in installed_ids or verified_installed):
            if verified_installed and candidate_id not in installed_ids and local_items:
                try:
                    reconciled = bind_verified_candidate_to_local_file(
                        current, candidate, local_items, record, subscription["download_dir"], code,
                    )
                except OSError:
                    reconciled = False
                if reconciled:
                    log_event(
                        f"{code} 已核实本地文件属于 M-Team ID {candidate_id}，同步了本地 ID/等级；该版本已完成，无需重复洗版。",
                        event="verified_release_reconciled", subscription=subscription["performer"],
                    )
                else:
                    log_event(
                        f"{code} 已跟踪 M-Team ID {candidate_id} 且任务完成，但本地文件无法与验证路径对应；跳过同 ID 重复提交。",
                        level="warning", event="verified_release_path_mismatch", subscription=subscription["performer"],
                    )
            else:
                log_debug(settings, f"跳过 {code}：M-Team ID {candidate.get('id')} 已由本地文件 ID 或记录确认安装，当前状态为 {current.get('state', '未知')}。", subscription["performer"])
            continue
        if same_tracked_id:
            log_debug(settings, f"{code} 的记录 ID {candidate_id} 对应文件已不存在，改按本地现存版本等级比较。", subscription["performer"])
        current_rank = tuple(current.get("rank", [0, 0, 0]))
        best_local = max(local_items, key=lambda item: local_wash_rank(item["rank"]), default=None)
        local_rank = tuple(best_local["rank"]) if best_local else (0, 0, 0)
        reference = "当前记录"
        reference_id = current.get("id")
        if local_items and candidate_id not in installed_ids and any(item.get("mteam_id") for item in local_items):
            current_rank = local_rank
            reference, reference_id = "本地版本", best_local.get("mteam_id")
        elif wash_rank(local_rank) > wash_rank(current_rank):
            current["rank"] = list(local_rank)
            current_rank = local_rank
            reference, reference_id = "本地版本", best_local.get("mteam_id")
        elif best_local and current.get("local_existing") and current_rank == local_rank:
            reference, reference_id = "本地版本", best_local.get("mteam_id")
        candidate_grade = wash_rank(candidate["rank"])
        reference_grade = wash_rank(current_rank)

        def log_wash_decision(decision):
            if not settings.get("debug_mode"):
                return
            candidate_description = describe_version_rank(candidate["rank"])
            reference_description = describe_version_rank(current_rank)
            if candidate_id:
                candidate_description += f"（M-Team ID {candidate_id}）"
            if reference_id:
                reference_description += f"（M-Team ID {reference_id}）"
            log_debug(settings, f"{code} 洗版判断 · {decision}\n候选版本 · {candidate_description}\n{reference} · {reference_description}",
                      subscription["performer"])

        if reference_grade == (0, 0):
            can_replace_unknown_local = (
                current.get("local_existing")
                and subscription.get("wash_enabled", True)
                and candidate_grade > (0, 0)
            )
            if not can_replace_unknown_local:
                log_wash_decision("当前版本等级未知，暂不洗版")
                results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "upgrade_available", "message": "当前版本等级未知，为避免自动替换成较低版本，已跳过洗版。"})
                continue
        if candidate_grade <= reference_grade:
            log_wash_decision("分辨率和中文等级相同，无需洗版" if candidate_grade == reference_grade else "候选版本等级较低，保留现有版本")
            if rank_mismatch_refreshed and local_items:
                candidate_resolution, candidate_language = rank_dimension_labels(candidate["rank"])
                current_resolution, current_language = rank_dimension_labels(current_rank)
                results.append({
                    "subscription": subscription["performer"], "code": code,
                    "title": candidate["title"], "state": "skipped",
                    "message": f"已核对 M-Team ID {candidate_id} 的详情 MediaInfo：{candidate_resolution} · {candidate_language}；本地为 {current_resolution} · {current_language}，没有更高洗版等级。",
                })
            continue
        if not subscription.get("wash_enabled", True):
            log_wash_decision("发现更高版本，当前订阅的洗版已关闭")
            results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "upgrade_available", "message": "发现更高优先级版本，洗版当前已关闭。"})
            continue
        if time.time() < record.get("retry_after", 0):
            log_wash_decision("发现更高版本，等待上次失败后的重试")
            continue
        try:
            reason = upgrade_reason(current_rank, candidate["rank"])
            log_wash_decision(f"准备提交更高版本（{reason}）")
            record["pending"] = submit_candidate(
                subscription, candidate, settings["mteam_token"], downloader, record, minimum_grade=reference_grade,
                **submission_options,
            )
            if coappearance_releases:
                record["pending"]["shared_subscription_ids"] = list(dict.fromkeys(item["subscription_id"] for item in coappearance_releases))
            record.pop("retry_after", None)
            record.pop("last_error", None)
            record["pending"]["state"] = "upgrading"
            record["pending"]["upgrade_reason"] = reason
            record["pending"]["message"] = f"洗版原因：{reason}。更高优先级版本正在下载；完成后将清理旧版。"
            if on_submission:
                on_submission()
            results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "upgrading", "message": record["pending"]["message"]})
        except (PerformerMismatchError, CandidateFilterError, MTeamFreeleechDeferred) as error:
            results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "skipped", "message": str(error)})
        except (MTeamRateLimitError, MTeamRequestInterrupted):
            raise
        except AppError as error:
            record["last_error"] = str(error)
            record["retry_after"] = time.time() + 3600
            results.append({"subscription": subscription["performer"], "code": code, "title": candidate["title"], "state": "failed", "message": str(error)})
    if excluded_language:
        log_event(f"排除非中文影片：跳过 {excluded_language} 个未确认有中文版本的番号。",
                  event="non_chinese_filtered", subscription=subscription["performer"])
    refresh_bound_local_details(deferred_details, settings["mteam_token"], subscription["performer"])
    if not skip_new_downloads:
        for code in sorted(refresh_codes - candidates.keys()):
            refresh_local_rank(code)
    existing_upgrade_records = {
        code: record for code, record in subscription_records.items()
        if record.get("pending")
        and record["pending"].get("state") == "upgrading"
        and record["pending"].get("owns_task") is False
    }
    if existing_upgrade_records:
        immediate_results = []
        log_event(
            f"正在核对 {len(existing_upgrade_records)} 个 qBittorrent 已有的洗版任务状态。",
            event="downloader_sync_started", subscription=subscription["performer"],
        )
        poll_downloader_records(
            downloader, existing_upgrade_records, immediate_results, records,
            subscription["performer"], settings["mteam_token"], deferred_subtitles=deferred_subtitles,
        )
        for updated in immediate_results:
            previous = next((item for item in reversed(results)
                             if item.get("subscription") == subscription["performer"]
                             and item.get("code") == updated.get("code")
                             and item.get("state") == "upgrading"), None)
            if previous:
                previous.update(updated)
            else:
                results.append({"subscription": subscription["performer"], **updated})
        log_event("已有洗版任务状态已核对。", event="downloader_sync_completed", subscription=subscription["performer"])

    for args in deferred_subtitles:
        check_requested_stop()
        _download_release_subtitles(*args)
    own_local_releases = scans_by_directory.get(own_scan_key, {})
    context = check_context()
    if context is not None and own_scan_key not in context.scans:
        own_local_releases = scan_local_releases(subscription["download_dir"])
    if skip_new_downloads:
        for code in own_local_releases:
            subscription_records.setdefault(code, {"code": code})
        cache_local_file_mteam_metadata(
            subscription, own_local_releases, search_results, subscription_records,
            settings["mteam_token"], refresh_existing_info,
        )
    for code, items in own_local_releases.items():
        check_requested_stop()
        record = subscription_records.get(code)
        if record:
            _download_existing_local_subtitles(code, items, record, settings["mteam_token"], subscription["performer"])
    if context is not None and own_scan_key not in context.scans:
        own_local_releases = scan_local_releases(subscription["download_dir"])
    rows = index_subscription_videos(subscription["id"], own_local_releases, subscription_records)
    if rows:
        log_event("正在同步本地封面、截图和 NFO。", event="local_artwork_sync_started", subscription=subscription["performer"])
    sync_subscription_covers(subscription, rows, records, settings)


def _run_poll_once(status):
    previous_context = check_context()
    previous_downloader = getattr(MTEAM_POLL_CACHE, "downloader", None)
    MTEAM_POLL_CACHE.execution = CheckContext()
    try:
        return _run_poll_once_impl(status)
    finally:
        MTEAM_POLL_CACHE.execution = previous_context
        MTEAM_POLL_CACHE.downloader = previous_downloader


def _run_poll_once_impl(status):
    MTEAM_POLL_CACHE.active = {"details": {}, "options": {}}
    trigger = status["trigger"]
    subscription_id = status["subscription_id"]
    refresh_existing_info = status["refresh_existing_info"]
    settings = {}
    subscriptions = []
    records = {}
    local_scan_cache = {}
    local_task_cache = {}
    completed_subscription_ids = set(status["completed_subscription_ids"])
    MTEAM_POLL_CACHE.completed_subscription_ids = completed_subscription_ids
    try:
        check_requested_stop()
        settings = get_settings()
        subscriptions = list_subscriptions()
        if subscription_id:
            subscriptions = [item for item in subscriptions if item.get("id") == subscription_id]
            if subscriptions:
                status["performer"] = subscriptions[0]["performer"]
        records = read_json(RECORDS_FILE, {})
        cleanup_records = [records.get(subscription_id, {})] if subscription_id else records.values()
        for subscription_records in cleanup_records:
            for code, item in list(subscription_records.items()):
                if EPISODE_CODE_RE.fullmatch(str(code)) and not any(
                    release and release.get("hash") for release in (item.get("current"), item.get("pending"))
                ):
                    del subscription_records[code]
        if trigger == "manual":
            retry_records = [records.get(subscription_id, {})] if subscription_id else records.values()
            for subscription_records in retry_records:
                for item in subscription_records.values():
                    if item.get("last_error"):
                        item.pop("retry_after", None)
        if not settings.get("mteam_token"):
            raise AppError("请先配置 M-Team 存取令牌。")
        if not subscriptions:
            raise AppError("未找到要检查的订阅。" if subscription_id else "请先添加至少一个女优订阅。")
        context = check_context()
        selected_ids = {item["id"] for item in subscriptions if item["id"] not in completed_subscription_ids}
        tracked_hashes = {
            release["hash"] for identifier in selected_ids
            for item in records.get(identifier, {}).values()
            for release in (item.get("current"), item.get("pending"))
            if release and release.get("hash") and not release.get("local_existing")
            and release.get("state") not in ("failed", "superseded")
        }
        downloader = CheckDownloader(Downloader(settings["downloader"]), context, tracked_hashes)
        MTEAM_POLL_CACHE.downloader = downloader
        local_task_cache = context.task_cache
        try:
            classification = migrate_qb_subscription_task_classification(
                downloader.downloader, records, list_subscriptions(),
            )
            if classification and not classification.get("already_migrated"):
                log_event(
                    f"qBittorrent 旧任务分类补齐完成：识别 {classification['tasks']} 个订阅任务，"
                    f"新增标签 {classification['tagged']} 个，设置分类 {classification['categorized']} 个。",
                    event="qb_subscription_classification_migrated",
                    subscription="后台服务",
                )
        except (AppError, OSError, CheckStopped) as error:
            if isinstance(error, CheckStopped):
                raise
            log_event(
                f"qBittorrent 旧任务分类补齐失败，将在后续检查重试：{error}",
                level="warning", event="qb_subscription_classification_migration_failed",
                subscription="后台服务",
            )
        for subscription in subscriptions:
            if subscription.get("id") in completed_subscription_ids:
                continue
            context.metrics = {}
            context.stages = {}
            context.wait_seconds = 0.0
            context.pace_seconds = 0.0
            subscription_started = time.perf_counter()
            MTEAM_POLL_CACHE.performer = subscription["performer"]
            check_requested_stop()
            log_event("开始搜索。", event="subscription_started", subscription=subscription["performer"])
            first_result = len(status["results"])
            try:
                if hasattr(downloader, "progress_callback"):
                    downloader.progress_callback = lambda message, event, performer=subscription["performer"]: log_event(message, event=event, subscription=performer)
                if Path(subscription["download_dir"]).is_dir():
                    videos = scan_local_releases(subscription["download_dir"])
                    archive_subscription_videos(subscription, videos, downloader, local_task_cache, records)
                subscription_records = records.get(subscription["id"], {})
                for item in subscription_records.values():
                    for release in (item.get("pending"), item.get("current")):
                        if release and release.get("hash"):
                            release["download_dir"] = subscription["download_dir"]
                tracked_hashes = {
                    release.get("hash")
                    for item in subscription_records.values()
                    for release in (item.get("pending"), item.get("current"))
                    if release and release.get("hash") and release.get("state") not in ("completed", "failed", "superseded")
                }
                log_event(f"正在同步下载器任务状态（{len(tracked_hashes)} 个活动任务）。", event="downloader_sync_started", subscription=subscription["performer"])
                deferred_subtitles = []
                poll_downloader_records(downloader, subscription_records, status["results"], records, subscription["performer"],
                                        settings["mteam_token"], deferred_subtitles=deferred_subtitles)
                log_event("下载器任务状态同步完成。", event="downloader_sync_completed", subscription=subscription["performer"])
                first_release_result = len(status["results"])
                submission_count = 0

                def save_submission():
                    nonlocal submission_count
                    submission_count += 1
                    if "first_submission" not in context.stages:
                        context.stages["first_submission"] = max(0, time.perf_counter() - subscription_started - context.wait_seconds)
                    write_json(RECORDS_FILE, records)

                process_subscription(
                    subscription, records, settings, downloader, status["results"], refresh_existing_info,
                    local_scan_cache, local_task_cache, on_submission=save_submission, deferred_subtitles=deferred_subtitles,
                )
                for item in status["results"][first_release_result:]:
                    detail = " ".join(part for part in (item.get("code", ""), item.get("state", ""), item.get("title", ""), item.get("message", "")) if part)
                    log_event(detail or "订阅处理完成。", level="error" if item.get("state") in ("failed", "missing", "copy_failed", "cleanup_failed") else "info", event="release", subscription=subscription["performer"])
                states = [item.get("state") for item in status["results"][first_release_result:]]
                log_event(
                    f"订阅检查完成。登记下载或洗版 {submission_count} 项，"
                    f"跳过 {states.count('skipped')} 项，失败 {states.count('failed')} 项。",
                    event="subscription_completed", subscription=subscription["performer"],
                )
            except (MTeamRateLimitError, MTeamRequestInterrupted, CheckStopped):
                if not check_stop_requested():
                    del status["results"][first_result:]
                raise
            except AppError as error:
                status["results"].append({"subscription": subscription["performer"], "state": "failed", "message": str(error)})
                log_event(str(error), level="error", event="subscription_failed", subscription=subscription["performer"])
            finally:
                write_json(RECORDS_FILE, records)
                context.report(settings, subscription["performer"])
            completed_subscription_ids.add(subscription["id"])
            status["completed_subscription_ids"] = sorted(completed_subscription_ids)
            write_json(STATUS_FILE, status)
        status["state"] = "completed"
        status["message"] = f"检查完成，共处理 {len(status['results'])} 条资源状态。"
    except CheckStopped as error:
        status.update(state="stopped", message=str(error))
    except MTeamRequestInterrupted as error:
        cooldown = read_json(MTEAM_LIMIT_FILE, {})
        status.update(state="waiting_retry" if cooldown.get("retry_at", 0) > time.time() else "running",
                      retry_at=cooldown.get("retry_at", 0), message=str(error))
        log_event(str(error), level="warning", event="request_interrupted", subscription=MTEAM_POLL_CACHE.performer)
    except MTeamRateLimitError as error:
        previous_limit = read_json(MTEAM_LIMIT_FILE, {})
        consecutive, retry_after = rate_limit_retry_delay(error, previous_limit)
        subscription_name = next((item["performer"] for item in list_subscriptions() if item.get("id") == subscription_id), "") if subscription_id else getattr(MTEAM_POLL_CACHE, "performer", "")
        retry_at = time.time() + retry_after
        checkpoint = {key: status[key] for key in ("trigger", "subscription_id", "refresh_existing_info", "completed_subscription_ids", "round_id", "run_id")}
        write_json(MTEAM_LIMIT_FILE, {**checkpoint, "retry_at": retry_at, "retry_after": retry_after,
                                     "consecutive_rate_limits": consecutive, "limited_performer": subscription_name})
        status.update(state="waiting_retry", retry_at=retry_at, message=f"{error} 连续第 {consecutive} 次限流，{retry_after} 秒后继续。")
        log_event(status["message"], level="error", event="rate_limited", subscription=subscription_name)
    except AppError as error:
        status["state"] = "failed"
        status["message"] = str(error)
        log_event(str(error), level="error", event="failed")
    except Exception as error:
        traceback.print_exc()
        status["state"] = "failed"
        status["message"] = f"检查失败：{error}"
        log_event(status["message"], level="error", event="failed")
    MTEAM_POLL_CACHE.active = None
    MTEAM_POLL_CACHE.performer = ""
    return status


def run_poll(trigger, subscription_id="", refresh_existing_info=False, *, resume=None):
    if not SCHEDULE_FILE.exists():
        write_json(SCHEDULE_FILE, initial_scan_schedule_state())
    try:
        previous = read_json(STATUS_FILE, {})
        error_message = ""
    except AppError as error:
        previous, error_message = {}, str(error)
    resume = resume or {}
    run_id = resume.get("run_id") or uuid.uuid4().hex
    round_id = resume.get("round_id") or run_id
    if resume.get("run_id") == previous.get("run_id") == run_id:
        resume = {**resume, **previous}
    trigger = resume.get("trigger", trigger)
    subscription_id = resume.get("subscription_id", subscription_id)
    status = {
        "state": "running", "run_id": run_id, "round_id": round_id, "trigger": trigger,
        "subscription_id": subscription_id, "refresh_existing_info": bool(resume.get("refresh_existing_info", refresh_existing_info)),
        "started_at": resume.get("started_at") or now_iso(), "completed_at": "", "last_scan_at": "",
        "completed_subscription_ids": resume.get("completed_subscription_ids", []),
        "results": resume.get("results", []), "message": "正在检查 M-Team 订阅。",
    }
    MTEAM_POLL_CACHE.run_id = run_id
    MTEAM_POLL_CACHE.round_id = round_id
    try:
        if not resume.get("round_id"):
            log_poll_round_separator("开始", trigger, subscription_id, round_id)
        log_event("恢复未完成的检查。" if resume else "开始检查订阅。", event="started")
        while not error_message:
            if check_stop_requested(run_id):
                status.update(state="stopped", message="本轮检查已停止，已保存处理进度。")
                break
            cooldown = read_json(MTEAM_LIMIT_FILE, {})
            deadline = float(cooldown.get("retry_at", 0) or 0)
            if deadline > time.time():
                status.update(state="waiting_retry", retry_at=deadline, message="M-Team 限流，冷却结束后继续检查。")
                write_json(STATUS_FILE, status)
                performer = cooldown.get("limited_performer", "")
                log_event(status["message"], event="retry_waiting", subscription=performer)
                try:
                    wait_for_check_deadline(deadline)
                except CheckStopped:
                    status.update(state="stopped", message="本轮检查已停止，限流等待已取消。")
                    break
                except MTeamRequestInterrupted:
                    return status
                log_event("限流冷却结束，继续检查未完成的订阅。", event="retry_resuming", subscription=performer)
            status.update(state="running", retry_at=0, message="正在检查 M-Team 订阅。")
            write_json(STATUS_FILE, status)
            status = _run_poll_once(status)
            if status["state"] not in ("running", "waiting_retry"):
                break
            write_json(STATUS_FILE, status)
            if STOP_SCHEDULER or status["state"] == "running":
                return status
        if error_message:
            status.update(state="failed", message=error_message)
        with file_lock():
            if status["state"] == "completed" and check_stop_requested(run_id):
                status.update(state="stopped", message="本轮检查已停止，已保存处理进度。")
            cooldown = read_json(MTEAM_LIMIT_FILE, {})
            if cooldown and not cooldown.get("repair_job_id"):
                if float(cooldown.get("retry_at", 0) or 0) > time.time():
                    write_json(MTEAM_LIMIT_FILE, {"retry_at": cooldown["retry_at"], "resume": False})
                else:
                    MTEAM_LIMIT_FILE.unlink(missing_ok=True)
            timestamp = now_iso()
            status.update(completed_at=timestamp, last_scan_at=timestamp, retry_at=0, retry_in=0)
            record_scheduled_run(trigger, timestamp)
            write_json(STATUS_FILE, status)
            if check_stop_requested(run_id):
                CHECK_STOP_FILE.unlink(missing_ok=True)
        if status["state"] == "completed":
            save_completed_queue_task(queue_check_entry(status, {}, state="completed"))
        level, separator = {"failed": ("error", "结束 · 失败"), "stopped": ("warning", "结束 · 已停止")}.get(status["state"], ("success", "结束"))
        log_event(status["message"], level=level, event=status["state"])
        log_poll_round_separator(separator, trigger, subscription_id, round_id)
        return status
    finally:
        MTEAM_POLL_CACHE.run_id = ""
        MTEAM_POLL_CACHE.round_id = ""
        MTEAM_POLL_CACHE.completed_subscription_ids = set()


def run_mteam_id_backfill_request(request):
    subscription_id = request.get("subscription_id", "")
    subscription = next((item for item in list_subscriptions() if item.get("id") == subscription_id), None)
    status = {
        "job_id": request.get("job_id", uuid.uuid4().hex), "subscription_id": subscription_id,
        "performer": subscription.get("performer", "") if subscription else "",
        "state": "running", "phase": "starting", "completed": 0, "total": 0,
        "message": "正在启动 M-Team ID 补全。", "started_at": now_iso(),
    }
    write_mteam_id_backfill_status(status)
    MTEAM_POLL_CACHE.active = {"details": {}, "options": {}}
    MTEAM_POLL_CACHE.performer = status["performer"]
    log_event("开始补全本地视频的 M-Team ID。", event="mteam_id_backfill_started", subscription=status["performer"])

    last_logged_progress = ""

    def update_progress(progress):
        nonlocal last_logged_progress
        status.update(progress)
        status["state"] = "running"
        status["updated_at"] = now_iso()
        write_mteam_id_backfill_status(status)
        if progress.get("phase") != last_logged_progress and progress.get("phase") not in ("matching", "details", "subtitles"):
            log_event(progress.get("message", "正在补全。"), event="mteam_id_backfill_progress", subscription=status["performer"])
            last_logged_progress = progress.get("phase")
        elif progress.get("phase") in ("matching", "details") and progress.get("total") and progress.get("completed") == progress.get("total"):
            log_event(progress.get("message", "补全进度已更新。"), event="mteam_id_backfill_progress", subscription=status["performer"])

    try:
        if subscription is None:
            raise AppError("订阅已删除，无法继续补全 M-Team ID。")
        summary = backfill_subscription_mteam_ids(subscription_id, progress_callback=update_progress)
        status.update({"state": "completed", "phase": "completed", "completed": 1, "total": 1, "summary": summary, "message": "M-Team ID 补全完成。", "completed_at": now_iso()})
        write_mteam_id_backfill_status(status)
        log_event("M-Team ID 补全后台任务完成。", level="success", event="mteam_id_backfill_completed", subscription=status["performer"])
    except Exception as error:
        status.update({"state": "failed", "message": str(error), "error": str(error), "completed_at": now_iso()})
        write_mteam_id_backfill_status(status)
        log_event(f"M-Team ID 补全失败：{error}", level="error", event="mteam_id_backfill_failed", subscription=status["performer"])
    finally:
        MTEAM_POLL_CACHE.active = None
        MTEAM_POLL_CACHE.performer = ""


def recover_interrupted_mteam_id_backfills():
    statuses = read_mteam_id_backfill_statuses()
    interrupted = [item for item in statuses.values() if item.get("state") == "running"]
    if not interrupted:
        return
    with file_lock():
        requests = read_scan_requests()
        for status in interrupted:
            subscription_id = status.get("subscription_id", "")
            if not any(item.get("action") == "mteam_id_backfill" and item.get("subscription_id") == subscription_id for item in requests):
                requests.insert(0, {"action": "mteam_id_backfill", "job_id": status.get("job_id", uuid.uuid4().hex), "subscription_id": subscription_id, "created_at": now_iso()})
            status.update({"state": "queued", "phase": "queued", "message": "后台重启后已恢复补全任务，将从本地扫描重新开始。", "completed": 0, "total": 0})
            write_mteam_id_backfill_status(status)
        write_json(REQUEST_FILE, requests)


def read_scan_schedule_state():
    try:
        return read_json(SCHEDULE_FILE, {})
    except AppError as error:
        log_event(str(error), level="error", event="state_error")
        return {}


def scheduler_last_run():
    scheduled = read_scan_schedule_state()
    value = scheduled.get("last_run_at")
    if value:
        try:
            return datetime.datetime.fromisoformat(value).timestamp()
        except (TypeError, ValueError, OverflowError):
            pass
    elif "last_run_at" in scheduled:
        return 0.0
    try:
        status = read_json(STATUS_FILE, {})
    except AppError as error:
        log_event(str(error), level="error", event="state_error")
        return 0.0
    if status.get("trigger") == "manual" or (status.get("run_id") and status.get("state") in ("running", "waiting_retry")):
        return 0.0
    value = status.get("last_scan_at") or status.get("completed_at") or status.get("started_at")
    if not value:
        return 0.0
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.0


def initial_scan_schedule_state():
    legacy = scheduler_last_run()
    return {"last_run_at": datetime.datetime.fromtimestamp(
        legacy, datetime.timezone.utc).isoformat(timespec="seconds") if legacy else ""}


def record_scheduled_run(trigger, timestamp=None):
    if trigger not in SCHEDULED_SCAN_LABELS:
        return False
    state = read_scan_schedule_state()
    state["last_run_at"] = timestamp or now_iso()
    write_json(SCHEDULE_FILE, state)
    return True


def fixed_scan_slot(settings, reference, *, forward):
    """Find a calendar occurrence in NAS local time, choosing the first occurrence during a repeated hour."""
    local = datetime.datetime.fromtimestamp(reference)
    day = local.date()
    days_between = 1
    if settings["scan_schedule"] == "weekly":
        day -= datetime.timedelta(days=(day.weekday() - settings["scan_weekday"]) % 7)
        days_between = 7
    step = datetime.timedelta(days=days_between if forward else -days_between)
    hour, minute = map(int, settings["scan_time"].split(":"))
    while True:
        wall_time = datetime.datetime.combine(day, datetime.time(hour, minute))
        # Round trips exclude local times skipped by a clock change. Both folds can be
        # valid when the clock goes back; treat them as one occurrence.
        stamps = (wall_time.replace(fold=fold).timestamp() for fold in (0, 1))
        slot = min((stamp for stamp in stamps if datetime.datetime.fromtimestamp(stamp) == wall_time), default=None)
        if slot is not None and (slot > reference if forward else slot <= reference):
            return slot
        day += step


def due_fixed_scan_slot(settings, state, now):
    started = state.get("scheduler_started_at", 0)
    if not started or not active_fixed_schedule(settings):
        return None
    slot = fixed_scan_slot(settings, now, forward=False)
    if (slot >= started and slot > settings.get("fixed_schedule_since", 0)
            and slot > state.get("last_fixed_slot_at", 0)):
        return slot
    return None


def claim_fixed_scan(settings):
    if not due_fixed_scan_slot(settings, read_scan_schedule_state(), time.time()):
        return ""
    with file_lock():
        if STOP_SCHEDULER or DISABLED_FILE.exists() or read_scan_requests():
            return ""
        settings = get_settings()
        state = read_scan_schedule_state()
        slot = due_fixed_scan_slot(settings, state, time.time())
        if slot is None:
            return ""
        state["last_fixed_slot_at"] = slot
        write_json(SCHEDULE_FILE, state)
        return FIXED_SCAN_TRIGGERS[settings["scan_schedule"]]


def recover_interrupted_poll():
    try:
        status = read_json(STATUS_FILE, {})
    except AppError as error:
        status = {"state": "failed", "results": [], "trigger": "recovery"}
        message = str(error)
    else:
        if status.get("state") != "running":
            return False
        if status.get("run_id"):
            return False
        message = "上次检查未正常完成，已恢复调度状态。"
    try:
        has_queued_requests = has_queued_scans()
    except AppError:
        has_queued_requests = False
    timestamp = now_iso()
    status.update({
        "state": "queued" if has_queued_requests else "failed",
        "message": "上次检查已中断，正在继续处理排队任务。" if has_queued_requests else message,
        "completed_at": timestamp,
        "last_scan_at": timestamp,
    })
    record_scheduled_run(status.get("trigger", ""), timestamp)
    write_json(STATUS_FILE, status)
    log_event(status["message"], level="error" if not has_queued_requests else "info", event="scheduler_recovered")
    return True


def run_due_cover_index_cleanup():
    stamp = DATA_ROOT / "last-cover-index-cleanup.json"
    try:
        last = read_json(stamp, {}).get("last_run_at")
        if isinstance(last, (int, float)) and 0 <= time.time() - last < COVER_INDEX_CLEANUP_INTERVAL:
            return
        removed = clean_orphan_cover_index()
        if not STOP_SCHEDULER and not DISABLED_FILE.exists():
            write_json(stamp, {"last_run_at": time.time()})
        if removed:
            log_event(f"封面索引清理完成：移除 {removed} 条无订阅引用的记录。", event="local_cover_cleanup_completed")
    except (AppError, OSError, RuntimeError, sqlite3.Error) as error:
        log_event(f"封面索引清理失败，将在下次空闲时重试：{error}。", level="warning", event="local_cover_cleanup_failed")


def scheduler_loop():
    global STOP_SCHEDULER
    started_at = time.time()
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    (DATA_ROOT / "scheduler.pid").write_text(str(os.getpid()), encoding="ascii")
    log_event("后台调度器已启动。", event="scheduler_started")
    signal.signal(signal.SIGTERM, lambda _signum, _frame: _stop())
    signal.signal(signal.SIGINT, lambda _signum, _frame: _stop())
    recover_interrupted_poll()
    recover_interrupted_mteam_id_backfills()
    recover_data_repairs()
    with file_lock():
        schedule = read_scan_schedule_state()
        if "last_run_at" not in schedule:
            schedule.update(initial_scan_schedule_state())
        schedule["scheduler_started_at"] = started_at
        write_json(SCHEDULE_FILE, schedule)
    last_run = scheduler_last_run()
    next_cleanup_check = 0.0
    next_library_backfill = 0.0
    next_thumbnail_batch = 0.0
    thumbnail_after = 0
    while not STOP_SCHEDULER and not DISABLED_FILE.exists():
        try:
            cooldown = read_json(MTEAM_LIMIT_FILE, {})
            retry_pending = pending_mteam_retry(cooldown)
            status = read_json(STATUS_FILE, {})
            unfinished = status if status.get("run_id") and status.get("state") in ("running", "waiting_retry") else None
            request = {} if retry_pending or unfinished else pop_scan_request()
            settings = get_settings()
            due = (settings["auto_scan"] and settings["scan_schedule"] == "interval"
                   and time.time() - last_run >= settings["poll_interval_minutes"] * 60)
            fixed_trigger = ""
            if not (retry_pending or unfinished or request) and active_fixed_schedule(settings):
                fixed_trigger = claim_fixed_scan(settings)
            if retry_pending or unfinished or request or due or fixed_trigger:
                thumbnail_after = 0
                next_thumbnail_batch = 0.0
            if retry_pending and cooldown.get("repair_job_id"):
                run_data_repair_request({"job_id": cooldown["repair_job_id"]})
            elif unfinished or retry_pending:
                resume = unfinished or cooldown
                run_poll(resume.get("trigger", "scheduled"), resume=resume)
                last_run = scheduler_last_run()
            elif request and request.get("action") == "repair_data":
                run_data_repair_request(request)
            elif request and request.get("action") == "mteam_id_backfill":
                run_mteam_id_backfill_request(request)
            elif request or due or fixed_trigger:
                run_trigger = request.get("trigger", fixed_trigger or "scheduled")
                run_poll(run_trigger, request.get("subscription_id", ""), request.get("refresh_existing_info", False))
                if run_trigger in SCHEDULED_SCAN_LABELS:
                    last_run = scheduler_last_run()
            elif time.monotonic() >= next_cleanup_check:
                next_cleanup_check = time.monotonic() + 60
                run_due_cover_index_cleanup()
            elif time.monotonic() >= next_library_backfill:
                next_library_backfill = time.monotonic() + 60
                if backfill_library_nfo_batch():
                    next_library_backfill = time.monotonic() + 5
            elif time.monotonic() >= next_thumbnail_batch:
                next_thumbnail_batch = time.monotonic() + 60
                try:
                    after = backfill_library_thumbnails_batch(thumbnail_after)
                    thumbnail_after = after or 0
                    next_thumbnail_batch = time.monotonic() + (LIBRARY_THUMBNAIL_IDLE_RESWEEP if after is None else 0)
                except (AppError, OSError, sqlite3.Error):
                    # An optional cache must not change the current scan or repair status.
                    pass
        except Exception as error:
            message = f"后台调度器执行异常：{error}"
            try:
                current = read_json(STATUS_FILE, {})
            except AppError:
                current = {}
            current.update({"state": "failed", "message": message, "completed_at": now_iso()})
            write_json(STATUS_FILE, current)
            log_event(message, level="error", event="scheduler_error")
            traceback.print_exc()
            time.sleep(5)
        time.sleep(2)
    (DATA_ROOT / "scheduler.pid").unlink(missing_ok=True)


def _stop():
    global STOP_SCHEDULER
    STOP_SCHEDULER = True


def read_body():
    try:
        length = int(os.environ.get("CONTENT_LENGTH", "0"))
        if length > 1024 * 1024:
            raise AppError("请求内容超过限制。")
        return json.loads(sys.stdin.buffer.read(length) or b"{}")
    except (ValueError, json.JSONDecodeError) as error:
        raise AppError("请求内容不是有效 JSON。") from error


def request_path():
    path = os.environ.get("PATH_INFO", "") or "/"
    if "index.cgi" in path:
        path = path.split("index.cgi", 1)[1] or "/"
    return path or "/"


def emit(status, content_type, body, *, download_filename="", cache_control="no-store"):
    sys.stdout.write(f"Status: {status}\r\nContent-Type: {content_type}\r\nCache-Control: {cache_control}\r\n")
    if download_filename:
        filename = urllib.parse.quote(download_filename, safe="")
        sys.stdout.write(f"Content-Disposition: attachment; filename=\"{filename}\"; filename*=UTF-8''{filename}\r\n")
    sys.stdout.write("\r\n")
    if isinstance(body, bytes):
        sys.stdout.flush()
        sys.stdout.buffer.write(body)
    else:
        sys.stdout.write(body)


def emit_json(status, value):
    emit(status, "application/json; charset=utf-8", json.dumps(value, ensure_ascii=False))


def versioned_image_cache_control(query_string):
    query = urllib.parse.parse_qs(query_string)
    version = query.get("v", [""])[0]
    if version.isdecimal():
        return "private, max-age=31536000, immutable"
    return "no-store"


def render_poster_watermark_preview(query_string):
    # The preview always uses the bundled poster, with unsaved controls passed in the URL.
    if len(query_string) > 256:
        raise AppError("水印预览参数无效。")
    query = urllib.parse.parse_qs(query_string, keep_blank_values=True)
    resolution = query.get("resolution_label", ["4K"])[0]
    if resolution not in {"4K", "1080P"}:
        raise AppError("预览分辨率无效。")
    labels, positions = [], {}
    for kind, label in (("language", "外挂中文"), ("resolution", resolution), ("year", "2025")):
        position = query.get(kind, [""])[0]
        if not position:
            continue
        if position not in {"top_left", "top_right", "bottom_left", "bottom_right"}:
            raise AppError("水印预览位置无效。")
        positions[kind] = position
        labels.append(label)
    source = cover_images.read_file(WEB_ROOT / "poster-labels" / "preview-poster.png")
    try:
        return cover_images.crop_poster(source, ".png", labels, positions, already_cropped=True) if labels else source
    except ValueError as error:
        raise AppError(f"海报水印预览失败：{error}") from error


def handle_request():
    path = request_path()
    method = os.environ.get("REQUEST_METHOD", "GET").upper()
    try:
        if path == "/api/settings" and method == "GET":
            result = public_settings()
        elif path == "/api/settings" and method == "POST":
            result = save_settings(read_body())
        elif path == "/api/app-update" and method in ("GET", "POST"):
            result = get_app_update(force=method == "POST")
        elif path == "/api/poster-watermark-preview" and method == "GET":
            image = render_poster_watermark_preview(os.environ.get("QUERY_STRING", ""))
            emit("200 OK", "image/png", image)
            return
        elif path == "/api/actresses" and method == "GET":
            query = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""))
            if query.keys() & {"limit", "keyword", "after"}:
                result = actress_page(query.get("keyword", [""])[0], query.get("limit", [50])[0],
                                      query.get("after", [None])[0])
            else:
                result = list_actresses()
        elif path == "/api/actresses/names" and method == "GET":
            result = actress_name_options()
        elif path == "/api/actresses" and method == "POST":
            result = save_actress_translation(read_body())
        elif path == "/api/actresses/add" and method == "POST":
            result = save_actress_translation(read_body(), create=True)
        elif path == "/api/actresses/merge" and method == "POST":
            result = merge_actress_name(read_body())
        elif path == "/api/actresses/profile" and method == "POST":
            result = get_actress_profile(read_body())
        elif method == "POST" and (profile_route := re.fullmatch(r"/api/subscriptions/([^/]+)/actress-profile", path)):
            result = get_subscription_actress_profile(profile_route[1])
        elif path == "/api/subscriptions" and method == "GET":
            result = subscriptions_with_video_counts()
        elif path == "/api/subscriptions" and method == "POST":
            result = create_subscription(read_body())
        elif path == "/api/subscriptions/order" and method == "POST":
            result = save_subscription_order(read_body())
        elif path == "/api/task-queue" and method == "GET":
            result = list_task_queue()
        elif path == "/api/task-queue/order" and method == "POST":
            result = reorder_queued_tasks(read_body())
        elif method == "DELETE" and (queue_route := re.fullmatch(r"/api/task-queue/([^/]+)", path)):
            result = cancel_queued_task(queue_route[1])
        elif path == "/api/repair-jobs" and method == "GET":
            result = list_repair_jobs()
        elif path.startswith("/api/repair-jobs/") and method == "GET":
            identifier = path.removeprefix("/api/repair-jobs/").strip("/")
            job = read_repair_jobs().get(identifier)
            if not job:
                raise AppError("修复任务不存在。")
            result = public_repair_job(job)
        elif path.startswith("/api/subscriptions/") and path.endswith("/repair") and method in ("GET", "POST"):
            subscription_id = path.removeprefix("/api/subscriptions/").removesuffix("/repair").strip("/")
            if method == "POST":
                payload = read_body()
                result = queue_data_repair(subscription_id, payload.get("path", ""), payload.get("code", ""))
            else:
                result = [public_repair_job(value) for value in read_repair_jobs().values() if value.get("subscription_id") == subscription_id]
        elif path.startswith("/api/subscriptions/") and path.endswith("/scan") and method == "POST":
            subscription_id = path.removeprefix("/api/subscriptions/").removesuffix("/scan").strip("/")
            payload = read_body()
            result = queue_scan("manual", subscription_id, payload.get("refresh_existing_info", False))
        elif path.startswith("/api/subscriptions/") and path.endswith("/mteam-id-backfill") and method in ("GET", "POST"):
            subscription_id = path.removeprefix("/api/subscriptions/").removesuffix("/mteam-id-backfill").strip("/")
            result = queue_mteam_id_backfill(subscription_id) if method == "POST" else get_mteam_id_backfill_status(subscription_id)
        elif path.startswith("/api/subscriptions/") and path.endswith("/videos/refresh") and method == "POST":
            subscription_id = path.removeprefix("/api/subscriptions/").removesuffix("/videos/refresh").strip("/")
            result = refresh_subscription_videos(subscription_id)
        elif path.startswith("/api/subscriptions/") and "/videos/" in path and path.endswith("/cover") and method == "POST":
            subscription_id, code = path.removeprefix("/api/subscriptions/").removesuffix("/cover").split("/videos/", 1)
            result = get_subscription_video_cover(subscription_id, code, read_body().get("path", ""))
        elif method == "GET" and (artwork := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/(cover|poster)-image", path)):
            subscription_id, code, image_type = artwork.groups()
            query = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""))
            failures = []
            image = get_local_cover_image(subscription_id, code, poster=image_type == "poster",
                                          video_path=query.get("file", [""])[0], failures=failures)
            if image is None:
                emit_json("404 Not Found", {
                    "error": "暂无本地海报。" if image_type == "poster" else "暂无本地封面。",
                    "reason": failures[0] if failures else "本地目录尚未登记对应的图片。",
                })
            elif query.get("download") == ["1"]:
                mime_type, data = image
                extension = next(ext for ext, mime in cover_images.IMAGE_TYPES.items() if mime == mime_type)
                prefix = f"{code}-" if re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", code) else ""
                emit("200 OK", mime_type, data, download_filename=f"{prefix}{image_type}{extension}")
            else:
                emit("200 OK", *image, cache_control=versioned_image_cache_control(os.environ.get("QUERY_STRING", "")))
            return
        elif method == "GET" and (gallery := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/screenshots(?:/([0-9]{1,9}))?", path)):
            subscription_id, code, position = gallery.groups()
            query = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""))
            video_path = query.get("file", [""])[0]
            if position is None:
                result = get_local_screenshots(subscription_id, code, video_path=video_path)
            else:
                index = int(position)
                image = get_local_screenshot_image(subscription_id, code, index, video_path=video_path)
                if image is None:
                    emit_json("404 Not Found", {"error": "找不到这张本地截图。"})
                elif query.get("download") == ["1"]:
                    mime_type, data = image
                    extension = next(ext for ext, mime in cover_images.IMAGE_TYPES.items() if mime == mime_type)
                    prefix = f"{code}-" if re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", code) else ""
                    emit("200 OK", mime_type, data, download_filename=f"{prefix}screenshot-{index}{extension}")
                else:
                    emit("200 OK", *image, cache_control=versioned_image_cache_control(os.environ.get("QUERY_STRING", "")))
                return
        elif method == "GET" and (gallery := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/gallery", path)):
            query = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""))
            result = get_local_gallery(*gallery.groups(), video_path=query.get("file", [""])[0])
        elif method == "POST" and (cover_download := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/cover-download", path)):
            subscription_id, code = cover_download.groups()
            image = get_subscription_cover_download(subscription_id, code, read_body().get("path", ""))
            emit("200 OK", image[0], image[1], download_filename=image[2])
            return
        elif method == "POST" and (nfo_request := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/nfo", path)):
            result = get_subscription_video_nfo(*nfo_request.groups(), read_body().get("path", ""))
        elif method == "POST" and (hardlinks := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/hardlinks", path)):
            result = get_subscription_video_hardlinks(*hardlinks.groups(), read_body().get("path", ""))
        elif method == "POST" and (manual_bind := re.fullmatch(r"/api/subscriptions/([^/]+)/videos/([^/]+)/bind-mteam-id", path)):
            payload = read_body()
            result = bind_subscription_video_mteam_id(
                manual_bind[1], manual_bind[2], payload.get("path", ""), payload.get("mteam_id", ""),
            )
        elif path.startswith("/api/subscriptions/") and "/videos/" in path and path.endswith("/file-info") and method == "POST":
            subscription_id, code = path.removeprefix("/api/subscriptions/").removesuffix("/file-info").split("/videos/", 1)
            payload = read_body()
            result = get_subscription_video_file_info(subscription_id, code, payload.get("path", ""))
        elif path.startswith("/api/subscriptions/") and "/videos/" in path and path.endswith("/refresh") and method == "POST":
            subscription_id, code = path.removeprefix("/api/subscriptions/").removesuffix("/refresh").split("/videos/", 1)
            payload = read_body()
            result = refresh_subscription_video_file(subscription_id, code, payload.get("path", ""))
        elif path.startswith("/api/subscriptions/") and "/videos/" in path and path.endswith("/subtitle") and method == "GET":
            subscription_id, code = path.removeprefix("/api/subscriptions/").removesuffix("/subtitle").split("/videos/", 1)
            result = get_subscription_video_subtitle(subscription_id, code)
        elif path.startswith("/api/subscriptions/") and path.endswith("/videos") and method == "GET":
            subscription_id = path.removeprefix("/api/subscriptions/").removesuffix("/videos").strip("/")
            result = get_subscription_videos(subscription_id)
        elif path.startswith("/api/subscriptions/"):
            subscription_id = path.removeprefix("/api/subscriptions/").strip("/")
            if method == "PUT":
                result = update_subscription(subscription_id, read_body())
            elif method == "DELETE":
                result = delete_subscription(subscription_id)
            else:
                raise AppError("订阅接口方法无效。")
        elif path == "/api/scan" and method == "POST":
            payload = read_body()
            result = queue_scan("manual", refresh_existing_info=payload.get("refresh_existing_info", False))
        elif path == "/api/stop" and method == "POST":
            result = request_check_stop(read_body().get("run_id", ""))
        elif path == "/api/status" and method == "GET":
            result = get_status()
        elif path == "/api/activity" and method == "GET":
            result = get_activity()
        elif path == "/api/recent-videos" and method == "GET":
            result = get_recent_videos()
        elif path == "/api/local-videos" and method == "GET":
            query = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""))
            defaults = {"year": "", "resolution": "", "subscription_id": "", "keyword": "",
                        "sort": "release", "order": "desc", "cursor": ""}
            result = get_local_video_page(**{key: query.get(key, [default])[0] for key, default in defaults.items()})
        elif path == "/api/logs" and method == "GET":
            query = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""))
            after_id = query.get("after_id", [None])[0]
            before_id = query.get("before_id", [None])[0]
            limit = query.get("limit", [None])[0]
            result = get_logs(
                after_id=after_id, before_id=before_id, limit=200 if limit is None else limit,
                keyword=query.get("keyword", [""])[0],
                category=query.get("category", [""])[0],
                subscription=query.get("subscription", [None])[0],
            )
        elif path == "/api/logs" and method == "DELETE":
            subscription = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", "")).get("subscription", [None])[0]
            result = clear_logs(subscription)
        elif path == "/api/downloader/test" and method == "POST":
            config = get_settings()["downloader"]
            Downloader(config).test()
            result = {"ok": True, "message": "下载器连接成功。"}
        elif path == "/api/mteam/test" and method == "POST":
            token = get_settings().get("mteam_token", "")
            if not token:
                raise AppError("请先保存 M-Team 令牌。")
            mteam_json("/torrent/search", token, {"mode": "adult", "categories": [], "visible": 1, "pageNumber": 1, "pageSize": 1, "keyword": "test"})
            result = {"ok": True, "message": "M-Team 令牌有效。"}
        elif not path.startswith("/api/"):
            relative = path.removeprefix("/") or "index.html"
            target = (WEB_ROOT / relative).resolve()
            try:
                target.relative_to(WEB_ROOT.resolve())
            except ValueError:
                emit("400 Bad Request", "text/plain; charset=utf-8", "Bad Request")
                return
            if not target.is_file():
                emit("404 Not Found", "text/plain; charset=utf-8", "Not Found")
                return
            emit("200 OK", WEB_MEDIA_TYPES.get(target.suffix, "application/octet-stream"), target.read_bytes())
            return
        else:
            emit_json("404 Not Found", {"error": "找不到该接口。"})
            return
        emit_json("200 OK", result)
    except TaskQueueConflict as error:
        emit_json("409 Conflict", {"error": str(error)})
    except AppError as error:
        emit_json("400 Bad Request", {"error": str(error)})
    except (OSError, urllib.error.URLError, RuntimeError) as error:
        emit_json("500 Internal Server Error", {"error": f"处理失败：{error}"})


if __name__ == "__main__":
    if sys.argv[1:] == ["--scheduler"]:
        scheduler_loop()
    else:
        handle_request()
