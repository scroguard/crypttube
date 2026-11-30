"""Filesystem scanner: walks a library (or a subtree of one) and reconciles it with the DB.

Guarantees:
- Original media is only ever read (and is mounted read-only anyway).
- Unchanged files (same path, size, mtime) cost zero DB round-trips and zero probes.
- Files that vanish are soft-marked missing, never deleted, so user metadata survives
  an unmounted drive or a file that is being moved.
- Moved/renamed files are matched by (oshash, size) and keep their scene/image rows.
- Files that arrive in a folder linked to a performer or studio get tagged, in the same
  transaction that indexes them (app/folder_links.py).
- Files modified within `settle_seconds` are skipped (likely still being copied) and
  reported back so the caller can schedule a delayed re-scan.
"""

import asyncio
import fnmatch
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg

from app import crypto, folder_links, media
from app.config import get_settings
from app.jobs import JobContext

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
BATCH = 64


class ScanError(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    path: str
    size: int
    mod_time: datetime
    kind: str


@dataclass
class ScanStats:
    new: int = 0
    updated: int = 0
    moved: int = 0
    missing: int = 0
    reappeared: int = 0
    failed: int = 0
    unsettled: int = 0
    unreadable: int = 0   # known unreadable files, unchanged since: skipped
    tagged: int = 0       # arrivals tagged through a linked folder
    errors: list[str] = field(default_factory=list)
    # scenes whose content is new or changed, i.e. that need generated assets
    scene_ids: list[int] = field(default_factory=list)
    # images that are new or changed, i.e. that need thumbnails
    image_ids: list[int] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"{v} {k}" for k, v in vars(self).items() if isinstance(v, int) and v and k != "unreadable"]
        return ", ".join(parts) or "no changes"


