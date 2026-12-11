"""Fetch public cover images and read the app's local image files."""

from __future__ import annotations

import http.client
import io
import ipaddress
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import time
import urllib.parse
import zlib
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path


MAX_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 24_000_000
CARD_THUMBNAIL_SIZE = (480, 720)
CARD_THUMBNAIL_MAX_BYTES = 512 * 1024
POSTER_CROP_VERSION = 20
POSTER_WIDTH_NUMERATOR = 47
POSTER_WIDTH_DENOMINATOR = 100
POSTER_LABEL_REFERENCE_WIDTH = 376
POSTER_LABEL_CANVAS_WIDTH = 1024
POSTER_LABEL_CANVAS_HEIGHT = 1500
POSTER_LABEL_MIN_WIDTH = 100
POSTER_LABEL_MIN_HEIGHT = 50
POSTER_LABEL_SCALE = 0.8
POSTER_LABEL_SHADOW_COLOR = (48, 25, 58)
POSTER_LABEL_SHADOW_OPACITY = 0.4
POSTER_LABEL_FONT = Path(__file__).with_name("fonts") / "AVSubscribeWatermark.otf"
IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
}
POSTER_LABEL_COLORS = {
    "内嵌中文": ((255, 142, 102), (224, 62, 91), (255, 255, 255)),
    "外挂中文": ((83, 190, 229), (31, 139, 199), (255, 255, 255)),
    "4K": ((255, 146, 29), (251, 127, 15), (255, 255, 255)),
    "1080P": ((94, 207, 177), (24, 155, 124), (255, 255, 255)),
}


def watermark_label_supported(label):
    return label in POSTER_LABEL_COLORS or re.fullmatch(r"(?:19|20)[0-9]{2}", label) is not None


class ImageHTTPError(ValueError):
    def __init__(self, status, url=""):
        super().__init__(f"图片下载失败（HTTP {status}）。")
        self.status = status
        self.url = url


@dataclass(frozen=True)
class ImageResponse:
    image: tuple[str, bytes] | None
    validator: dict | None = None


def conditional_image_headers(validator):
    etag = validator.get("etag", "")
    if isinstance(etag, str) and len(etag) <= 512 and re.fullmatch(r'(?:W/)?"[\x21\x23-\x7e]*"', etag):
        return {"If-None-Match": etag}
    modified = validator.get("last_modified", "")
    if isinstance(modified, str) and len(modified) <= 80 and modified.isascii() and modified.isprintable():
        try:
            if parsedate_to_datetime(modified).tzinfo is not None:
                return {"If-Modified-Since": modified}
        except (ValueError, OverflowError):
            pass
    return {}


def image_extension(data):
    if len(data) > MAX_BYTES:
        raise ValueError("封面超过 12 MiB。")
    if len(data) >= 12 and data.startswith(b"\xff\xd8\xff") and data.rstrip(b" \t\r\n").endswith(b"\xff\xd9"):
        return ".jpg"
    if len(data) >= 45 and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR") and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        return ".png"
    if len(data) >= 20 and data.startswith(b"RIFF") and data[8:16] in (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X") and int.from_bytes(data[4:8], "little") + 8 == len(data):
        return ".webp"
    if len(data) >= 15 and data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";"):
        return ".gif"
    raise ValueError("封面图片格式无效。")


def watermark_positions(labels, positions):
    if isinstance(positions, str):
        positions = {"language": positions, "resolution": positions, "year": positions}
    positions = positions if isinstance(positions, dict) else {}
    output = []
    for label in dict.fromkeys(str(label).strip() for label in labels):
        if not watermark_label_supported(label):
            continue
        category = (
            "language" if label in {"内嵌中文", "外挂中文"}
            else "resolution" if label in {"4K", "1080P"}
            else "year"
        )
        position = positions.get(category, "top_left")
        if position not in {"top_left", "top_right", "bottom_left", "bottom_right"}:
            position = "top_left"
        output.append((label, position))
    return output


