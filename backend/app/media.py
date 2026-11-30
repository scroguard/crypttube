"""File classification and probing (ffprobe for video, Pillow for images)."""

import asyncio
import functools
import json
import os
import shutil
import struct
import logging
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

from PIL import Image
from pillow_heif import register_heif_opener

from app import crypto

log = logging.getLogger(__name__)

register_heif_opener()   # lets Pillow open HEIC/HEIF (iPhone photos) everywhere it opens images

VIDEO_EXTS = frozenset(
    ".mp4 .m4v .mkv .webm .mov .avi .wmv .flv .mpg .mpeg .ts .m2ts .3gp .ogv".split()
)
IMAGE_EXTS = frozenset(".jpg .jpeg .png .webp .gif .bmp .tif .tiff .avif .heic .heif".split())
# Formats most browsers can't display: the image viewer gets a converted copy of these.
NOT_FOR_BROWSERS = frozenset(".heic .heif .tif .tiff .bmp".split())
ARCHIVE_EXTS = frozenset(".zip .cbz".split())

OSHASH_CHUNK = 64 * 1024


def classify(name: str) -> str | None:
    ext = os.path.splitext(name)[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in ARCHIVE_EXTS:
        return "archive"
    return None


def oshash(path: str) -> str:
    """OpenSubtitles-style hash: file size + 64-bit word sums of the first and last 64 KiB.

    Reads at most 128 KiB regardless of file size, so it is cheap even for huge videos,
    and it survives renames/moves, which is what we use it for.
    """
    size = crypto.plain_size(path)
    with crypto.open_media(path) as f:
        head = f.read(OSHASH_CHUNK)
        f.seek(max(0, size - OSHASH_CHUNK))
        tail = f.read(OSHASH_CHUNK)
    total = size
    for chunk in (head, tail):
        chunk += b"\0" * (-len(chunk) % 8)
        for (word,) in struct.iter_unpack("<Q", chunk):
            total = (total + word) & 0xFFFFFFFFFFFFFFFF
    return f"{total:016x}"


class ProbeError(Exception):
    pass


class ProbeTimeout(ProbeError):
    """ffprobe didn't finish in time: no verdict on the file (the scanner retries it later)."""


MP4_EXTS = frozenset(".mp4 .m4v .mov".split())
MAX_MOOV = 256 * 1024 * 1024
CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"edts", b"mvex")


@dataclass(frozen=True)
class Protection:
    """DRM markings found in an MP4's header.

    `pssh_types`: file offsets of the type field of each DRM init box (pssh). Files saved
    from streaming sites often keep these although the content isn't encrypted, and
    Firefox (and iOS) then refuse to play them. Served with those boxes relabelled as
    'free' (padding, same size), the file plays everywhere.
    `encrypted`: the tracks themselves are encrypted (encv/enca sample entries); no
    browser can play those without the keys."""
    pssh_types: tuple[int, ...] = ()
    encrypted: bool = False


def _read_protection(path: str) -> Protection:
    size = crypto.plain_size(path)
    with crypto.open_media(path) as f:
        off = 0
        while off + 8 <= size:
            f.seek(off)
            box, kind = struct.unpack(">I4s", f.read(8))
            header = 8
            if box == 1:
                box, header = struct.unpack(">Q", f.read(8))[0], 16
            elif box == 0:
                box = size - off
            if box < header:
                return Protection()                  # not a well-formed MP4 from here on
            if kind == b"moov":
                if box > MAX_MOOV:
                    return Protection()
                f.seek(off)
                moov = f.read(box)
                return Protection(tuple(off + o for o in _pssh_in(moov, 0, len(moov))),
                                  any(t in moov for t in (b"encv", b"enca")))
            off += box
    return Protection()


def _pssh_in(buf: bytes, start: int, end: int) -> list[int]:
    """Offsets (within buf) of the type field of pssh boxes in buf[start:end], looking
    inside the container boxes where they can appear."""
    found, off = [], start
    while off + 8 <= end:
        box, kind = struct.unpack(">I4s", buf[off:off + 8])
        header = 8
        if box == 1 and off + 16 <= end:
            box, header = struct.unpack(">Q", buf[off + 8:off + 16])[0], 16
        if box < header or off + box > end:
            break
        if kind == b"pssh":
            found.append(off + 4)
        elif kind in CONTAINERS:
            found += _pssh_in(buf, off + header, off + box)
        off += box
    return found


@functools.lru_cache(maxsize=4096)
def _protection_cached(path: str, size: int, mtime_ns: int) -> Protection:
    try:
        return _read_protection(path)
    except (OSError, struct.error):
        return Protection()


def mp4_protection(path: str) -> Protection:
    """Reads only box headers and the moov box; cached per file version."""
    if os.path.splitext(path)[1].lower() not in MP4_EXTS:
        return Protection()
    try:
        st = os.stat(path)
    except OSError:
        return Protection()
    return _protection_cached(path, st.st_size, st.st_mtime_ns)


@functools.cache
def _background_prefix() -> tuple[str, ...]:
    prefix: list[str] = []
    if shutil.which("nice"):
        prefix += ["nice", "-n", "15"]
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", "3"]   # idle I/O class (honoured by BFQ/CFQ; harmless otherwise)
    return tuple(prefix)


