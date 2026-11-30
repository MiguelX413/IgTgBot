# InstagramTelegramBot

Posts Instagram media to Telegram. Requires Python 3.14 and [uv](https://docs.astral.sh/uv/getting-started/installation/).

## Setup and run

```sh
uv python install
uv sync --locked --all-extras
uv run igtgbot --help
cp secrets.example.py secrets.py
# Set TOKEN, IG_USER, and WHITELIST in secrets.py, then run:
uv run igtgbot
```

You can also run `uv run python -m igtgbot`. Run from the repository root to use its `session.json` and log file; installed copies use the directory you launch them from.

The token is read from `TG_TOKEN` or `TOKEN` in the environment, then the optional token argument, then `TOKEN` in `secrets.py`, in that order. `secrets.py` is loaded from the directory you launch the bot from. It and `session.json` are ignored by Git.

Set `IG_USER` to your Instagram username and `WHITELIST` to a set of Telegram user IDs, such as `{123456789, 987654321}`. `--user` and repeated `--uid` arguments override these settings. Set `IG_USER = None` to skip login or `WHITELIST = None` to allow everyone; an empty whitelist allows nobody. Missing settings require the corresponding CLI options.

Instagram reuses a valid `session.json` without prompting. Missing or expired sessions prompt for a password (hidden) and an optional auth code. The session file is updated only after successful validation or login. The `--no-login` and `--no-whitelist` flags override the file to skip login or allow everyone.

Rich logging and expanded hashtag matching are optional. Install individual extras with `--extra rich` or `--extra regex`, or omit `--all-extras` for the base dependencies. Add `--no-dev` for deployment without development tools.

Metadata and Telegram file IDs are stored in `igtgbot-cache.sqlite3` and survive restarts. Post, story, and profile metadata is refreshed after ten minutes by default. If Instagram is temporarily unavailable or rate-limits requests, the saved metadata is used instead. Authentication and not-found errors still surface normally.

Configure caching in `secrets.py`:

```python
CACHE_PATH = "igtgbot-cache.sqlite3"
METADATA_TTL = 600  # Seconds; 0 refreshes on every request.
CACHE_MEDIA = False
MEDIA_DIR = "igtgbot-media"
```

Set `CACHE_MEDIA = True` to keep local copies of photos and videos sent by commands. Telegram file IDs are preferred for repeat sends; rejected IDs fall back to a local copy or the source URL. Inline results reuse known file IDs and otherwise use URLs. Metadata refreshes update captions and counts without uploading unchanged media again.

Cache paths are relative to the launch directory. Metadata is separated by Instagram account, and file IDs by Telegram bot. The default database and media directory are ignored by Git. There is no automatic deletion of archived files or old metadata; back up or remove them as needed.

## Development

Dependencies and tools are declared in `pyproject.toml`; `uv.lock` records exact versions. Sync all extras for type checking, as in CI:

```sh
uv sync --locked --group dev --all-extras
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run python -m unittest discover -s tests
```

Use `uv run ruff format .` to apply formatting. To refresh dependencies within the declared ranges, run `uv lock --upgrade`, sync again, and run the checks above.

Application code lives in `src/igtgbot/`, with tests in `tests/`. Build a wheel and source distribution with `uv build`.

To-do: highlight items, caching, and further documentation.