def _stem(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def _is_within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


# A scan that would newly mark more than this share of a folder's files missing stops instead (a mount
# that is half there, or a folder that briefly reads as empty), unless the request says it's intended.
MISSING_CAP_SHARE = 0.2
MISSING_CAP_MIN = 50


def walk(root: Path, library_root: Path, excludes: list[str], skip_dir: Path,
         unreadable_dirs: list[str] | None = None) -> list[Entry]:
    """Collect media files under root. Runs in a worker thread. A folder that can't be listed is added to
    `unreadable_dirs` (its files are then unknown, not missing); if `root` itself can't be, ScanError."""
    entries = []
    failed = unreadable_dirs if unreadable_dirs is not None else []

    def on_error(e: OSError) -> None:
        if e.filename is not None and os.path.realpath(e.filename) == os.path.realpath(root):
            raise ScanError(f"couldn't read {root}: {e.strerror or e}")
        if e.filename is None:                  # can't tell which folder: treat it as the whole scan failing
            raise ScanError(f"couldn't read part of {root}: {e.strerror or e}")
        failed.append(str(e.filename))
    private = crypto.is_private(library_root)

    def excluded(p: str) -> bool:
        rel = os.path.relpath(p, library_root)
        return any(fnmatch.fnmatch(rel, pat) for pat in excludes)

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".")
            and not _is_within(Path(dirpath, d), skip_dir)
            and not excluded(os.path.join(dirpath, d))
        ]
        for name in filenames:
            if name.startswith("."):
                continue
            kind = media.classify(name)
            if kind is None:
                continue
            path = os.path.join(dirpath, name)
            if excluded(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue  # vanished between listdir and stat
            mod_time = EPOCH + timedelta(microseconds=st.st_mtime_ns // 1000)
            # An encrypted upload is a little larger on disk; record the content's size, so
            # encrypting an existing file doesn't look like a change.
            size = crypto.plain_size(path, st.st_size) if private else st.st_size
            entries.append(Entry(path, size, mod_time, kind))
    return entries


class Scanner:
    def __init__(
        self,
        pool: asyncpg.Pool,
        generated_dir: Path,
        *,
        ctx: JobContext | None = None,
        settle_seconds: float = 10,
        probe_concurrency: int = 4,
    ):
        self.pool = pool
        self.generated_dir = generated_dir
        self.ctx = ctx
        self.settle_seconds = settle_seconds
        self.sem = asyncio.Semaphore(probe_concurrency)
        self.stats = ScanStats()
        self._folder_galleries: dict[str, int] = {}
        self._folder_locks: dict[str, asyncio.Lock] = {}
        self._affected_galleries: set[int] = set()
        self._failures: list[tuple[Entry, str, bool]] = []    # entry, reason, timed out
        self._indexed: list[str] = []
        self._has_links = False
        self._moved_from: dict[int, str] = {}

    async def scan(self, library_id: int, subpath: str | None = None, *, allow_missing: bool = False) -> ScanStats:
        lib = await self.pool.fetchrow("SELECT * FROM library_paths WHERE id = $1", library_id)
        if lib is None:
            raise ScanError(f"library {library_id} does not exist")
        lib_root = Path(lib["path"])
        # Refuse to reconcile against an absent root: an unmounted drive would
        # otherwise look like every file was deleted.
        if not lib_root.is_dir():
            raise ScanError(f"library path {lib_root} is not available")

        root = Path(subpath) if subpath else lib_root
        if not _is_within(root, lib_root):
            raise ScanError(f"{root} is outside library {lib_root}")

        self._has_links = await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM folder_links WHERE library_id = $1)", library_id)
        unreadable_dirs: list[str] = []
        entries = await asyncio.to_thread(
            walk, root, lib_root, list(lib["exclude_patterns"]), self.generated_dir, unreadable_dirs
        )
        existing = {
            r["path"]: r
            for r in await self.pool.fetch(
                """SELECT id, path, size, mod_time, missing_since FROM files
                   WHERE library_id = $1 AND zip_file_id IS NULL
                     AND (path = $2 OR starts_with(path, $3))""",
                library_id, str(root), str(root).rstrip("/") + "/",
            )
        }

        now = datetime.now(timezone.utc)
        settle_cutoff = now - timedelta(seconds=self.settle_seconds)
        # A modification time in the future (a NAS whose clock runs ahead) would look unsettled on
        # every scan, and the scan re-queues itself while anything is unsettled; treat it as settled.
        # The trade-off: with a clock more than settle_seconds ahead, a file still being copied can be
        # indexed half-written; the next scan sees it change and indexes it again (README).
        future = now + timedelta(seconds=self.settle_seconds)
        seen = {e.path for e in entries}
        # Files under a folder that couldn't be listed are unknown, not missing.
        blind = tuple(d.rstrip("/") + "/" for d in unreadable_dirs)
        vanished = [r for p, r in existing.items() if p not in seen and not p.startswith(blind)]

        # Files known to be unreadable are left alone until they change. A probe that only timed
        # out is no verdict on the file (a busy host can starve it), so it's tried again once
        # probe_timeout_retry_hours have passed (issue #30).
        known = await self.pool.fetch(
            """SELECT path, size, mod_time,
                      timed_out AND last_seen < now() - make_interval(secs => $4) AS retry
               FROM unreadable_files
               WHERE library_id = $1 AND (path = $2 OR starts_with(path, $3))""",
            library_id, str(root), str(root).rstrip("/") + "/",
            get_settings().probe_timeout_retry_hours * 3600,
        )
        unreadable = {r["path"]: (r["size"], r["mod_time"]) for r in known if not r["retry"]}
        known_unreadable = [r["path"] for r in known]     # all of them, so a deleted one is forgotten
        new, changed, reappeared = [], [], []
        for e in entries:
            if settle_cutoff < e.mod_time <= future:
                self.stats.unsettled += 1
                continue
            row = existing.get(e.path)
            # (also when it has an entry: an indexed file that was later overwritten
            # with a damaged copy must not be re-read on every scan either)
            if unreadable.get(e.path) == (e.size, e.mod_time):
                self.stats.unreadable += 1
                continue
            if row is None:
                new.append(e)
            elif row["size"] != e.size or row["mod_time"] != e.mod_time:
                changed.append((e, row["id"]))
            elif row["missing_since"] is not None:
                reappeared.append(row["id"])

        if reappeared:
            await self.pool.execute(
                "UPDATE files SET missing_since = NULL WHERE id = ANY($1)", reappeared
            )
            self.stats.reappeared = len(reappeared)

        new_hashed = await self._hash_all(new)
        moved = await self._match_moves(new_hashed, vanished, library_id)
        new_hashed = [(e, h) for e, h in new_hashed if e.path not in moved]

        still_vanished = [
            r["id"] for r in vanished
            if r["missing_since"] is None and r["id"] not in moved.values()
        ]
        # Counted after moves are matched, so renaming a big folder isn't mistaken for losing it.
        if not allow_missing and len(still_vanished) > max(MISSING_CAP_MIN, MISSING_CAP_SHARE * len(existing)):
            raise ScanError(
                f"this scan would mark {len(still_vanished)} of {len(existing)} files in {root} missing, so it "
                "stopped before marking them. If the storage is fine and they really were removed, use "
                "\"Scan, accepting missing files\" for this library.")
        if still_vanished:
            await self.pool.execute(
                "UPDATE files SET missing_since = now() WHERE id = ANY($1)", still_vanished
            )
            self.stats.missing = len(still_vanished)

        by_path = {e.path: e for e in entries}
        work = (
            [(e, None, "new") for e, _ in new_hashed]
            + [(e, fid, "updated") for e, fid in changed]
            + [(by_path[p], fid, "moved") for p, fid in moved.items()]
        )
        hashes = {e.path: h for e, h in new_hashed}
        total = len(work)
        for i in range(0, total, BATCH):
            if self.ctx and await self.ctx.cancelled():
                break
            await asyncio.gather(*(
                self._process(e, fid, library_id, lib["create_folder_galleries"], hashes.get(e.path), how)
                for e, fid, how in work[i:i + BATCH]
            ))
            if self.ctx:
                await self.ctx.progress(min(1.0, (i + BATCH) / total), f"processed {min(total, i + BATCH)}/{total}")

        await self._finalize_galleries()
        await pair_live_photos(self.pool, library_id)
        await self._record_unreadable(library_id, [p for p in known_unreadable if p not in seen])
        return self.stats

    async def _record_unreadable(self, library_id: int, gone: list[str]) -> None:
        """Remember what couldn't be read; forget what now could, or is no longer there."""
        async with self.pool.acquire() as conn, conn.transaction():
            if self._failures:
                await conn.executemany(
                    """INSERT INTO unreadable_files (path, library_id, size, mod_time, reason, timed_out)
                       VALUES ($1, $2, $3, $4, $5, $6)
                       ON CONFLICT (path) DO UPDATE SET library_id = EXCLUDED.library_id, size = EXCLUDED.size,
                           mod_time = EXCLUDED.mod_time, reason = EXCLUDED.reason, timed_out = EXCLUDED.timed_out,
                           last_seen = now()""",
                    [(e.path, library_id, e.size, e.mod_time, reason, timed_out)
                     for e, reason, timed_out in self._failures])
            forget = self._indexed + gone
            if forget:
                await conn.execute("DELETE FROM unreadable_files WHERE path = ANY($1::text[])", forget)

    async def _hash_all(self, entries: list[Entry]) -> list[tuple[Entry, str | None]]:
        """Fingerprint new files, a few at a time. (Hashing everything at once put one
        blocked thread per file on the disk and drove the machine's load through the roof.)"""
        async def one(e: Entry):
            async with self.sem:
                try:
                    return e, await asyncio.to_thread(media.oshash, e.path)
                except OSError:
                    return e, None

        out: list[tuple[Entry, str | None]] = []
        for i in range(0, len(entries), BATCH):
            if self.ctx and await self.ctx.cancelled():
                break
            out += await asyncio.gather(*(one(e) for e in entries[i:i + BATCH]))
            if self.ctx:
                await self.ctx.progress(0.0, f"reading {len(out)}/{len(entries)} new files")
        return out

    async def _match_moves(self, new_hashed, vanished, library_id) -> dict[str, int]:
        """Pair new paths with vanished/missing files that have the same content hash."""
        hashes = [h for _, h in new_hashed if h]
        if not hashes:
            return {}
        # Only within libraries of the same owner: an upload identical to someone else's
        # missing file is a different file, not a move. Otherwise a scene and its
        # metadata could be pulled across the privacy boundary between owners.
        candidates = await self.pool.fetch(
            """SELECT f.id, f.path, f.size, f.oshash FROM files f
               JOIN library_paths l ON l.id = f.library_id
               WHERE f.zip_file_id IS NULL AND f.oshash = ANY($1)
                 AND (f.missing_since IS NOT NULL OR f.id = ANY($2))
                 AND l.owner_id IS NOT DISTINCT FROM
                     (SELECT owner_id FROM library_paths WHERE id = $3)""",
            hashes, [r["id"] for r in vanished], library_id,
        )
        pool: dict[tuple[str, int], list[tuple[int, str]]] = {}
        for c in candidates:
            pool.setdefault((c["oshash"], c["size"]), []).append((c["id"], c["path"]))
        moved = {}
        for e, h in new_hashed:
            ids = pool.get((h, e.size))
            if ids:
                fid, old_path = ids.pop()
                await self.pool.execute(
                    """UPDATE files SET path = $2, library_id = $3, mod_time = $4, missing_since = NULL
                       WHERE id = $1""",
                    fid, e.path, library_id, e.mod_time,
                )
                moved[e.path] = fid
                self._moved_from[fid] = old_path
        return moved

    async def _process(self, e: Entry, file_id, library_id, folder_galleries, oshash, how):
        try:
            async with self.sem:
                if how == "updated":
                    oshash = await asyncio.to_thread(media.oshash, e.path)
                if e.kind == "video":
                    probe = media.parse_video_probe(await media.ffprobe(e.path))
                elif e.kind == "image":
                    probe = await asyncio.to_thread(media.probe_image, e.path)
                else:
                    probe = await asyncio.to_thread(media.read_archive, e.path)
            # Resolve the folder gallery *before* taking a connection for the
            # transaction: acquiring a second pool connection while holding one
            # deadlocks once every pooled connection is held by a waiting task.
            gallery_id = None
            if e.kind == "image" and folder_galleries:
                gallery_id = await self._folder_gallery(os.path.dirname(e.path), library_id)
            async with self.pool.acquire() as conn, conn.transaction():
                if file_id is None:
                    file_id = await conn.fetchval(
                        """INSERT INTO files (library_id, path, size, mod_time, oshash)
                           VALUES ($1, $2, $3, $4, $5) RETURNING id""",
                        library_id, e.path, e.size, e.mod_time, oshash,
                    )
                elif how == "updated":
                    await conn.execute(
                        """UPDATE files SET size = $2, mod_time = $3, oshash = $4, missing_since = NULL
                           WHERE id = $1""",
                        file_id, e.size, e.mod_time, oshash,
                    )
                if e.kind == "video":
                    scene_id = await self._upsert_scene(conn, file_id, e.path, probe)
                    if how != "moved":
                        self.stats.scene_ids.append(scene_id)
                elif e.kind == "image":
                    await self._upsert_image(conn, file_id, e.path, probe, gallery_id)
                else:
                    await self._upsert_archive(conn, file_id, library_id, e, probe)
                if self._has_links and how != "updated":
                    self.stats.tagged += await folder_links.apply(conn, file_id, self._moved_from.get(file_id))
            setattr(self.stats, how, getattr(self.stats, how) + 1)
            self._indexed.append(e.path)
        except (media.ProbeError, OSError, ValueError, asyncpg.PostgresError) as exc:
            self._record_failure(e, exc)
            if not isinstance(exc, asyncpg.PostgresError):     # a database hiccup isn't the file's fault
                self._failures.append((e, str(exc).strip()[:1000] or type(exc).__name__,
                                       isinstance(exc, media.ProbeTimeout)))

    def _record_failure(self, e: Entry, exc: Exception) -> None:
        log.warning("failed to index %s: %s", e.path, exc)
        self.stats.failed += 1
        if len(self.stats.errors) < 20:
            self.stats.errors.append(f"{e.path}: {exc}")

    async def _upsert_scene(self, conn, file_id: int, path: str, p: dict) -> int:
        # Title defaults to the filename on first index only; later scans never touch it.
        return await conn.fetchval(
            """INSERT INTO scenes (file_id, duration, width, height, framerate, bitrate,
                                   video_codec, audio_codec, container, title)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
               ON CONFLICT (file_id) DO UPDATE SET
                   duration = EXCLUDED.duration, width = EXCLUDED.width, height = EXCLUDED.height,
                   framerate = EXCLUDED.framerate, bitrate = EXCLUDED.bitrate,
                   video_codec = EXCLUDED.video_codec, audio_codec = EXCLUDED.audio_codec,
                   container = EXCLUDED.container
               RETURNING id""",
            file_id, p["duration"], p["width"], p["height"], p["framerate"], p["bitrate"],
            p["video_codec"], p["audio_codec"], p["container"], _stem(path),
        )

    async def _upsert_image(self, conn, file_id, path, info: media.ImageInfo, gallery_id: int | None) -> None:
        image_id = await conn.fetchval(
            """INSERT INTO images (file_id, width, height, format, title) VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (file_id) DO UPDATE SET
                   width = EXCLUDED.width, height = EXCLUDED.height, format = EXCLUDED.format
               RETURNING id""",
            file_id, info.width, info.height, info.format, _stem(path),
        )
        self.stats.image_ids.append(image_id)
        if gallery_id is None:
            return
        # A moved image leaves its old folder gallery.
        old = await conn.fetch(
            """DELETE FROM gallery_images gi USING galleries g
               WHERE gi.image_id = $1 AND gi.gallery_id = g.id
                 AND g.folder_path IS NOT NULL AND g.id <> $2
               RETURNING gi.gallery_id""",
            image_id, gallery_id,
        )
        await conn.execute(
            "INSERT INTO gallery_images (gallery_id, image_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            gallery_id, image_id,
        )
        self._affected_galleries.update([gallery_id, *(r["gallery_id"] for r in old)])

    async def _folder_gallery(self, folder: str, library_id: int) -> int:
        """Get or create the gallery for a folder. Runs in its own autocommit statement
        under a per-folder lock: concurrent image transactions would otherwise race on
        the insert, and the loser's snapshot can't see the winner's row."""
        if folder in self._folder_galleries:
            return self._folder_galleries[folder]
        async with self._folder_locks.setdefault(folder, asyncio.Lock()):
            if folder not in self._folder_galleries:
                gallery_id = await self.pool.fetchval(
                    """INSERT INTO galleries (folder_path, title, library_id) VALUES ($1, $2, $3)
                       ON CONFLICT (folder_path) DO NOTHING RETURNING id""",
                    folder, os.path.basename(folder), library_id,
                ) or await self.pool.fetchval("SELECT id FROM galleries WHERE folder_path = $1", folder)
                self._folder_galleries[folder] = gallery_id
        return self._folder_galleries[folder]

    async def _upsert_archive(self, conn, zip_file_id, library_id, e: Entry, probe) -> None:
        members, bad = probe
        self.stats.failed += bad
        gallery_id = await conn.fetchval(
            """WITH ins AS (
                   INSERT INTO galleries (zip_file_id, title) VALUES ($1, $2)
                   ON CONFLICT (zip_file_id) DO NOTHING RETURNING id)
               SELECT id FROM ins UNION ALL SELECT id FROM galleries WHERE zip_file_id = $1
               LIMIT 1""",
            zip_file_id, Path(e.path).stem,
        )
        existing = {
            r["path"]: r["id"]
            for r in await conn.fetch("SELECT id, path FROM files WHERE zip_file_id = $1", zip_file_id)
        }
        current = {m.path for m in members}
        gone = [fid for p, fid in existing.items() if p not in current]
        if gone:
            await conn.execute("DELETE FROM files WHERE id = ANY($1)", gone)
        for m in members:
            member_file_id = existing.get(m.path)
            if member_file_id is None:
                member_file_id = await conn.fetchval(
                    """INSERT INTO files (library_id, zip_file_id, path, size, mod_time)
                       VALUES ($1, $2, $3, $4, $5) RETURNING id""",
                    library_id, zip_file_id, m.path, m.size, e.mod_time,
                )
            else:
                await conn.execute(
                    "UPDATE files SET size = $2, mod_time = $3 WHERE id = $1",
                    member_file_id, m.size, e.mod_time,
                )
            image_id = await conn.fetchval(
                """INSERT INTO images (file_id, width, height, format, title) VALUES ($1, $2, $3, $4, $5)
                   ON CONFLICT (file_id) DO UPDATE SET
                       width = EXCLUDED.width, height = EXCLUDED.height, format = EXCLUDED.format
                   RETURNING id""",
                member_file_id, m.info.width, m.info.height, m.info.format, _stem(m.path),
            )
            self.stats.image_ids.append(image_id)
            await conn.execute(
                "INSERT INTO gallery_images (gallery_id, image_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                gallery_id, image_id,
            )
        self._affected_galleries.add(gallery_id)

    async def _finalize_galleries(self) -> None:
        """Order filesystem-backed galleries by natural filename, pick a cover, drop empties."""
        ids = list(self._affected_galleries)
        if not ids:
            return
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """UPDATE gallery_images gi SET position = o.rn
                   FROM (SELECT gi2.gallery_id, gi2.image_id,
                                row_number() OVER (PARTITION BY gi2.gallery_id
                                                   ORDER BY f.path COLLATE natural_sort) AS rn
                         FROM gallery_images gi2
                         JOIN images i ON i.id = gi2.image_id
                         JOIN files f ON f.id = i.file_id
                         WHERE gi2.gallery_id = ANY($1)) o
                   WHERE gi.gallery_id = o.gallery_id AND gi.image_id = o.image_id
                     AND gi.position IS DISTINCT FROM o.rn""",
                ids,
            )
            await conn.execute(
                """DELETE FROM galleries
                   WHERE id = ANY($1) AND image_count = 0
                     AND (folder_path IS NOT NULL OR zip_file_id IS NOT NULL)""",
                ids,
            )
            await conn.execute(
                """UPDATE galleries g SET cover_image_id = (
                       SELECT image_id FROM gallery_images
                       WHERE gallery_id = g.id ORDER BY position, image_id LIMIT 1)
                   WHERE g.id = ANY($1)
                     AND (g.cover_image_id IS NULL OR NOT EXISTS (
                         SELECT 1 FROM gallery_images
                         WHERE gallery_id = g.id AND image_id = g.cover_image_id))""",
                ids,
            )