def background(cmd: list[str]) -> list[str]:
    """Run a helper process (ffprobe, ffmpeg for previews) at the lowest CPU and I/O
    priority, so indexing never competes with playback or anything else on the machine."""
    return [*_background_prefix(), *cmd]


# ffprobe and ffmpeg read exactly the file they're given and nothing it might point to. Two explicit limits, so this
# doesn't rest on any one ffmpeg build's defaults:
# - protocols: the local file, or, for an encrypted upload, only the loopback stream (crypto.ffmpeg_input);
# - demuxers: real media containers only (no playlist, concat or other formats that open further inputs).
INPUT_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,flv,mpeg,mpegts,mpegvideo,ogg,h264,hevc"


def input_options(src: str) -> list[str]:
    """Options that go right before an input (`-i src` for ffmpeg, the path for ffprobe)."""
    protocols = "http,tcp" if src.startswith("http://127.0.0.1:") else "file"
    return ["-protocol_whitelist", protocols, "-format_whitelist", INPUT_FORMATS]


async def ffprobe(path: str, timeout: float = 60) -> dict:
    with crypto.ffmpeg_input(path) as src:
        return await _ffprobe(src, timeout)


async def _ffprobe(path: str, timeout: float) -> dict:
    proc = await asyncio.create_subprocess_exec(
        *background(["ffprobe", "-v", "error", "-threads", "1", "-print_format", "json",
                     "-show_format", "-show_streams", *input_options(path), path]),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ProbeTimeout(f"ffprobe timed out after {timeout}s")
    if proc.returncode != 0:
        raise ProbeError(err.decode(errors="replace").strip() or f"ffprobe exited {proc.returncode}")
    return json.loads(out)


def _rate(value: str | None) -> float | None:
    if not value or value == "0/0":
        return None
    num, _, den = value.partition("/")
    try:
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_video_probe(data: dict) -> dict:
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ProbeError("no video stream")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    bitrate = _float(fmt.get("bit_rate"))
    return {
        "duration": _float(fmt.get("duration")) or _float(video.get("duration")),
        "width": video.get("width"),
        "height": video.get("height"),
        "framerate": _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate")),
        "bitrate": int(bitrate) if bitrate else None,
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name") if audio else None,
        "container": fmt.get("format_name"),
    }


@dataclass(frozen=True)
class ImageInfo:
    width: int
    height: int
    format: str


def probe_image(fp) -> ImageInfo:
    """Read dimensions from the image header only; fp is a path or a file object."""
    if isinstance(fp, (str, os.PathLike)):
        try:
            with crypto.open_media(fp) as f:
                return _probe_image_file(f)
        except OSError as e:
            raise ProbeError(f"unreadable image: {e}") from e
    return _probe_image_file(fp)


def _probe_image_file(fp) -> ImageInfo:
    try:
        with Image.open(fp) as im:
            return ImageInfo(im.width, im.height, (im.format or "").lower())
    except Exception as e:  # Pillow raises a variety of types for bad input
        raise ProbeError(f"unreadable image: {e}") from e


# Limits for zip archives. A member is read only if it's an image no larger than ARCHIVE_MAX_MEMBER once
# unpacked (some readers hold a whole member in memory); an archive with more than ARCHIVE_MAX_MEMBERS
# entries, or more than ARCHIVE_MAX_TOTAL of images, isn't read further.
ARCHIVE_MAX_MEMBER = 64 * 1024 * 1024
ARCHIVE_MAX_TOTAL = 50 * 1024 * 1024 * 1024
ARCHIVE_MAX_MEMBERS = 50_000


def member_ok(zi: zipfile.ZipInfo) -> bool:
    """Whether a zip member is within the size limit."""
    return zi.file_size <= ARCHIVE_MAX_MEMBER


@dataclass(frozen=True)
class ArchiveMember:
    path: str
    size: int
    info: ImageInfo


def read_archive(path: str) -> tuple[list[ArchiveMember], int]:
    """List image members of a zip archive. Returns (members, unreadable_count)."""
    members, bad = [], 0
    try:
        zf = zipfile.ZipFile(crypto.open_media(path))
    except zipfile.BadZipFile as e:
        raise ProbeError(f"bad archive: {e}") from e
    with zf:
        infos = zf.infolist()
        if len(infos) > ARCHIVE_MAX_MEMBERS:
            raise ProbeError(f"archive has {len(infos)} entries (the limit is {ARCHIVE_MAX_MEMBERS})")
        total = 0
        for zi in infos:
            name = zi.filename
            parts = PurePosixPath(name).parts
            if zi.is_dir() or any(p.startswith(".") or p == "__MACOSX" for p in parts):
                continue
            if classify(name) != "image":
                continue
            if not member_ok(zi):
                log.info("archive %s: %s is over the %d MB member limit; not read", path, name, ARCHIVE_MAX_MEMBER >> 20)
                bad += 1
                continue
            total += zi.file_size
            if total > ARCHIVE_MAX_TOTAL:
                raise ProbeError("archive's images are larger in total than the limit")
            try:
                with zf.open(zi) as fp:
                    members.append(ArchiveMember(name, zi.file_size, probe_image(fp)))
            except ProbeError:
                bad += 1
    return members, bad
