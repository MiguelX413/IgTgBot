# InstagramTelegramBot

Posts Instagram media to Telegram. Requires Python 3.14 and [uv](https://docs.astral.sh/uv/getting-started/installation/).

## Setup

```sh
uv python install
uv sync --locked --all-extras
cp secrets.example.py secrets.py
```

Set `TOKEN`, `IG_USER`, and `WHITELIST` in `secrets.py`, then run:

```sh
uv run igtgbot
```

`uv run python -m igtgbot` also works. Settings, sessions, logs, and default cache paths use the directory you launch from. Local secrets, sessions, and default caches are ignored by Git.

Token precedence is `TG_TOKEN` environment variable, `TOKEN` environment variable, positional token argument, then `TOKEN` in `secrets.py`.

`WHITELIST` is a set of Telegram user IDs, such as `{123456789, 987654321}`. An empty set allows nobody; `None` allows everyone. Set `IG_USER = None` to skip Instagram login. CLI options override these settings: `--user`, repeated `--uid`, `--no-login`, and `--no-whitelist`. Missing settings require the corresponding options; see `uv run igtgbot --help`.

Use `/help` in Telegram for commands and examples. Posts and Reels take shortcodes, not full URLs.

`INSTAGRAM_REQUEST_INTERVAL` defaults to 10 seconds between lookups across all users, including CDN URL refreshes. Set it to `0` in `secrets.py` to disable. `INSTAGRAM_COOLDOWN` defaults to 300 seconds after Instagram throttles a request. Cached replies bypass both waits.

Valid Instagram sessions are reused. Otherwise, login prompts for a hidden password and an optional auth code, saving `session.json` after success.

Rich logging and expanded hashtag matching are optional: install `--extra rich` or `--extra regex`, or both with `--all-extras`. Add `--no-dev` to omit development tools.

## Caching

Metadata and Telegram file IDs persist in SQLite. Metadata refreshes after ten minutes; temporary Instagram failures fall back to saved metadata. Authentication and not-found errors are reported normally.

Defaults in `secrets.py`:

```python
CACHE_PATH = "igtgbot-cache.sqlite3"
METADATA_TTL = 600  # Seconds; 0 refreshes every request.
MEDIA_RETENTION = 7 * 24 * 60 * 60
MEDIA_DIR = "igtgbot-media"
```

Commands upload downloaded media and reuse Telegram file IDs on repeat sends. Music attached to photos and albums is sent as a separate audio reply with the track title and artist. Rejected IDs trigger another upload. Failed downloads refresh the URL once before falling back to URL sending. Inline results use file IDs or URLs, with text results when media previews are unavailable.

`MEDIA_RETENTION` is measured from download time: `0` discards local files once prepared for upload, positive seconds retain them for that duration, and `None` keeps them forever. Downloads run separately from Instagram lookups and cache reads. Expired files are cleaned up automatically; metadata and Telegram file IDs remain saved.

Legacy `CACHE_MEDIA = True` preserves indefinite retention unless `MEDIA_RETENTION` is explicitly set. Remove the database to clear metadata and file IDs.

Lookup durations and failures are logged by default. Use `--debug` for cache hits and rate-limit waits, and `--log-file` to save logs to `IgTgBot.log`.

## Development

```sh
uv sync --locked --group dev --all-extras
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run python -m unittest discover -s tests
uv build
```

Code lives in `src/igtgbot/`; tests live in `tests/`. Apply formatting with `uv run ruff format .`. Update dependencies with `uv lock --upgrade`, commit `uv.lock`, and rerun the checks.
