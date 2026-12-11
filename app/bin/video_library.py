"""Sorting and paging for the read-only local video library."""

import base64
import binascii
import datetime
import hashlib
import json
import re
import unicodedata
from pathlib import Path


PAGE_SIZE = 48
SORTS = {
    "release": "release_date",
    "added": "added_at",
    "title": "library_code_order(code)",
}
RESOLUTIONS = {"4k": 2, "1080p": 1, "other": 0}
CODE_DELIMITERS = re.compile(r"[- _.\u2010-\u2015]+")
TITLE_HEAD = re.compile(r"\s*(?:[\[【(]\s*)?")
TITLE_CODE_GAP = re.compile(r"[\s._\-\u2010-\u2015]*")
TITLE_TAIL = re.compile(r"(?:\s*[\]】)])?[\s._·:：\-\u2010-\u2015]*")
NUMBER_GAPS = re.compile(r"[\s._\-\u2010-\u2015]+")


def release_date(*values):
    """Keep year-only metadata without inventing a month or day."""
    year = ""
    for value in values:
        match = re.fullmatch(r"\s*((?:19|20)\d{2})(?:[-/](\d{1,2})[-/](\d{1,2}))?\s*", str(value or ""))
        if not match:
            continue
        if match[2] is None:
            year = year or match[1]
            continue
        try:
            return datetime.date(*(int(part) for part in match.groups())).isoformat()
        except ValueError:
            continue
    return year


