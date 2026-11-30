import math
import os
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType


def load_secrets() -> ModuleType | None:
    path = Path.cwd() / "secrets.py"
    if not path.is_file():
        return None
    spec = spec_from_file_location("_igtgbot_secrets", path)
    if spec is None or spec.loader is None:
        raise ValueError("Could not load secrets.py.")
    module = module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except SyntaxError as error:
        raise ValueError(
            f"Invalid Python syntax in secrets.py at line {error.lineno}."
        ) from None
    return module


def load_token(argument: str | None = None, secrets: ModuleType | None = None) -> str:
    token = os.getenv("TG_TOKEN") or os.getenv("TOKEN") or argument
    if not token:
        token = getattr(
            secrets if secrets is not None else load_secrets(), "TOKEN", None
        )
    if not isinstance(token, str) or not token.strip():
        raise ValueError(
            "Missing Telegram token. Set TOKEN in the environment or secrets.py, "
            "or pass it as an argument."
        )
    return token


@dataclass
class BotConfig:
    token: str
    ig_user: str | None
    whitelist: set[int] | None
    cache_path: str = "igtgbot-cache.sqlite3"
    metadata_ttl: int = 600
    media_retention: int | None = 604800
    media_dir: str = "igtgbot-media"
    instagram_request_interval: float = 10.0
    instagram_cooldown: float = 300.0


def load_config(
    token: str | None = None,
    *,
    ig_user: str | None = None,
    whitelist: list[int] | None = None,
    no_login: bool = False,
    no_whitelist: bool = False,
) -> BotConfig:
    secrets = load_secrets()
    resolved_token = load_token(token, secrets)
    if no_login:
        username = None
    elif ig_user is not None:
        username = ig_user
    elif secrets is not None and hasattr(secrets, "IG_USER"):
        username = secrets.IG_USER
    else:
        raise ValueError("Set IG_USER in secrets.py or use --user or --no-login.")
    if username is not None and (not isinstance(username, str) or not username.strip()):
        raise ValueError("IG_USER must be a nonempty string or None.")

    if no_whitelist:
        users = None
    elif whitelist is not None:
        users = whitelist
    elif secrets is not None and hasattr(secrets, "WHITELIST"):
        users = secrets.WHITELIST
    else:
        raise ValueError("Set WHITELIST in secrets.py or use --uid or --no-whitelist.")
    if users is not None and (
        not isinstance(users, (set, frozenset, list, tuple))
        or any(type(user) is not int or user <= 0 for user in users)
    ):
        raise ValueError("WHITELIST must be a collection of positive user IDs or None.")
    request_interval = getattr(secrets, "INSTAGRAM_REQUEST_INTERVAL", 10.0)
    if (
        type(request_interval) not in (int, float)
        or not math.isfinite(request_interval)
        or request_interval < 0
    ):
        raise ValueError(
            "INSTAGRAM_REQUEST_INTERVAL must be finite nonnegative seconds."
        )
    cooldown = getattr(secrets, "INSTAGRAM_COOLDOWN", 300.0)
    if (
        type(cooldown) not in (int, float)
        or not math.isfinite(cooldown)
        or cooldown < 0
    ):
        raise ValueError("INSTAGRAM_COOLDOWN must be finite nonnegative seconds.")
    cache_path = getattr(secrets, "CACHE_PATH", "igtgbot-cache.sqlite3")
    metadata_ttl = getattr(secrets, "METADATA_TTL", 600)
    # Legacy archiving had no expiry; only an explicit setting may change that.
    default_retention = (
        None if getattr(secrets, "CACHE_MEDIA", False) is True else 604800
    )
    media_retention = getattr(secrets, "MEDIA_RETENTION", default_retention)
    media_dir = getattr(secrets, "MEDIA_DIR", "igtgbot-media")
    if not isinstance(cache_path, str) or not cache_path.strip():
        raise ValueError("CACHE_PATH must be a nonempty path string.")
    if type(metadata_ttl) is not int or metadata_ttl < 0:
        raise ValueError("METADATA_TTL must be a nonnegative number of seconds.")
    if media_retention is not None and (
        type(media_retention) is not int or media_retention < 0
    ):
        raise ValueError("MEDIA_RETENTION must be nonnegative seconds or None.")
    if not isinstance(media_dir, str) or not media_dir.strip():
        raise ValueError("MEDIA_DIR must be a nonempty path string.")
    return BotConfig(
        token=resolved_token,
        ig_user=username,
        whitelist=set(users) if users is not None else None,
        cache_path=cache_path,
        metadata_ttl=metadata_ttl,
        media_retention=media_retention,
        media_dir=media_dir,
        instagram_request_interval=request_interval,
        instagram_cooldown=cooldown,
    )
