"""Tests for media download.

Focus on:
- Selecting media messages with export-style filters
- Resumable downloads (existing files are not fetched again)
- Schema migration adding media_path to existing databases
"""

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from telethon.tl.types import MessageMediaWebPage, WebPageEmpty

from tgx.db import Database
from tgx.media import download_media, parse_media_types


@pytest.fixture
def db(tmp_path):
    """Create a temporary database with a mix of media messages."""
    database = Database(str(tmp_path / "test.sqlite"))
    database.update_peer(123, "test", "Test Peer", "group")
    media_types = {1: "photo", 2: None, 3: "video", 4: "photo", 5: "photo", 6: "sticker"}
    for msg_id, media_type in media_types.items():
        database.insert_message(
            msg_id=msg_id,
            peer_id=123,
            date=datetime(2025, 1, msg_id, tzinfo=timezone.utc),
            sender_id=456,
            sender_name="Alice",
            text="",
            reply_to_msg_id=None,
            has_media=media_type is not None,
            media_type=media_type,
            raw_data=None,
        )
    database.commit()
    yield database
    database.close()


class FakeFile:
    def __init__(self, size):
        self.size = size


class FakeMessage:
    """A photo message, or a link whose preview has a photo."""

    def __init__(self, msg_id, size=1000, link_preview=False):
        self.id = msg_id
        self.file = FakeFile(size)
        self.photo = object()
        if link_preview:
            self.media = MessageMediaWebPage(webpage=WebPageEmpty(id=0))
        else:
            self.media = object()

    async def download_media(self, file):
        path = file + ".jpg"
        Path(path).write_bytes(b"x")
        return path


class FakeClient:
    """Stands in for TelegramClient.get_messages(entity, ids=[...])."""

    def __init__(self, deleted=(), sizes=None, link_previews=()):
        self.deleted = set(deleted)
        self.link_previews = set(link_previews)
        self.sizes = sizes or {}
        self.requested: list[int] = []

    async def get_messages(self, entity, ids):
        self.requested.extend(ids)
        return [
            None if i in self.deleted
            else FakeMessage(i, self.sizes.get(i, 1000), i in self.link_previews)
            for i in ids
        ]


class TestParseMediaTypes:
    def test_parse(self):
        assert parse_media_types("photo") == ["photo"]
        assert parse_media_types("photo, Video") == ["photo", "video"]
        assert "sticker" in parse_media_types("all")

    def test_unknown_type_raises(self):
        with pytest.raises(ValueError):
            parse_media_types("photo,web_page")
        with pytest.raises(ValueError):
            parse_media_types("")


class TestGetMediaMessages:
    def test_filters_by_type(self, db):
        assert [r["id"] for r in db.get_media_messages(123, ["photo"])] == [1, 4, 5]
        assert [r["id"] for r in db.get_media_messages(123, ["photo", "video"])] == [1, 3, 4, 5]

    def test_last_n_counts_all_messages(self, db):
        """last_n is the export window (last N messages), not N media messages."""
        assert [r["id"] for r in db.get_media_messages(123, ["photo"], last_n=3)] == [4, 5]

    def test_id_and_date_filters(self, db):
        rows = db.get_media_messages(123, ["photo"], since_id=1, until_id=5)
        assert [r["id"] for r in rows] == [4]

        rows = db.get_media_messages(
            123, ["photo"], start_date=datetime(2025, 1, 4, tzinfo=timezone.utc)
        )
        assert [r["id"] for r in rows] == [4, 5]


class TestDownloadMedia:
    def test_downloads_and_records_paths(self, db, tmp_path):
        client = FakeClient()
        media_dir = tmp_path / "media"

        stats = asyncio.run(download_media(client, db, None, 123, ["photo"], media_dir))

        assert stats["downloaded"] == 3
        assert client.requested == [1, 4, 5]
        for row in db.get_media_messages(123, ["photo"]):
            assert row["media_path"] == str(media_dir / "123" / f"{row['id']}.jpg")
            assert Path(row["media_path"]).is_file()
        assert not (media_dir / "123" / ".tmp").exists()

    def test_rerun_fetches_nothing(self, db, tmp_path):
        media_dir = tmp_path / "media"
        asyncio.run(download_media(FakeClient(), db, None, 123, ["photo"], media_dir))

        client = FakeClient()
        stats = asyncio.run(download_media(client, db, None, 123, ["photo"], media_dir))

        assert stats["existing"] == 3
        assert stats["downloaded"] == 0
        assert client.requested == []

    def test_redownloads_lost_file_and_adopts_unrecorded_file(self, db, tmp_path):
        media_dir = tmp_path / "media"
        asyncio.run(download_media(FakeClient(), db, None, 123, ["photo"], media_dir))

        # File 1 is deleted from disk; file 4 is on disk but not recorded in DB
        (media_dir / "123" / "1.jpg").unlink()
        db.conn.execute("UPDATE messages SET media_path = NULL WHERE id = 4")
        db.commit()

        client = FakeClient()
        stats = asyncio.run(download_media(client, db, None, 123, ["photo"], media_dir))

        assert client.requested == [1]
        assert stats["downloaded"] == 1
        assert stats["existing"] == 2
        assert all(r["media_path"] for r in db.get_media_messages(123, ["photo"]))

    def test_deleted_and_oversized_are_skipped(self, db, tmp_path):
        client = FakeClient(deleted=[1], sizes={4: 5000})
        media_dir = tmp_path / "media"

        stats = asyncio.run(
            download_media(client, db, None, 123, ["photo"], media_dir, max_bytes=2000)
        )

        assert stats["missing"] == 1
        assert stats["skipped"] == 1
        assert stats["downloaded"] == 1
        paths = {r["id"]: r["media_path"] for r in db.get_media_messages(123, ["photo"])}
        assert paths[1] is None and paths[4] is None and paths[5] is not None

    def test_link_previews_are_reclassified_not_downloaded(self, db, tmp_path):
        """Link previews stored as 'photo' by older versions are fixed in the DB."""
        media_dir = tmp_path / "media"

        stats = asyncio.run(
            download_media(FakeClient(link_previews=[4]), db, None, 123, ["photo"], media_dir)
        )

        assert stats["reclassified"] == 1
        assert stats["downloaded"] == 2
        assert not (media_dir / "123" / "4.jpg").exists()
        assert [r["id"] for r in db.get_media_messages(123, ["photo"])] == [1, 5]
        assert [r["id"] for r in db.get_media_messages(123, ["web_page"])] == [4]


class TestMigration:
    def test_adds_media_path_to_existing_db(self, tmp_path):
        """A v1 database (no media_path column) is migrated in place."""
        db_path = str(tmp_path / "old.sqlite")
        Database(db_path).close()

        conn = sqlite3.connect(db_path)
        conn.execute("ALTER TABLE messages DROP COLUMN media_path")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        database = Database(db_path)
        columns = [r[1] for r in database.conn.execute("PRAGMA table_info(messages)")]
        assert "media_path" in columns
        assert database._get_schema_version() == 2
        database.close()
