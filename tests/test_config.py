import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from igtgbot.bot import main
from igtgbot.config import BotConfig, load_config, load_token


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        cwd = patch("igtgbot.config.Path.cwd", return_value=self.directory)
        cwd.start()
        self.addCleanup(cwd.stop)

    def test_reads_local_secrets_without_shadowing_standard_library(self):
        import secrets

        (self.directory / "secrets.py").write_text('TOKEN = "file-token"\n')
        self.assertEqual(load_token(), "file-token")
        self.assertTrue(callable(secrets.token_hex))

    def test_environment_overrides_argument_and_file(self):
        (self.directory / "secrets.py").write_text('TOKEN = "file-token"\n')
        os.environ["TOKEN"] = "environment-token"
        self.assertEqual(load_token("argument-token"), "environment-token")
        os.environ["TG_TOKEN"] = "legacy-token"
        self.assertEqual(load_token("argument-token"), "legacy-token")

    def test_argument_overrides_file(self):
        (self.directory / "secrets.py").write_text('TOKEN = "file-token"\n')
        self.assertEqual(load_token("argument-token"), "argument-token")

    def test_missing_or_invalid_token_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Missing Telegram token"):
            load_token()
        for value in ["None", "123", '"   "']:
            with self.subTest(value=value):
                (self.directory / "secrets.py").write_text(f"TOKEN = {value}\n")
                with self.assertRaisesRegex(ValueError, "Missing Telegram token"):
                    load_token()

    def test_cli_uses_file_and_does_not_log_token(self):
        (self.directory / "secrets.py").write_text('TOKEN = "private-test-token"\n')
        arguments = ["igtgbot", "--no-login", "--uid", "123", "--no-rich"]
        with (
            patch("sys.argv", arguments),
            patch("igtgbot.bot.bot") as run,
            self.assertLogs(level="INFO") as logs,
        ):
            main()
        run.assert_called_once_with(BotConfig("private-test-token", None, {123}))
        self.assertNotIn("private-test-token", "\n".join(logs.output))

    def test_help_does_not_execute_secrets(self):
        (self.directory / "secrets.py").write_text('raise RuntimeError("executed")\n')
        with patch("sys.argv", ["igtgbot", "--help"]), patch("sys.stdout"):
            with self.assertRaises(SystemExit) as exit:
                main()
        self.assertEqual(exit.exception.code, 0)

    def test_cli_runs_with_only_secrets_settings(self):
        (self.directory / "secrets.py").write_text(
            'TOKEN = "file-token"\nIG_USER = "example"\nWHITELIST = {123, 456}\n'
        )
        with (
            patch("sys.argv", ["igtgbot", "--no-rich"]),
            patch("igtgbot.bot.bot") as run,
        ):
            main()
        run.assert_called_once_with(BotConfig("file-token", "example", {123, 456}))

    def test_cli_overrides_username_and_whitelist(self):
        (self.directory / "secrets.py").write_text(
            'TOKEN = "file-token"\nIG_USER = "example"\nWHITELIST = {123}\n'
        )
        arguments = ["igtgbot", "--user", "other", "--uid", "456", "--uid", "789"]
        with patch("sys.argv", arguments), patch("igtgbot.bot.bot") as run:
            main()
        run.assert_called_once_with(BotConfig("file-token", "other", {456, 789}))
        config = load_config(no_login=True, no_whitelist=True)
        self.assertIsNone(config.ig_user)
        self.assertIsNone(config.whitelist)

    def test_missing_settings_require_explicit_options(self):
        (self.directory / "secrets.py").write_text('TOKEN = "file-token"\n')
        with self.assertRaisesRegex(ValueError, "IG_USER"):
            load_config()
        with self.assertRaisesRegex(ValueError, "WHITELIST"):
            load_config(no_login=True)

    def test_none_and_empty_whitelist_are_distinct(self):
        for value, expected in [
            ("None", None),
            ("set()", set()),
            ("[123, 123]", {123}),
        ]:
            with self.subTest(value=value):
                (self.directory / "secrets.py").write_text(
                    f'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {value}\n'
                )
                config = load_config()
                self.assertIsNone(config.ig_user)
                self.assertEqual(config.whitelist, expected)

    def test_invalid_settings_are_rejected(self):
        for setting in [
            "IG_USER = 123",
            'IG_USER = " "',
            'WHITELIST = "123"',
            "WHITELIST = {True}",
            "WHITELIST = {-1}",
            'WHITELIST = ["123"]',
        ]:
            with self.subTest(setting=setting):
                (self.directory / "secrets.py").write_text(
                    'TOKEN = "file-token"\nIG_USER = "example"\nWHITELIST = {123}\n'
                    + setting
                    + "\n"
                )
                with self.assertRaises(ValueError):
                    load_config()

    def test_cli_opt_out_flags_override_file(self):
        (self.directory / "secrets.py").write_text(
            'TOKEN = "file-token"\nIG_USER = "example"\nWHITELIST = {123}\n'
        )
        with (
            patch("sys.argv", ["igtgbot", "--no-login", "--no-whitelist"]),
            patch("igtgbot.bot.bot") as run,
        ):
            main()
        run.assert_called_once_with(BotConfig("file-token", None, None))

    def test_syntax_error_does_not_expose_secret(self):
        (self.directory / "secrets.py").write_text('TOKEN = "private-test-token\n')
        with (
            patch("sys.argv", ["igtgbot"]),
            patch("sys.stderr") as stderr,
            patch("igtgbot.bot.bot") as run,
        ):
            with self.assertRaises(SystemExit) as exit:
                main()
        self.assertEqual(exit.exception.code, 2)
        run.assert_not_called()
        output = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("Invalid Python syntax in secrets.py at line 1", output)
        self.assertNotIn("private-test-token", output)

    def test_cache_settings_are_configurable(self):
        (self.directory / "secrets.py").write_text(
            'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {123}\n'
            'CACHE_PATH = "data/cache.sqlite3"\nMETADATA_TTL = 120\n'
            'MEDIA_RETENTION = 120\nMEDIA_DIR = "data/media"\n'
        )
        config = load_config()
        self.assertEqual(config.cache_path, "data/cache.sqlite3")
        self.assertEqual(config.metadata_ttl, 120)
        self.assertEqual(config.media_retention, 120)
        self.assertEqual(config.media_dir, "data/media")

    def test_invalid_cache_settings_are_rejected(self):
        for setting in [
            "METADATA_TTL = -1",
            "METADATA_TTL = True",
            'MEDIA_RETENTION = "forever"',
            'CACHE_PATH = ""',
            "MEDIA_DIR = None",
        ]:
            with self.subTest(setting=setting):
                (self.directory / "secrets.py").write_text(
                    'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {123}\n'
                    + setting
                    + "\n"
                )
                with self.assertRaises(ValueError):
                    load_config()

    def test_retention_accepts_zero_duration_and_forever(self):
        for value, expected in [("0", 0), ("60", 60), ("None", None)]:
            with self.subTest(value=value):
                (self.directory / "secrets.py").write_text(
                    'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {123}\n'
                    f"MEDIA_RETENTION = {value}\n"
                )
                self.assertEqual(load_config().media_retention, expected)
        for value in ["-1", "True"]:
            (self.directory / "secrets.py").write_text(
                'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {123}\n'
                f"MEDIA_RETENTION = {value}\n"
            )
            with self.assertRaises(ValueError):
                load_config()

    def test_legacy_archive_retention_is_preserved_unless_explicitly_overridden(self):
        for settings, expected in [
            ("CACHE_MEDIA = True\n", None),
            ("CACHE_MEDIA = False\n", 604800),
            ("", 604800),
            ("CACHE_MEDIA = True\nMEDIA_RETENTION = 60\n", 60),
            ("CACHE_MEDIA = True\nMEDIA_RETENTION = 0\n", 0),
            ("CACHE_MEDIA = True\nMEDIA_RETENTION = None\n", None),
        ]:
            with self.subTest(settings=settings):
                (self.directory / "secrets.py").write_text(
                    'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {123}\n'
                    + settings
                )
                self.assertEqual(load_config().media_retention, expected)

    def test_instagram_request_interval(self):
        self.enterContext(patch("sys.dont_write_bytecode", True))
        base = 'TOKEN = "file-token"\nIG_USER = None\nWHITELIST = {123}\n'
        path = self.directory / "secrets.py"
        path.write_text(base)
        self.assertEqual(load_config().instagram_request_interval, 10.0)
        for value in ["0", "2", "0.25"]:
            with self.subTest(value=value):
                path.write_text(base + f"INSTAGRAM_REQUEST_INTERVAL = {value}\n")
                self.assertEqual(load_config().instagram_request_interval, float(value))
        for value in ["-1", "True", '"2"', "None", 'float("nan")', 'float("inf")']:
            with self.subTest(value=value):
                path.write_text(base + f"INSTAGRAM_REQUEST_INTERVAL = {value}\n")
                with self.assertRaisesRegex(ValueError, "INSTAGRAM_REQUEST_INTERVAL"):
                    load_config()

    def test_cooldown_configuration(self):
        self.enterContext(patch("sys.dont_write_bytecode", True))
        base = 'TOKEN = "token"\nIG_USER = None\nWHITELIST = None\n'
        path = self.directory / "secrets.py"
        path.write_text(base)
        self.assertEqual(load_config().instagram_cooldown, 300)
        for value in ["0", "30.5"]:
            path.write_text(base + f"INSTAGRAM_COOLDOWN = {value}\n")
            self.assertEqual(load_config().instagram_cooldown, float(value))
        for value in ["-1", "True", 'float("nan")', 'float("inf")', '"300"']:
            path.write_text(base + f"INSTAGRAM_COOLDOWN = {value}\n")
            with self.assertRaisesRegex(ValueError, "INSTAGRAM_COOLDOWN"):
                load_config()
