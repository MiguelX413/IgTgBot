# InstagramTelegramBot

Posts Instagram media to Telegram. Requires Python 3.14 and [uv](https://docs.astral.sh/uv/getting-started/installation/).

## Setup and run

```sh
uv python install
uv sync --locked --all-extras
uv run igtgbot --help
uv run igtgbot YOUR_TELEGRAM_TOKEN --uid YOUR_TELEGRAM_USER_ID --user YOUR_INSTAGRAM_USERNAME
```

You can also run `uv run python -m igtgbot`. Run from the repository root to use its `session.json` and log file; installed copies use the directory you launch them from.

Set `TG_TOKEN` instead of supplying the token argument if preferred. Instagram login prompts for credentials and saves a session in `session.json`. Use `--no-login` to skip Instagram login, or `--no-whitelist` to allow all Telegram users.

Rich logging and expanded hashtag matching are optional. Install individual extras with `--extra rich` or `--extra regex`, or omit `--all-extras` for the base dependencies. Add `--no-dev` for deployment without development tools.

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