LIVE_PHOTO_MAX_SECONDS = 6
# Same folder, same name but for the extension (any case): IMG_1234.HEIC + IMG_1234.MOV.
_STEM = r"lower(regexp_replace({}, '\.[^./]+$', ''))"


async def pair_live_photos(pool: asyncpg.Pool, library_id: int) -> int:
    """Pair Live Photos (a photo and a short video saved side by side) in one library:
    the image gets `live_scene_id`, the scene `is_live_photo`. Pairs whose files went
    away are undone. Returns how many images are paired."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            rf"""CREATE TEMP TABLE live_pairs ON COMMIT DROP AS
                SELECT DISTINCT ON (i.id) i.id AS image_id, s.id AS scene_id
                FROM images i JOIN files fi ON fi.id = i.file_id
                JOIN files fs ON fs.library_id = fi.library_id AND fs.zip_file_id IS NULL
                     AND fs.missing_since IS NULL AND {_STEM.format("fs.path")} = {_STEM.format("fi.path")}
                JOIN scenes s ON s.file_id = fs.id
                WHERE fi.library_id = $1 AND fi.zip_file_id IS NULL AND fi.missing_since IS NULL
                  AND lower(fi.path) ~ '\.(heic|heif|jpe?g)$' AND lower(fs.path) ~ '\.(mov|mp4)$'
                  AND coalesce(s.duration, 0) <= {LIVE_PHOTO_MAX_SECONDS}
                ORDER BY i.id, s.id""", library_id)
        await conn.execute(
            """UPDATE images i SET live_scene_id = p.scene_id FROM live_pairs p
               WHERE i.id = p.image_id AND i.live_scene_id IS DISTINCT FROM p.scene_id""")
        await conn.execute(
            """UPDATE images i SET live_scene_id = NULL
               WHERE i.library_id = $1 AND i.live_scene_id IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM live_pairs p WHERE p.image_id = i.id)""", library_id)
        await conn.execute(
            """UPDATE scenes s SET is_live_photo = x.paired FROM (
                   SELECT s2.id, EXISTS (SELECT 1 FROM images i WHERE i.live_scene_id = s2.id) AS paired
                   FROM scenes s2 WHERE s2.library_id = $1) x
               WHERE s.id = x.id AND s.is_live_photo IS DISTINCT FROM x.paired""", library_id)
        return await conn.fetchval("SELECT count(*) FROM live_pairs")
