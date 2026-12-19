import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[2] / "docker/youtube_session_store.py"
spec = importlib.util.spec_from_file_location("youtube_session_store_test", source)
store = importlib.util.module_from_spec(spec)
spec.loader.exec_module(store)


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "cookies.json"
        self.contents = json.dumps({"youtube": ["SID=test-session"]})
        self.path.write_text(self.contents)
        self.records = {}
        self.legacy_records = {}
        def collection_for(store):
            def delete_many(query):
                ids = (query or {}).get("_id")
                if isinstance(ids, dict) and isinstance(ids.get("$in"), list):
                    for key in list(store):
                        if key in ids["$in"]:
                            store.pop(key, None)
                else:
                    store.clear()
            return SimpleNamespace(
                find_one=lambda query: store.get(query["_id"]),
                replace_one=lambda query, value, upsert: store.update({query["_id"]: value}),
                delete_one=lambda query: store.pop(query.get("_id"), None),
                delete_many=delete_many,
            )
        user_collection = collection_for(self.records)
        legacy_collection = collection_for(self.legacy_records)
        class Client:
            def __init__(client, *args, **kwargs):
                client._databases = {
                    "midvox": SimpleNamespace(owner_login_sessions=legacy_collection),
                    "midvox_users": SimpleNamespace(owner_login_sessions=user_collection),
                }
            def __getitem__(client, name):
                return client._databases[name]
            def __enter__(client):
                return client
            def __exit__(client, *args):
                pass
        real_import = __import__
        def import_dependency(name, *args, **kwargs):
            if name == "pymongo":
                return SimpleNamespace(MongoClient=Client)
            return real_import(name, *args, **kwargs)
        self.module = patch("builtins.__import__", side_effect=import_dependency)
        self.module.start()
        self.addCleanup(self.module.stop)
        self.env = patch.dict(os.environ, {"MONGO_URI": "test", "NEXTAUTH_SECRET": "test-encryption-secret",
            "OWNER_IDS": "1410320300129652932", "DISCORD_CLIENT_ID": "old-bot", "COOKIE_PATH": str(self.path),
            "MONGO_DB_NAME": "midvox", "USER_DB_NAME": "midvox_users", "SYSTEM_DB_NAME": "midvox"})
        self.env.start()
        self.addCleanup(self.env.stop)
        # Restore validates the credential over the network. Keep the suite
        # deterministic: a valid-looking 200 for every provider unless a test
        # overrides _fetch to exercise a specific rejection.
        self.fetch = patch.object(
            store,
            "_fetch",
            return_value=(
                200,
                "https://www.youtube.com/account",
                b'{"user": {}}',
            ),
        )
        self.fetch.start()
        self.addCleanup(self.fetch.stop)

    def test_session_survives_host_and_bot_change_and_stays_encrypted(self):
        self.assertTrue(store.transfer())
        record = self.records["youtube:owner:1410320300129652932"]
        self.assertNotIn("test-session", record["encrypted"])
        self.assertNotIn("expires_at", record)
        self.path.unlink()
        with patch.dict(os.environ, {"DISCORD_CLIENT_ID": "new-bot", "RAILWAY_PUBLIC_DOMAIN": "new-host.example"}):
            self.assertTrue(store.transfer(restore=True))
        self.assertEqual(self.path.read_text(), self.contents)

    def test_old_application_backup_is_migrated_without_deleting_it(self):
        with patch.dict(os.environ, {"OWNER_IDS": ""}):
            self.assertTrue(store.transfer())
        self.path.unlink()
        self.assertTrue(store.transfer(restore=True))
        self.assertIn("youtube:old-bot", self.records)
        self.assertIn("youtube:owner:1410320300129652932", self.records)
        self.assertEqual(self.path.read_text(), self.contents)

    def test_wrong_encryption_secret_does_not_overwrite_local_session(self):
        self.assertTrue(store.transfer())
        with patch.dict(os.environ, {"NEXTAUTH_SECRET": "different-secret"}):
            with self.assertRaises(Exception):
                store.transfer(restore=True)
        self.assertEqual(self.path.read_text(), self.contents)

    def test_discord_selected_account_is_encrypted_and_portable(self):
        contents = json.dumps({"token": "private-discord-session", "id": "123", "login_method": "browser-v2"})
        self.path.write_text(contents)
        with patch.object(store, "Path", return_value=self.path):
            self.assertTrue(store.transfer(kind="discord"))
            record = self.records["discord:owner:1410320300129652932"]
            self.assertNotIn("private-discord-session", record["encrypted"])
            self.path.unlink()
            with patch.dict(os.environ, {"DISCORD_CLIENT_ID": "new-application"}):
                self.assertTrue(store.transfer(restore=True, kind="discord"))
        self.assertEqual(self.path.read_text(), contents)

    def test_instagram_restore_does_not_overwrite_a_newer_youtube_login(self):
        self.path.write_text(json.dumps({
            "youtube": ["SID=youtube-before"],
            "instagram": ["sessionid=instagram-backup"],
        }))
        self.assertTrue(store.transfer(kind="instagram"))
        self.path.write_text(json.dumps({
            "youtube": ["SID=youtube-after"],
            "instagram": ["sessionid=instagram-old"],
        }))
        self.assertTrue(store.transfer(restore=True, kind="instagram"))
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["youtube"], ["SID=youtube-after"])
        self.assertEqual(saved["instagram"], ["sessionid=instagram-backup"])

    def test_clear_removes_only_that_services_local_and_backed_up_session(self):
        self.path.write_text(json.dumps({
            "youtube": ["SID=youtube-session"],
            "instagram": ["sessionid=instagram-session"],
        }))
        with patch.dict(os.environ, {"OWNER_IDS": ""}):
            self.assertTrue(store.transfer(kind="youtube"))
        self.assertIn("youtube:old-bot", self.records)

        self.assertTrue(store.clear("youtube"))

        saved = json.loads(self.path.read_text())
        self.assertNotIn("youtube", saved)
        self.assertEqual(saved["instagram"], ["sessionid=instagram-session"])
        self.assertNotIn("youtube:old-bot", self.records)
        self.assertNotIn("youtube:owner:1410320300129652932", self.records)

    def test_clear_discord_removes_local_file_and_both_backup_identities(self):
        contents = json.dumps({"token": "private-discord-session", "id": "123", "login_method": "browser-v2"})
        self.path.write_text(contents)
        with patch.object(store, "Path", return_value=self.path):
            self.assertTrue(store.transfer(kind="discord"))
            self.assertTrue(self.path.exists())
            self.assertTrue(store.clear("discord"))
        self.assertFalse(self.path.exists())
        self.assertNotIn("discord:owner:1410320300129652932", self.records)

    def test_youtube_restore_keeps_the_instagram_session(self):
        self.path.write_text(json.dumps({
            "youtube": ["SID=youtube-backup"],
            "instagram": ["sessionid=instagram-before"],
        }))
        self.assertTrue(store.transfer(kind="youtube"))
        self.path.write_text(json.dumps({
            "youtube": ["SID=youtube-old"],
            "instagram": ["sessionid=instagram-after"],
        }))
        self.assertTrue(store.transfer(restore=True, kind="youtube"))
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["youtube"], ["SID=youtube-backup"])
        self.assertEqual(saved["instagram"], ["sessionid=instagram-after"])

    def test_discord_restore_only_rejects_401(self):
        saved = {"token": "private-discord-session"}
        with patch.object(store, "_fetch", return_value=(401, "", b"")):
            self.assertFalse(store._usable_saved_login("discord", saved))
        for status in (0, 200, 403, 429, 500):
            with patch.object(store, "_fetch", return_value=(status, "", b"")):
                self.assertTrue(
                    store._usable_saved_login("discord", saved), status
                )

    def test_youtube_restore_keeps_login_unless_redirected_to_google(self):
        saved = {"youtube": ["SID=test-session"]}
        for final_url, body in (
            ("https://www.youtube.com/account", b"consent"),
            ("https://www.youtube.com/account", b""),
            ("https://www.youtube.com/account", b"Sign in"),
        ):
            with patch.object(store, "_fetch", return_value=(200, final_url, body)):
                self.assertTrue(store._usable_saved_login("youtube", saved))
        with patch.object(
            store,
            "_fetch",
            return_value=(302, "https://accounts.google.com/ServiceLogin", b""),
        ):
            self.assertFalse(store._usable_saved_login("youtube", saved))

    def test_instagram_restore_rejects_only_definitive_signed_out(self):
        saved = {"instagram": ["sessionid=test-session"]}
        with patch.object(store, "_fetch", return_value=(401, "", b"")):
            self.assertFalse(store._usable_saved_login("instagram", saved))
        with patch.object(store, "_fetch", return_value=(200, "", b"{}")):
            self.assertFalse(store._usable_saved_login("instagram", saved))
        with patch.object(store, "_fetch", return_value=(200, "", b'{"user": {}}')):
            self.assertTrue(store._usable_saved_login("instagram", saved))
        for status in (0, 403, 429, 500):
            with patch.object(store, "_fetch", return_value=(status, "", b"")):
                self.assertTrue(
                    store._usable_saved_login("instagram", saved), status
                )
        with patch.object(
            store, "_fetch", return_value=(200, "", b'{"user": null, "status": "ok"}')
        ):
            self.assertFalse(store._usable_saved_login("instagram", saved))
        with patch.object(
            store, "_fetch", return_value=(200, "", b"<html>challenge</html>")
        ):
            self.assertTrue(store._usable_saved_login("instagram", saved))
        with patch.object(
            store, "_fetch", return_value=(200, "", b'{"message": "checkpoint", "status": "fail"}')
        ):
            self.assertTrue(store._usable_saved_login("instagram", saved))
