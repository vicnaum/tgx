"""Media download for messages already stored in the database."""

import asyncio
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError

from tgx.db import Database, get_db_path
from tgx.sync import get_media_type

logger = logging.getLogger(__name__)

# Media types that have a downloadable file (see sync.get_media_type)
DOWNLOADABLE_TYPES = ("photo", "video", "voice", "audio", "sticker", "gif", "document")

# Telegram's limit of message IDs per GetMessages request
IDS_PER_REQUEST = 100

# Parallel downloads per client
CONCURRENCY = 4


def get_media_dir(override: str | None = None) -> Path:
    """Get media directory from argument, env, or default (next to the database)."""
    path = override or os.environ.get("TGX_MEDIA_DIR")
    if path:
        return Path(path).expanduser().resolve()
    return Path(get_db_path()).parent / "media"


def parse_media_types(value: str) -> list[str]:
    """Parse a comma-separated media type list ('photo,video' or 'all').

    Raises:
        ValueError: If a type is not downloadable
    """
    types = [t.strip().lower() for t in value.split(",") if t.strip()]
    if "all" in types:
        return list(DOWNLOADABLE_TYPES)

    unknown = [t for t in types if t not in DOWNLOADABLE_TYPES]
    if unknown or not types:
        raise ValueError(
            f"Unknown media type(s): {', '.join(unknown) or '(none)'}. "
            f"Use: {', '.join(DOWNLOADABLE_TYPES)} or all"
        )
    return types


def _find_existing(dest_dir: Path, msg_id: int) -> Path | None:
    """Find an already downloaded file for a message (any extension)."""
    for path in dest_dir.glob(f"{msg_id}.*"):
        if path.is_file():
            return path
    return None


async def _download_one(
    msg,
    dest_dir: Path,
    tmp_dir: Path,
    max_bytes: int | None,
    semaphore: asyncio.Semaphore,
    shutdown_event: asyncio.Event | None,
) -> tuple[str, Path | None]:
    """Download media of one message.

    Returns:
        Tuple of (status, path): status is 'downloaded', 'skipped' or 'failed'
    """
    async with semaphore:
        while True:
            if shutdown_event is not None and shutdown_event.is_set():
                return "skipped", None

            if max_bytes is not None and msg.file is not None and (msg.file.size or 0) > max_bytes:
                logger.debug(f"Skipping msg {msg.id}: {msg.file.size} bytes over size limit")
                return "skipped", None

            try:
                # Download to a temp name first so interrupted downloads never
                # leave a truncated file under the final name.
                # Telethon appends the proper extension.
                tmp_path = await msg.download_media(file=str(tmp_dir / str(msg.id)))
            except FloodWaitError as e:
                logger.warning(f"Rate limited! Sleeping {e.seconds}s...")
                await asyncio.sleep(e.seconds)
                continue
            except (RPCError, OSError) as e:
                logger.warning(f"Failed to download media for msg {msg.id}: {e}")
                return "failed", None

            if tmp_path is None:
                # Nothing downloadable (e.g. expired self-destructing media)
                return "skipped", None

            final_path = dest_dir / Path(tmp_path).name
            os.replace(tmp_path, final_path)
            return "downloaded", final_path


async def download_media(
    client: TelegramClient,
    db: Database,
    entity,
    peer_id: int,
    media_types: list[str],
    media_dir: Path,
    last_n: int | None = None,
    since_id: int | None = None,
    until_id: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    max_bytes: int | None = None,
    shutdown_event: asyncio.Event | None = None,
) -> dict:
    """Download media files for messages already in the database.

    Files are saved as <media_dir>/<peer_id>/<msg_id>.<ext> and the path is
    recorded in messages.media_path. Already downloaded files are skipped,
    so the command can be interrupted and re-run.

    Args:
        client: Authenticated TelegramClient
        db: Database instance
        entity: Resolved Telethon entity
        peer_id: Peer ID
        media_types: Media types to download ('photo', 'video', ...)
        media_dir: Root directory for media files
        last_n: Only look at the last N messages
        since_id: Minimum message ID (exclusive)
        until_id: Maximum message ID (exclusive)
        start_date: Start datetime (inclusive, UTC)
        end_date: End datetime (inclusive, UTC)
        max_bytes: Skip files larger than this
        shutdown_event: Optional event to signal graceful shutdown

    Returns:
        Dict with stats: total, existing, downloaded, skipped, reclassified, missing, failed
    """
    rows = db.get_media_messages(
        peer_id,
        media_types,
        last_n=last_n,
        since_id=since_id,
        until_id=until_id,
        start_date=start_date,
        end_date=end_date,
    )

    stats = {
        "total": len(rows),
        "existing": 0,
        "downloaded": 0,
        "skipped": 0,
        "reclassified": 0,
        "missing": 0,
        "failed": 0,
    }

    dest_dir = media_dir / str(peer_id)
    tmp_dir = dest_dir / ".tmp"

    # Work out what still needs downloading
    pending: list[int] = []
    for row in rows:
        if row["media_path"] and os.path.exists(row["media_path"]):
            stats["existing"] += 1
            continue

        # File on disk but not recorded (e.g. interrupted before commit)
        existing = _find_existing(dest_dir, row["id"]) if dest_dir.is_dir() else None
        if existing is not None:
            db.set_media_path(peer_id, row["id"], str(existing))
            stats["existing"] += 1
            continue

        pending.append(row["id"])
    db.commit()

    logger.info(
        f"Media ({', '.join(media_types)}): {stats['total']} in range, "
        f"{stats['existing']} already downloaded, {len(pending)} to fetch"
    )
    if not pending:
        return stats

    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    logger.info(f"Saving to {dest_dir}")

    semaphore = asyncio.Semaphore(CONCURRENCY)
    done = 0

    try:
        for i in range(0, len(pending), IDS_PER_REQUEST):
            if shutdown_event is not None and shutdown_event.is_set():
                logger.info("Shutdown requested, stopping media download")
                break

            chunk = pending[i:i + IDS_PER_REQUEST]

            # Re-fetch messages: file references stored in raw_data expire
            messages = await client.get_messages(entity, ids=chunk)
            fetched = [m for m in messages if m is not None]
            # Deleted on Telegram since they were synced
            stats["missing"] += len(chunk) - len(fetched)

            # Fix rows whose stored type is wrong: edited messages, and link
            # previews that older versions stored as 'photo'/'video'
            found = []
            for msg in fetched:
                actual_type = get_media_type(msg)
                if actual_type in media_types:
                    found.append(msg)
                else:
                    db.set_media_type(peer_id, msg.id, actual_type)
                    stats["reclassified"] += 1

            results = await asyncio.gather(*(
                _download_one(m, dest_dir, tmp_dir, max_bytes, semaphore, shutdown_event)
                for m in found
            ))

            for msg, (status, path) in zip(found, results, strict=True):
                stats[status] += 1
                if path is not None:
                    db.set_media_path(peer_id, msg.id, str(path))
            db.commit()

            done += len(chunk)
            logger.info(f"  {done}/{len(pending)} checked, {stats['downloaded']} downloaded")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    logger.info(
        f"Media complete: {stats['downloaded']} downloaded, {stats['skipped']} skipped, "
        f"{stats['reclassified']} not {'/'.join(media_types)} after all (e.g. link previews), "
        f"{stats['missing']} deleted on Telegram, {stats['failed']} failed"
    )
    return stats