def json_object(value):
    try:
        parsed = json.loads(value or "{}")
    except (ValueError, TypeError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def cached_release_date(response_json, base_info_json):
    data = json_object(response_json).get("data")
    data = data if isinstance(data, dict) else {}
    base = data.get("baseInfo")
    base = base if isinstance(base, dict) else {}
    return release_date(data.get("releaseDate"), base.get("発売日"), json_object(base_info_json).get("発売日"))


def text_key(value):
    return unicodedata.normalize("NFKC", str(value or "")).casefold()


def number_key(value):
    return NUMBER_GAPS.sub("", text_key(value))


def code_order_key(value):
    code = text_key(value)
    prefix, separator, serial = code.rpartition("-")
    if not separator or not (serial.isascii() and serial.isdecimal()):
        return code
    digits = serial.lstrip("0") or "0"
    # Compare prefix first, then serial length and digits, so padding does not change the numeric order.
    return f"{prefix}\x1f{len(digits):04d}{digits}\x1f{code}"


def clean_title(code, title):
    value = str(title or "").strip()
    if not code:
        return value
    parts = CODE_DELIMITERS.split(code.casefold())
    while value:
        offset = TITLE_HEAD.match(value).end()
        for index, part in enumerate(parts):
            if index:
                offset = TITLE_CODE_GAP.match(value, offset).end()
            end = offset + len(part)
            segment = value[offset:end].casefold()
            if segment != part and segment.replace("i\u0307", "i").replace("ı", "i") != part:
                return value.strip()
            offset = end
        if not offset or (offset < len(value) and "0" <= value[offset] <= "9"):
            return value.strip()
        value = value[TITLE_TAIL.match(value, offset).end():]
    return ""


def file_stem(name):
    return Path(name).stem


def encode_cursor(scope, missing, value, code, total=None):
    payload = json.dumps([scope, missing, value, code, total], ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def decode_cursor(value, scope):
    if not value:
        return None
    try:
        if len(value) > 12000 or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError
        payload = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        if not isinstance(payload, list) or len(payload) not in (4, 5):
            raise ValueError
        signature, missing, key, code = payload[:4]
        total = payload[4] if len(payload) == 5 else None
        if signature != scope or type(missing) is not int or missing not in (0, 1) or not isinstance(key, str) or not isinstance(code, str):
            raise ValueError
        if total is not None and (type(total) is not int or not 0 <= total <= 2**63 - 1):
            raise ValueError
        return missing, key, code, total
    except (ValueError, TypeError, binascii.Error, RecursionError):
        raise ValueError("分页位置已失效，请刷新本地视频列表。") from None


# Film metadata is shared by all copies, while subscription and resolution select
# a single eligible file. Resolve the metadata before filtering candidate files.
RANK_JSON = "CASE WHEN json_valid(f.rank_json) THEN f.rank_json END"
RESOLUTION = f"COALESCE(json_extract({RANK_JSON}, '$[0]'), 0)"
LANGUAGE = f"COALESCE(json_extract({RANK_JSON}, '$[1]'), 0)"
CODEC = f"COALESCE(json_extract({RANK_JSON}, '$[2]'), 0)"
VERSION_FILTER = f"(:owner='' OR f.subscription_id=:owner) AND (:resolution IS NULL OR {RESOLUTION}=:resolution)"

LIBRARY_CTES = f"""
WITH owners AS (SELECT value AS subscription_id FROM json_each(:owners)),
source AS (
    SELECT f.subscription_id, f.code, f.path, f.name,
           COALESCE(NULLIF(v.added_at, ''), NULLIF(v.updated_at, ''), '') AS indexed_at,
           {RESOLUTION} AS resolution, {LANGUAGE} AS language, {CODEC} AS codec,
           trim(COALESCE(d.title_zh, '')) AS translated,
           trim(COALESCE(d.title, '')) AS original,
           COALESCE(d.release_date, '') AS dmm_date,
           COALESCE(f.nfo_date, '') AS nfo_date, f.nfo_title, f.nfo_original_title,
           CASE WHEN f.rank_source='文件名' OR f.rank_title=library_directory_title(f.path, f.name)
                THEN '' ELSE COALESCE(NULLIF(f.rank_title, ''), NULLIF(v.rank_title, ''), '') END AS index_title
    FROM local_video_files AS f
    JOIN local_videos AS v USING (subscription_id, code)
    JOIN owners AS owner ON owner.subscription_id=f.subscription_id
    LEFT JOIN local_video_covers AS c ON c.directory=library_directory(f.path) AND c.code=f.code
    LEFT JOIN dmm_screenshot_catalog AS d ON d.dmm_code=COALESCE(NULLIF(f.library_dmm_code, ''), NULLIF(c.dmm_code, ''))
), ranked AS (
    SELECT *,
           COALESCE(NULLIF(translated, ''), NULLIF(original, ''), NULLIF(nfo_title, ''),
                    NULLIF(nfo_original_title, ''), NULLIF(index_title, ''), library_stem(name)) AS display_title,
           COALESCE(NULLIF(original, ''), NULLIF(nfo_original_title, ''), nfo_title) AS original_title,
           COALESCE(NULLIF(dmm_date, ''), nfo_date) AS release_date
    FROM source
), metadata AS (
    SELECT code,
           FIRST_VALUE(display_title) OVER (
               PARTITION BY code ORDER BY CASE WHEN translated <> '' THEN 0 WHEN original <> '' THEN 1
                   WHEN nfo_title <> '' OR nfo_original_title <> '' THEN 2 WHEN index_title <> '' THEN 3 ELSE 4 END,
                   language DESC, resolution DESC, codec DESC, subscription_id, path
           ) AS title,
           FIRST_VALUE(original_title) OVER (
               PARTITION BY code ORDER BY CASE WHEN original <> '' THEN 0 WHEN nfo_original_title <> '' THEN 1
                   WHEN nfo_title <> '' THEN 2 ELSE 3 END, subscription_id, path
           ) AS original_title,
           FIRST_VALUE(release_date) OVER (
               PARTITION BY code ORDER BY CASE WHEN dmm_date <> '' THEN 0 WHEN nfo_date <> '' THEN 1 ELSE 2 END,
                   length(release_date) DESC, subscription_id, path
           ) AS release_date,
           COALESCE(MIN(NULLIF(indexed_at, '')) OVER (PARTITION BY code), '') AS added_at,
           ROW_NUMBER() OVER (PARTITION BY code ORDER BY subscription_id, path) AS film_row
    FROM ranked
), films AS (
    SELECT code, title, original_title, release_date, added_at
    FROM metadata WHERE film_row=1
)
"""


def query_page(connection, owners, *, year="", resolution="", subscription_id="", keyword="",
               sort="release", order="desc", cursor=""):
    if sort not in SORTS or order not in ("asc", "desc"):
        raise ValueError("影片排序方式无效。")
    if resolution not in ("", *RESOLUTIONS) or (year not in ("", "unknown") and not re.fullmatch(r"(?:19|20)\d{2}", year)):
        raise ValueError("影片筛选条件无效。")
    if len(keyword) > 200:
        raise ValueError("影片搜索关键字最多 200 个字符。")
    words = text_key(keyword).split()
    scope_parts = [year, resolution, subscription_id, words, sort, order]
    if sort == "title":
        # A cursor from the former text-title order cannot resume the new number order.
        scope_parts.append("code-first")
    scope = hashlib.sha256(json.dumps(scope_parts).encode()).hexdigest()[:20]
    position = decode_cursor(cursor, scope)
    params = {"owners": json.dumps(list(owners)), "owner": subscription_id, "resolution": RESOLUTIONS.get(resolution),
              "year": "" if year == "unknown" else year, "words": json.dumps(words), "limit": PAGE_SIZE + 1,
              "cursor_missing": position[0] if position else None,
              "cursor_key": position[1] if position else "", "cursor_code": position[2] if position else "",
              "known_total": position[3] if position else None}
    for name, arity, func in (
        ("library_directory", 1, lambda path: str(Path(path).parent)),
        ("library_directory_title", 2, lambda path, name: f"{Path(path).parent.name} {name}"),
        ("library_stem", 1, file_stem), ("library_key", 1, text_key),
        ("library_number", 1, number_key), ("library_code_order", 1, code_order_key),
    ):
        connection.create_function(name, arity, func, deterministic=True)
    conditions = []
    if subscription_id or resolution:
        # Match both constraints against a single file, without ranking all eligible versions.
        conditions.append(f"""code IN (SELECT f.code FROM local_video_files AS f
                             JOIN owners AS owner ON owner.subscription_id=f.subscription_id
                             WHERE {VERSION_FILTER})""")
    if year:
        conditions.append("substr(release_date, 1, 4)=:year")
    if words:
        conditions.append("""NOT EXISTS (
            SELECT 1 FROM json_each(:words) AS word
            WHERE instr(library_key(films.title), word.value)=0
              AND instr(library_key(films.original_title), word.value)=0
              AND (library_number(word.value)='' OR instr(library_number(films.code), library_number(word.value))=0)
        )""")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    sort_key = SORTS[sort]
    comparison = ">" if order == "asc" else "<"
    order_by = f"missing ASC, sort_key {order.upper()}, code ASC"
    raw_rows = connection.execute(LIBRARY_CTES + f"""
        , matches AS (SELECT * FROM films{where})
        , keyed AS (SELECT code, title, release_date, added_at, {sort_key} AS sort_key FROM matches)
        , sorted AS (SELECT *, (sort_key='') AS missing FROM keyed)
        , page AS (
            SELECT * FROM sorted
            WHERE :cursor_missing IS NULL OR missing > :cursor_missing OR (
                missing = :cursor_missing AND (sort_key {comparison} :cursor_key
                    OR (sort_key = :cursor_key AND code > :cursor_code))
            )
            ORDER BY {order_by} LIMIT :limit
        ), totals AS (
            SELECT COALESCE(:known_total, (SELECT COUNT(*) FROM matches)) AS total,
                CASE WHEN :cursor_missing IS NULL THEN (SELECT json_group_array(year) FROM (
                    SELECT DISTINCT substr(release_date, 1, 4) AS year FROM films ORDER BY year DESC
                )) END AS years
        ), page_files AS (
            SELECT f.code, f.subscription_id, f.path, f.size, f.mtime_ns,
                   {RESOLUTION} AS resolution, {LANGUAGE} AS language, {CODEC} AS codec,
                   COALESCE(c.poster_filename, '') <> '' AS has_poster,
                   COALESCE(c.filename, '') <> '' AS has_cover
            FROM page CROSS JOIN local_video_files AS f ON f.code=page.code
            LEFT JOIN local_video_covers AS c ON c.directory=library_directory(f.path) AND c.code=f.code
            WHERE f.subscription_id IN (SELECT subscription_id FROM owners) AND {VERSION_FILTER}
        ), versions AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY code ORDER BY language DESC, resolution DESC, codec DESC,
                    has_poster DESC, has_cover DESC, subscription_id, path
            ) AS version_row FROM page_files
        )
        SELECT total, years, page.code, page.title, page.release_date, page.added_at,
               versions.subscription_id, versions.path, versions.size, versions.mtime_ns, versions.resolution,
               page.missing, page.sort_key
        FROM totals LEFT JOIN page ON 1 LEFT JOIN versions ON versions.code=page.code AND versions.version_row=1
        ORDER BY page.missing ASC, page.sort_key {order.upper()}, page.code ASC
    """, params).fetchall()
    total, years = raw_rows[0][:2]
    rows = [row[2:] for row in raw_rows[:PAGE_SIZE] if row[2] is not None]
    next_cursor = encode_cursor(scope, rows[-1][-2], rows[-1][-1], rows[-1][0], total) if len(raw_rows) > PAGE_SIZE else None
    return rows, total, json.loads(years) if years else None, next_cursor
