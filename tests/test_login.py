import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from instagrapi import Client
from instagrapi.exceptions import (
    BadPassword,
    ChallengeRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)

from igtgbot.login import login_user


class LoginTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "session.json"
        self.enterContext(patch("igtgbot.login.Path", return_value=self.path))
        self.client = Client()
        self.account = self.enterContext(patch.object(self.client, "account_info"))
        self.account.return_value = SimpleNamespace(username="example")
        self.login = self.enterContext(patch.object(self.client, "login"))
        self.login.side_effect = self.successful_login
        self.password = self.enterContext(
            patch("igtgbot.login.getpass", return_value="private-password")
        )
        self.code = self.enterContext(patch("builtins.input", return_value=" 123456 "))
        self.uuids = self.client.get_settings()["uuids"]

    def successful_login(self, *args, **kwargs):
        self.assertEqual(self.client.authorization_data, {})
        self.assertIsNone(self.client.user_id)
        self.assertNotIn("Authorization", self.client.private.headers)
        self.assertEqual(self.client.get_settings()["uuids"], self.uuids)
        self.client.authorization_data = {
            "ds_user_id": "123",
            "sessionid": "new-session",
        }
        return True

    def save_session(self):
        settings = self.client.get_settings()
        settings["authorization_data"] = {
            "ds_user_id": "123",
            "sessionid": "old-session",
        }
        settings["cookies"] = {"ds_user_id": "123", "sessionid": "old-session"}
        self.path.write_text(json.dumps(settings))
        return self.path.read_text()

    def assert_credential_login(self):
        self.password.assert_called_once()
        self.code.assert_called_once_with("Auth code, if applicable: ")
        self.login.assert_called_once_with(
            "example", "private-password", verification_code="123456", relogin=True
        )
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["authorization_data"]["sessionid"], "new-session")
        self.assertEqual(saved["uuids"], self.uuids)
        self.assertNotIn("private-password", self.path.read_text())

    def test_valid_session_needs_no_password_or_login(self):
        self.save_session()
        self.account.return_value = SimpleNamespace(username="Example")
        login_user(self.client, "example")
        self.account.assert_called_once_with()
        self.login.assert_not_called()
        self.password.assert_not_called()
        self.code.assert_not_called()
        self.assertEqual(self.client.username, "example")
        self.assertEqual(
            json.loads(self.path.read_text())["authorization_data"]["sessionid"],
            "old-session",
        )

    def test_missing_session_uses_hidden_password_input(self):
        login_user(self.client, "example")
        self.account.assert_not_called()
        self.assert_credential_login()

    def test_expired_session_is_cleared_before_single_credential_login(self):
        self.save_session()
        self.account.side_effect = LoginRequired("expired")
        login_user(self.client, "example")
        self.account.assert_called_once_with()
        self.assert_credential_login()

    def test_session_for_other_account_is_not_reused(self):
        self.save_session()
        self.account.return_value = SimpleNamespace(username="other-account")
        with self.assertLogs("igtgbot.login", level="WARNING"):
            login_user(self.client, "example")
        self.assert_credential_login()

    def test_malformed_session_can_be_replaced_after_success(self):
        self.path.write_text("{invalid json")
        with self.assertLogs("igtgbot.login", level="WARNING"):
            login_user(self.client, "example")
        self.account.assert_not_called()
        self.assert_credential_login()

    def test_session_validation_errors_do_not_trigger_password_login(self):
        for error in [
            ChallengeRequired("challenge"),
            PleaseWaitFewMinutes("rate limit"),
            ConnectionError("offline"),
        ]:
            with self.subTest(error=type(error).__name__):
                original = self.save_session()
                self.account.side_effect = error
                with self.assertRaises(type(error)) as raised:
                    login_user(self.client, "example")
                self.assertIs(raised.exception, error)
                self.password.assert_not_called()
                self.code.assert_not_called()
                self.login.assert_not_called()
                self.assertEqual(self.path.read_text(), original)

    def test_failed_credential_login_preserves_session_and_exception(self):
        original = self.save_session()
        self.account.side_effect = LoginRequired("expired")
        failure = BadPassword("incorrect password")
        self.login.side_effect = failure
        with self.assertRaises(BadPassword) as raised:
            login_user(self.client, "example")
        self.assertIs(raised.exception, failure)
        self.login.assert_called_once()
        self.assertEqual(self.path.read_text(), original)

    def test_false_login_result_is_not_saved_as_success(self):
        self.login.side_effect = None
        self.login.return_value = False
        with self.assertRaisesRegex(RuntimeError, "login was unsuccessful"):
            login_user(self.client, "example")
        self.login.assert_called_once()
        self.assertFalse(self.path.exists())

    def test_empty_password_does_not_attempt_login(self):
        self.password.return_value = ""
        with self.assertRaisesRegex(ValueError, "password must not be empty"):
            login_user(self.client, "example")
        self.code.assert_not_called()
        self.login.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_password_and_auth_code_are_not_logged(self):
        self.save_session()
        self.account.side_effect = LoginRequired("expired")
        with self.assertLogs("igtgbot.login", level="INFO") as logs:
            login_user(self.client, "example")
        output = "\n".join(logs.output)
        self.assertNotIn("private-password", output)
        self.assertNotIn("123456", output)
