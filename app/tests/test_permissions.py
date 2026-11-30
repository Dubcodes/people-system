import unittest
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATABASE_URL", "sqlite://")


from fastapi import HTTPException
from services.auth_service import require_edit_pin, require_master_admin_pin


def no_setting(_key):
    return None


class PermissionHelpersTest(unittest.TestCase):
    def test_edit_pin_accepts_effective_edit_and_master_values(self):
        env = {
            "EDIT_PIN": "1111",
            "ADMIN_PIN": "2222",
            "MASTER_ADMIN_PIN": "9999",
        }
        with patch("services.auth_service.get_setting_value_safe", side_effect=no_setting), patch.dict("os.environ", env, clear=False):
            self.assertIsNone(require_edit_pin("1111"))
            self.assertIsNone(require_edit_pin("9999"))

    def test_edit_pin_rejects_unknown_value(self):
        env = {
            "EDIT_PIN": "1111",
            "ADMIN_PIN": "2222",
            "MASTER_ADMIN_PIN": "9999",
        }
        with patch("services.auth_service.get_setting_value_safe", side_effect=no_setting), patch.dict("os.environ", env, clear=False):
            with self.assertRaises(HTTPException) as context:
                require_edit_pin("0000")
        self.assertEqual(context.exception.status_code, 401)
        self.assertEqual(context.exception.detail, "Edit PIN required")

    def test_master_pin_accepts_only_master_value(self):
        env = {
            "EDIT_PIN": "1111",
            "ADMIN_PIN": "2222",
            "MASTER_ADMIN_PIN": "9999",
        }
        with patch("services.auth_service.get_setting_value_safe", side_effect=no_setting), patch.dict("os.environ", env, clear=False):
            self.assertIsNone(require_master_admin_pin("9999"))
            with self.assertRaises(HTTPException) as context:
                require_master_admin_pin("1111")
        self.assertEqual(context.exception.status_code, 401)
        self.assertEqual(context.exception.detail, "Master PIN required")

    def test_database_edit_override_replaces_published_fallback_and_environment(self):
        overrides = {
            "edit_pin": "3333",
            "admin_pin": "2222",
            "master_admin_pin": "9999",
        }

        def setting(key):
            return overrides.get(key)

        with patch("services.auth_service.get_setting_value_safe", side_effect=setting), patch.dict("os.environ", {"EDIT_PIN": "1111"}, clear=False):
            self.assertIsNone(require_edit_pin("3333"))
            for stale_pin in ("1111", "4321"):
                with self.assertRaises(HTTPException):
                    require_edit_pin(stale_pin)

    def test_admin_override_is_the_effective_edit_credential_when_edit_is_unset(self):
        with patch("services.auth_service.get_setting_value_safe", side_effect=lambda key: "2222" if key == "admin_pin" else None), patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(require_edit_pin("2222"))
            with self.assertRaises(HTTPException):
                require_edit_pin("4321")

    def test_regional_database_override_is_preferred(self):
        overrides = {
            "edit_pin:northern": "4444",
            "master_admin_pin:northern": "8888",
            "edit_pin": "3333",
            "master_admin_pin": "9999",
        }

        def setting(key):
            return overrides.get(key)

        with patch("services.auth_service.get_setting_value_safe", side_effect=setting), patch.dict("os.environ", {"PEOPLE_DEFAULT_REGION": "Northern"}, clear=False):
            self.assertIsNone(require_edit_pin("4444"))
            self.assertIsNone(require_master_admin_pin("8888"))

    def test_default_fallbacks_only_work_without_any_override(self):
        with patch("services.auth_service.get_setting_value_safe", side_effect=no_setting), patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(require_edit_pin("4321"))
            self.assertIsNone(require_master_admin_pin("54321"))

    def test_master_override_replaces_published_fallback_but_still_allows_edit_access(self):
        with patch("services.auth_service.get_setting_value_safe", side_effect=lambda key: "8888" if key == "master_admin_pin" else None), patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(require_master_admin_pin("8888"))
            self.assertIsNone(require_edit_pin("8888"))
            with self.assertRaises(HTTPException):
                require_master_admin_pin("54321")


if __name__ == "__main__":
    unittest.main()
