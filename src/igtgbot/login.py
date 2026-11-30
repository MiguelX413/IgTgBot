import logging
from getpass import getpass
from json import JSONDecodeError
from pathlib import Path

from instagrapi import Client
from instagrapi.exceptions import LoginRequired

logger = logging.getLogger(__name__)


def login_user(cl: Client, username: str) -> None:
    """Reuse a valid session or prompt once for Instagram credentials."""
    settings_path = Path("session.json")
    try:
        session = cl.load_settings(settings_path)
    except FileNotFoundError:
        session = None
    except JSONDecodeError, UnicodeDecodeError:
        logger.warning("Could not read session.json; logging in with credentials")
        session = None

    if session:
        try:
            account = cl.account_info()
        except LoginRequired:
            logger.info("Instagram session expired; logging in with credentials")
        else:
            if account.username.casefold() == username.strip().casefold():
                cl.username = username
                cl.dump_settings(settings_path)
                return
            logger.warning("Saved Instagram session belongs to a different account")

    # Discard stale authentication but keep this device's identifiers.
    uuids = cl.get_settings().get("uuids")
    cl.set_settings({})
    if uuids:
        cl.set_uuids(uuids)

    password = getpass(f"Password for Instagram account {username}: ")
    if not password:
        raise ValueError("Instagram password must not be empty.")
    verification_code = input("Auth code, if applicable: ").strip()
    if not cl.login(
        username, password, verification_code=verification_code, relogin=True
    ):
        raise RuntimeError("Instagram login was unsuccessful.")
    cl.dump_settings(settings_path)
