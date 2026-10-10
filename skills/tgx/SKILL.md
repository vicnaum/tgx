---
name: tgx
description: "Fetch, sync, export, and pack Telegram chats using the tgx CLI (telegramFetcher) and tg_packer. Use when the user wants to: (1) Update a Telegram chat to latest, (2) Sync or archive a Telegram chat locally, (3) Export messages from a Telegram chat/channel/group to txt or jsonl, (4) Find a Telegram dialog by name, (5) Pack an exported chat log into a compressed AI-friendly format, (6) Download photos/media from a Telegram chat, (7) Any task involving tgx, telegramFetcher, or local Telegram message archives. Triggers on mentions of tgx, telegramFetcher, Telegram chat fetch/sync/export/update/pack, Telegram archive, or making a chat up-to-date."
---

# tgx — Telegram Archiver and Packer

Wraps two tools already installed locally:

- **`tgx`** CLI at `~/.local/bin/tgx` — syncs Telegram messages into a local SQLite DB and exports them to txt/jsonl. Source: `~/github/telegramFetcher/`.
- **`tg_packer.py`** at `~/github/telegramFetcher/tg_packer.py` — compresses exported txt logs for AI ingestion (strips IDs, merges consecutive messages by author, simplifies timestamps). Run via its venv: `~/github/telegramFetcher/.venv/bin/python`.

Session lives at `~/.config/tgx/tgx.session`. DB lives at `~/.config/tgx/tgx.sqlite` (moved 2026-08 from the old `~/github/telegramFetcher/tgx.sqlite`, which is a stale Mar-2026 copy — don't read that one).

## Setup check

Before the first command in a session, verify auth:

```bash
tgx auth-test
```

If unauthorized, tell the user to run `tgx` interactively to log in. Do not attempt interactive login from inside a tool call.

## Core workflow: update a chat

This is the default workflow when the user says "update X chat" or "make X up to date":

1. **Resolve peer** — if the user named a chat (not a peer_id), search for it:
   ```bash
   tgx dialogs --search <keyword>
   ```
   Returns matching dialogs with `peer_id`. Use the numeric peer_id (negative for groups/channels, positive for users) in subsequent commands.

2. **Check state** — see what's already in the DB vs. what Telegram has:
   ```bash
   tgx stats --peer <peer_id>
   ```
   Shows total messages, latest message date, local coverage %, and how many messages remain to sync.

3. **Sync** — pull new messages into the local DB:
   ```bash
   tgx sync --peer <peer_id>
   ```

4. **Export** — write txt from the DB. If the target directory already has a `<name>_since_<YYYY-MM-DD>.txt`, re-use that same filename and date anchor (overwrite in place) so the user's existing workflow stays consistent:
   ```bash
   tgx export --peer <peer_id> --start <YYYY-MM-DD> --txt <name>_since_<YYYY-MM-DD>.txt
   ```
   For a full export (no date anchor), use `<name>.txt`.

5. **Pack** — always pass `-n` (non-interactive) so it does not prompt for name renames:
   ```bash
   ~/github/telegramFetcher/.venv/bin/python ~/github/telegramFetcher/tg_packer.py pack -n <name>.txt
   ```
   Produces `<name>_packed.txt` next to the input. Report the compression ratio to the user.

Run export/pack from the directory where the output files should land — both tools write relative to the current working directory by default.

## File naming convention

The convention used in the user's archive directories:

- Full history: `<name>.txt` + `<name>_packed.txt`
- Partial (since a date): `<name>_since_<YYYY-MM-DD>.txt` + `<name>_since_<YYYY-MM-DD>_packed.txt`

When updating, keep the existing anchor date — do not bump it to today. The anchor represents the start of the window the user wants to read, not the last sync time.

## Command reference

### `tgx dialogs`

```bash
tgx dialogs                     # first 20 dialogs
tgx dialogs --search <keyword>  # filter by title/username
tgx dialogs --all               # all dialogs (slow)
tgx dialogs --limit <n>
```

### `tgx stats`

```bash
tgx stats --peer <peer_id>
```

### `tgx sync`

```bash
tgx sync --peer <peer_id>
```

### `tgx export`

```bash
tgx export --peer <peer_id> [options] --txt <out>.txt [--jsonl <out>.jsonl]
```

Windowing options (combine as needed):
- `--start YYYY-MM-DD` / `--end YYYY-MM-DD` — date range (local tz unless `--tz` set)
- `--last N` — last N messages
- `--since-id <id>` / `--until-id <id>` — message-ID range
- `--tz <IANA>` — parse dates in a specific timezone

Extras:
- `--media [TYPES]` — also download media of the exported messages (default type: `photo`) and put file paths in the export; see `tgx media` below
- `--include-raw` — include full raw_data in JSONL (large)
- `--no-store-raw` — don't persist raw JSON for new messages during the implicit sync

`export` does a tail sync before writing, so you can skip the explicit `tgx sync` step if you're about to export anyway.

### `tgx media`

Downloads media files for messages **already in the DB** (no sync, no export). Not downloaded by default — text-only is the norm; use this when the images matter.

```bash
tgx media --peer <peer_id>                                   # all photos of the chat
tgx media --peer <peer_id> --start YYYY-MM-DD --end YYYY-MM-DD
tgx media --peer <peer_id> --types photo,document --media-max-mb 20
tgx export --peer <peer_id> --start YYYY-MM-DD --txt <out>.txt --media   # one step
```

- Same windowing options as `export` (`--last`, `--start/--end`, `--since-id/--until-id`, `--tz`).
- `--types` (or the value of `export --media`): comma-separated `photo, video, voice, audio, sticker, gif, document`, or `all`. Default `photo`.
- Files land in `~/.config/tgx/media/<peer_id>/<msg_id>.<ext>` (override with `--media-dir` or `$TGX_MEDIA_DIR`).
- Resumable and incremental: existing files are skipped, so re-running is cheap.
- Once downloaded, every later `tgx export` shows the file in the txt as `[photo: /abs/path/123.jpg] caption` (jsonl: `media_path`), with or without `--media`. Paths are relative only if the media dir is inside the export file's directory.
- Photo counts in DBs synced before 2026-10 are inflated: link previews were stored as `photo`. The first `tgx media` run over a range corrects those rows to `web_page` (reported as "not photo after all").

### `tg_packer pack`

```bash
~/github/telegramFetcher/.venv/bin/python ~/github/telegramFetcher/tg_packer.py pack -n <file>.txt [options]
```

Options:
- `-n` / `--no-interactive` — skip name-rename prompts (always pass this from a skill)
- `-o <path>` — custom output path (default: `<input>_packed.txt`)
- `--links full|short|remove` — link handling (default: short, domain only)
- `-s` / `--redact` — redact API keys / tokens / passwords
- `-r` / `--keep-replies` — preserve full reply metadata

There is also a `tg_packer analyze` subcommand for stats-only runs.

## Peer identifiers

`--peer` accepts:
- numeric peer_id (e.g. `-1001234567890` for groups, `123456789` for users)
- `@username`
- `t.me/...` link

Prefer numeric peer_id from `tgx dialogs --search` output — most useful chats are groups with no username.
