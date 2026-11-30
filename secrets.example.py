"""Copy this file to secrets.py and fill in your settings."""

TOKEN = "your-telegram-bot-token"
IG_USER = "your-instagram-username"  # None to run without Instagram login.

# Telegram user IDs. None allows everyone; an empty set allows nobody.
WHITELIST = {123456789}

INSTAGRAM_REQUEST_INTERVAL = 10.0  # Seconds between lookups; 0 disables.
INSTAGRAM_COOLDOWN = 300.0  # Seconds to pause lookups after throttling; 0 disables.

# Persistent caches, relative to the directory you launch the bot from.
CACHE_PATH = "igtgbot-cache.sqlite3"
METADATA_TTL = 600  # Seconds before refreshing metadata; 0 refreshes every request.
MEDIA_RETENTION = (
    7 * 24 * 60 * 60
)  # Seconds; 0 keeps no local copies, None keeps forever.
MEDIA_DIR = "igtgbot-media"