def crop_poster(image, extension, labels=(), position="top_left", *, already_cropped=False):
    """Stamp a poster, cropping landscape covers to the rightmost 47%."""
    formats = {".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".gif": "GIF"}
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return crop_poster_ffmpeg(image, extension, labels, position, already_cropped=already_cropped)
    try:
        with Image.open(io.BytesIO(image), formats=[formats[extension]]) as original:
            if original.width * original.height > MAX_PIXELS:
                raise ValueError("封面像素数超过裁剪上限。")
            oriented = ImageOps.exif_transpose(original)
            if oriented.width < 2:
                raise ValueError("封面宽度不足，无法裁剪。")
            poster = oriented
            if not already_cropped and oriented.width > oriented.height:
                width = (oriented.width * POSTER_WIDTH_NUMERATOR + POSTER_WIDTH_DENOMINATOR // 2) // POSTER_WIDTH_DENOMINATOR
                poster = oriented.crop((oriented.width - max(1, width), 0, oriented.width, oriented.height))
            entries = []
            if poster.width >= POSTER_LABEL_MIN_WIDTH and poster.height >= POSTER_LABEL_MIN_HEIGHT:
                entries = watermark_positions(labels, position)
            if entries:
                poster = stamp_poster_labels(poster, entries, Image)
            if extension == ".jpg" and poster.mode not in ("RGB", "L"):
                poster = poster.convert("RGB")
            output = io.BytesIO()
            options = {"quality": 95} if extension in (".jpg", ".webp") else {}
            if extension == ".jpg" and entries:
                options["subsampling"] = 0
            poster.save(output, format=formats[extension], **options)
            if options.get("subsampling") == 0 and output.tell() > MAX_BYTES:
                output = io.BytesIO()
                poster.save(output, format=formats[extension], quality=95)
    except Image.DecompressionBombError as error:
        raise ValueError("封面像素数超过裁剪上限。") from error
    return checked_poster(output.getvalue(), extension)


def card_thumbnail(image, extension):
    """Downsize finished artwork without cropping or drawing new labels."""
    formats = {".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".gif": "GIF"}
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return card_thumbnail_ffmpeg(image, extension)
    try:
        with Image.open(io.BytesIO(image), formats=[formats[extension]]) as original:
            if original.width * original.height > MAX_PIXELS:
                raise ValueError("封面像素数超过缩略图上限。")
            poster = ImageOps.exif_transpose(original)
            poster.thumbnail(CARD_THUMBNAIL_SIZE, Image.Resampling.LANCZOS, reducing_gap=2)
            if poster.mode not in ("RGB", "L"):
                rgba = poster.convert("RGBA")
                poster = Image.new("RGB", rgba.size, "#232323")
                poster.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            poster.save(output, "JPEG", quality=82, subsampling=0)
    except Image.DecompressionBombError as error:
        raise ValueError("封面像素数超过缩略图上限。") from error
    return checked_card_thumbnail(output.getvalue())


def card_thumbnail_ffmpeg(image, extension):
    executable = shutil.which("ffmpeg") or shutil.which("/usr/trim/bin/ffmpeg")
    if not executable:
        raise ValueError("找不到 FFmpeg 或 Pillow，无法生成缩略图。")
    demuxer = {".jpg": "jpeg_pipe", ".png": "png_pipe", ".webp": "webp_pipe", ".gif": "gif"}[extension]
    width, height = CARD_THUMBNAIL_SIZE
    fit = f"scale=w='min({width},iw)':h='min({height},ih)':force_original_aspect_ratio=decrease:flags=bicubic,setsar=1"
    command = [executable, "-hide_banner", "-loglevel", "error", "-nostdin", "-filter_threads", "1",
               "-protocol_whitelist", "pipe", "-threads", "1", "-max_pixels", str(MAX_PIXELS),
               "-f", demuxer, "-i", "pipe:0", "-vf", fit, "-frames:v", "1", "-threads", "1",
               "-c:v", "mjpeg", "-pix_fmt", "yuvj444p", "-q:v", "5", "-fs", str(CARD_THUMBNAIL_MAX_BYTES),
               "-f", "image2pipe", "pipe:1"]
    try:
        result = subprocess.run(command, input=image, capture_output=True, timeout=5, check=True)
    except (subprocess.SubprocessError, OSError) as error:
        raise ValueError("FFmpeg 无法生成缩略图。") from error
    return checked_card_thumbnail(result.stdout)


def checked_card_thumbnail(data):
    if len(data) > CARD_THUMBNAIL_MAX_BYTES or image_extension(data) != ".jpg":
        raise ValueError("缩略图格式或大小无效。")
    return data


YEAR_LABEL_COLORS = ((54, 61, 73), (54, 61, 73), (255, 255, 255))
YEAR_LABEL_ALPHA = 214

# Advance, left bearing and right bearing from AVSubscribeWatermark.otf,
# in 1/1000 em. Use the visible glyph bounds so side bearings don't add padding.
POSTER_GLYPH_METRICS = {
    "0": (590, 44, 44), "1": (590, 82, 63), "2": (590, 35, 51), "3": (590, 26, 56),
    "4": (590, 21, 28), "5": (590, 26, 55), "6": (590, 50, 42), "7": (590, 50, 48),
    "8": (590, 47, 46), "9": (590, 40, 51), "K": (686, 91, -4), "P": (667, 91, 43),
    "中": (1000, 88, 86), "内": (1000, 89, 85), "外": (1000, 22, 21),
    "嵌": (1000, 37, 31), "挂": (1000, 29, 30), "文": (1000, 25, 21),
}


def poster_badge_font_size(height):
    return max(1, round(height * 0.68))


def poster_badge_padding(font_size):
    return max(1, round(font_size * 0.42))


def poster_badge_width(label, height):
    font_size = poster_badge_font_size(height)
    advance = sum(POSTER_GLYPH_METRICS[char][0] for char in label)
    ink_width = advance - POSTER_GLYPH_METRICS[label[0]][1] - POSTER_GLYPH_METRICS[label[-1]][2]
    return max(1, round(ink_width * font_size / 1000)) + 2 * poster_badge_padding(font_size)


@dataclass(frozen=True)
class PosterBadge:
    label: str
    x: int
    y: int
    width: int
    height: int

    @property
    def font_size(self):
        return poster_badge_font_size(self.height)

    @property
    def text_x(self):
        bearing = POSTER_GLYPH_METRICS[self.label[0]][1]
        return poster_badge_padding(self.font_size) - round(bearing * self.font_size / 1000)

    @property
    def colors(self):
        return POSTER_LABEL_COLORS.get(self.label, YEAR_LABEL_COLORS)


def poster_badges(width, height, entries):
    if width < POSTER_LABEL_MIN_WIDTH or height < POSTER_LABEL_MIN_HEIGHT:
        return []
    margin_x = max(3, round(width * 0.025))
    margin_y = max(3, round(height * 0.02))
    gap = max(2, round(width * 0.015))
    groups = {}
    for label, corner in entries:
        groups.setdefault(corner, []).append(label)

    badges = []
    for vertical in ("top", "bottom"):
        left, right = (groups.get(f"{vertical}_{side}", []) for side in ("left", "right"))
        row = left + right
        if not row:
            continue
        tag_height = min(round(width * 44 / POSTER_LABEL_REFERENCE_WIDTH), round(height * 0.11))
        widths = [poster_badge_width(label, tag_height) for label in row]
        # Reserve a gap even when both corners on the same edge are populated.
        while tag_height > 1 and sum(widths) + gap * (len(row) - 1) > width - 2 * margin_x:
            tag_height -= 1
            widths = [poster_badge_width(label, tag_height) for label in row]
        tag_height = max(1, round(tag_height * POSTER_LABEL_SCALE))
        widths = [poster_badge_width(label, tag_height) for label in row]
        y = height - margin_y - tag_height if vertical == "bottom" else margin_y
        for side, group, group_widths in (("left", left, widths[:len(left)]), ("right", right, widths[len(left):])):
            x = margin_x
            if side == "right":
                x = width - margin_x - sum(group_widths) - gap * (len(group) - 1)
            for label, badge_width in zip(group, group_widths):
                badges.append(PosterBadge(label, x, y, badge_width, tag_height))
                x += badge_width + gap
    return badges


def badge_rgba_rows(badge):
    top, bottom, _ = badge.colors
    opacity = 255 if badge.label in POSTER_LABEL_COLORS else YEAR_LABEL_ALPHA
    radius = min(badge.width / 2, badge.height * 0.2)
    for y in range(badge.height):
        fraction = y / max(1, badge.height - 1)
        rgb = bytes(round(a + (b - a) * fraction) for a, b in zip(top, bottom))
        dy = max(0, radius - y - 0.5, y + 0.5 - (badge.height - radius))
        if not dy:
            yield (rgb + bytes([opacity])) * badge.width
            continue
        # Antialias the rounded corners with a one pixel coverage ramp.
        edge = bytearray()
        for x in range(min(round(radius + 1), badge.width // 2)):
            dx = max(0, radius - x - 0.5)
            alpha = round(opacity * max(0, min(1, radius + 0.5 - (dx * dx + dy * dy) ** 0.5)))
            edge.append(alpha)
        coverage = bytes(edge) + bytes([opacity]) * (badge.width - 2 * len(edge)) + bytes(reversed(edge))
        rgba = bytearray((rgb + bytes([opacity])) * badge.width)
        rgba[3::4] = coverage
        yield bytes(rgba)


def stamp_poster_labels(poster, entries, Image):
    from PIL import ImageFont

    poster = poster.convert("RGBA")
    scale = max(1, min(POSTER_LABEL_CANVAS_WIDTH / poster.width, POSTER_LABEL_CANVAS_HEIGHT / poster.height))
    if scale > 1:
        poster = poster.resize((round(poster.width * scale), round(poster.height * scale)), Image.Resampling.LANCZOS)
    fonts = {}
    for badge in poster_badges(*poster.size, entries):
        if badge.font_size not in fonts:
            fonts[badge.font_size] = ImageFont.truetype(str(POSTER_LABEL_FONT), badge.font_size)
        poster.alpha_composite(render_poster_badge(badge, fonts[badge.font_size]), (badge.x, badge.y))
    return poster


def render_poster_badge(badge, font):
    from PIL import Image, ImageDraw

    background = Image.frombytes("RGBA", (badge.width, badge.height), b"".join(badge_rgba_rows(badge)))
    _, t, _, b = ImageDraw.Draw(background).textbbox((0, 0), badge.label, font=font)
    x = badge.text_x
    y = (badge.height - b - t) // 2
    shadow = Image.new("RGBA", background.size)
    ImageDraw.Draw(shadow).text((x, y + max(1, badge.height // 25)), badge.label, font=font,
                                fill=(*POSTER_LABEL_SHADOW_COLOR, round(255 * POSTER_LABEL_SHADOW_OPACITY)))
    background.alpha_composite(shadow)
    text = Image.new("RGBA", background.size)
    ImageDraw.Draw(text).text((x, y), badge.label, font=font, fill=(*badge.colors[2], 255))
    background.alpha_composite(text)
    return background


def poster_overlay_png(width, height, badges):
    """Encode the rounded, gradient badge backgrounds without requiring Pillow."""
    strips = [(badge, list(badge_rgba_rows(badge))) for badge in badges]
    compressor = zlib.compressobj(1)
    compressed = bytearray()
    blank = bytes(1 + width * 4)
    for y in range(height):
        row = None
        for badge, pixels in strips:
            if badge.y <= y < badge.y + badge.height:
                if row is None:
                    row = bytearray(blank)
                start = 1 + badge.x * 4
                row[start:start + badge.width * 4] = pixels[y - badge.y]
        compressed.extend(compressor.compress(row if row is not None else blank))
    compressed.extend(compressor.flush())

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(data, zlib.crc32(kind)))

    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")
    )


def crop_poster_ffmpeg(image, extension, labels=(), position="top_left", *, already_cropped=False):
    executable = shutil.which("ffmpeg") or shutil.which("/usr/trim/bin/ffmpeg")
    if not executable:
        raise ValueError("找不到 FFmpeg 或 Pillow，无法裁剪海报。")
    executable = str(Path(executable).resolve())
    demuxers = {".jpg": "jpeg_pipe", ".png": "png_pipe", ".webp": "webp_pipe", ".gif": "gif"}
    encoders = {".jpg": "mjpeg", ".png": "png", ".webp": "libwebp", ".gif": "gif"}
    base = [executable, "-hide_banner", "-loglevel", "error", "-nostdin", "-filter_threads", "1",
            "-filter_complex_threads", "1"]
    rounded_width = f"max(1\\,floor((iw*{POSTER_WIDTH_NUMERATOR}+{POSTER_WIDTH_DENOMINATOR // 2})/{POSTER_WIDTH_DENOMINATOR}))"
    crop_width = f"if(gt(iw\\,ih)\\,{rounded_width}\\,iw)"
    entries = watermark_positions(labels, position)
    crop = "setsar=1" if already_cropped else f"crop={crop_width}:ih:iw-ow:0:exact=1,setsar=1"

    def input_file(name, suffix):
        return ["-protocol_whitelist", "file,pipe", "-max_pixels", str(MAX_PIXELS),
                "-threads", "1", "-f", demuxers[suffix], "-i", name]

    def output_command(suffix, limit=MAX_BYTES, *, stamped=False):
        options = ["-frames:v", "1", "-threads", "1", "-c:v", encoders[suffix]]
        if suffix == ".jpg":
            options += ["-q:v", "2"]
            if stamped:
                options += ["-pix_fmt", "yuvj444p"]
        muxer = {".gif": "gif", ".webp": "webp"}.get(suffix, "image2pipe")
        return options + ["-fs", str(limit), "-f", muxer, "pipe:1"]

    try:
        with tempfile.TemporaryDirectory(prefix="avsubscribe-poster-") as directory:
            workspace = Path(directory)
            source = "cover" + extension
            (workspace / source).write_bytes(image)

            def run(options):
                return subprocess.run(base + options, capture_output=True, timeout=20, check=True, cwd=directory).stdout

            original = input_file(source, extension)
            if not entries:
                return checked_poster(run(original + ["-vf", crop] + output_command(extension)), extension)
            # Get the actual dimensions after FFmpeg applies orientation, crop and scale.
            eligible = f"gte(iw,{POSTER_LABEL_MIN_WIDTH})*gte(ih,{POSTER_LABEL_MIN_HEIGHT})"
            scale = f"if({eligible},max(1,min({POSTER_LABEL_CANVAS_WIDTH}/iw,{POSTER_LABEL_CANVAS_HEIGHT}/ih)),1)"
            canvas = f"{crop},format=rgba,scale=w='round(iw*{scale})':h='round(ih*{scale})':flags=lanczos,setsar=1"
            raster = run(original + ["-vf", canvas] + output_command(".png", MAX_PIXELS * 4 + 1048576))
            if len(raster) < 45 or not raster.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("FFmpeg 未返回有效的裁剪海报。")
            width, height = struct.unpack(">II", raster[16:24])
            if not width or not height or width * height > MAX_PIXELS:
                raise ValueError("封面像素数超过裁剪上限。")
            badges = poster_badges(width, height, entries)
            if not badges:
                if extension == ".png":
                    return checked_poster(raster, extension)
                return checked_poster(run(original + ["-vf", crop] + output_command(extension)), extension)

            (workspace / "poster.png").write_bytes(raster)
            (workspace / "background.png").write_bytes(poster_overlay_png(width, height, badges))
            shutil.copyfile(POSTER_LABEL_FONT, workspace / "watermark.otf")
            filters = ["[0:v][1:v]overlay=format=rgb:shortest=1"]
            shadow_color = bytes(POSTER_LABEL_SHADOW_COLOR).hex()
            for badge in badges:
                color = bytes(badge.colors[2]).hex()
                # Labels are restricted to fixed strings or a four-digit year.
                filters.append(
                    f"drawtext=fontfile=watermark.otf:text={badge.label}:"
                    f"fontsize={badge.font_size}:fontcolor=0x{color}:"
                    f"shadowcolor=0x{shadow_color}@{POSTER_LABEL_SHADOW_OPACITY}:"
                    f"shadowy={max(1, badge.height // 25)}:"
                    f"x={badge.x + badge.text_x}:y='{badge.y}+({badge.height}-text_h)/2'"
                )
            stamped_input = input_file("poster.png", ".png") + input_file("background.png", ".png")
            result = run(stamped_input + ["-filter_complex", ",".join(filters)] + output_command(extension, stamped=True))
    except subprocess.TimeoutExpired as error:
        raise ValueError("FFmpeg 裁剪或绘制海报超时。") from error
    except (subprocess.SubprocessError, OSError) as error:
        detail = ""
        if isinstance(error, subprocess.CalledProcessError):
            raw_error = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else str(error.stderr or "")
            detail = "：" + " ".join(raw_error.split())[:600] if raw_error.strip() else ""
        raise ValueError(f"FFmpeg 无法裁剪封面{detail}") from error
    return checked_poster(result, extension)


def checked_poster(image, extension):
    if image_extension(image) != extension:
        raise ValueError("海报格式与封面不一致。")
    return image


def public_image_address(url):
    if not isinstance(url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError("封面网址无效。")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("封面网址必须为公开的 HTTP(S) 地址。")
    host = parsed.hostname.encode("idna").decode("ascii")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for _family, _type, _protocol, _canonname, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("封面网址指向非公开地址。")
    if not addresses:
        raise ValueError("无法解析封面网址。")
    return parsed, host, port, list(dict.fromkeys(info[-1][0] for info in addresses))


def mteam_image_referer(url, mteam_id):
    identifier = str(mteam_id or "")
    if not re.fullmatch(r"[0-9]{1,20}", identifier):
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname == "img.m-team.cc" and parsed.port in (None, 443):
            return f"https://kp.m-team.cc/detail/{identifier}"
    except ValueError:
        pass
    return ""


def fetch(url, *, mteam_id=""):
    return fetch_image(url, mteam_id=mteam_id).image if mteam_id else fetch_image(url).image


def fetch_image(url, validator=None, *, mteam_id=""):
    original_url = url
    validator = validator or {}
    referer = mteam_image_referer(original_url, mteam_id)
    deadline = time.monotonic() + 15
    for _ in range(5):
        parsed, host, port, addresses = public_image_address(url)
        connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(host, port, timeout=5)

        def connect_public(_address, timeout, source_address):
            # Preserve the URL host for Host and TLS verification, but use a vetted IP.
            for address in addresses:
                if time.monotonic() >= deadline:
                    raise TimeoutError("封面下载超时。")
                try:
                    return socket.create_connection((address, port), timeout, source_address)
                except OSError as error:
                    last_error = error
            raise last_error

        connection._create_connection = connect_public
        target = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            target += "?" + urllib.parse.quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
        # Validators apply to the exact resource that sent them, including after a redirect.
        headers = {"Accept": "image/jpeg, image/png, image/webp, image/gif"}
        if referer and mteam_image_referer(url, mteam_id):
            headers["Referer"] = referer
        conditional = (conditional_image_headers(validator)
                       if validator.get("url") == original_url and validator.get("target") == url else {})
        try:
            connection.request("GET", target, headers={**headers, **conditional})
            with connection.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError("封面跳转缺少地址。")
                    url = urllib.parse.urljoin(url, location)
                    continue
                if response.status == 304 and conditional:
                    return ImageResponse(None, validator)
                if response.status != 200:
                    raise ImageHTTPError(response.status, url)
                length = response.getheader("Content-Length", "")
                if length.isdecimal() and int(length) > MAX_BYTES:
                    raise ValueError("封面超过 12 MiB。")
                data = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("封面下载超时。")
                    chunk = response.read1(min(65536, MAX_BYTES + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError("封面超过 12 MiB。")
                image = bytes(data)
                received = {"url": original_url, "target": url, "etag": response.getheader("ETag", ""),
                            "last_modified": response.getheader("Last-Modified", "")}
                return ImageResponse((image_extension(image), image), received if conditional_image_headers(received) else None)
        finally:
            connection.close()
    raise ValueError("封面跳转次数过多。")


def read_file(path):
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("封面文件不能是符号链接。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if os.open in os.supports_dir_fd:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(path.name, flags, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        file_stat = os.fstat(stream.fileno())
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > MAX_BYTES:
            raise ValueError("封面文件无效。")
        image = stream.read(MAX_BYTES + 1)
    if image_extension(image) != path.suffix:
        raise ValueError("封面扩展名与实际格式不一致。")
    return image
