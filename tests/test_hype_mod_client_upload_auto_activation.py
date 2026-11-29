"""HYPE Client uploads enter the signed Bootstrap catalog without a second click.

The legacy offline-signed client updater and restricted role-gated mods stay
separate. All tests use fake storage and an ephemeral Ed25519 key.
"""
import base64
import hashlib
import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding, PrivateFormat, PublicFormat, NoEncryption,
)
from flask import Blueprint, Flask

from modules import hype_signed_release as signed
from modules.hype_auto_signed_catalogue import (
    latest_uploaded_mods, signed_catalog_for_uploaded_mods, verify_auto_catalogue,
)
from modules.hype_mod_staging import TABLE, register_mod_release_routes


def make_jar(mod_id="hypeclient", version="1.0", updater=True, marker="A", minecraft="1.21.1"):
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("fabric.mod.json", json.dumps({
            "id": mod_id, "version": version,
            "depends": {"minecraft": minecraft},
        }))
        archive.writestr("br/example/Main.class", bytes.fromhex("CAFEBABE") + marker.encode() * 1400)
        if updater:
            archive.writestr(
                "br/clanhype/client/update/HypeAutoUpdateClient.class",
                bytes.fromhex("CAFEBABE") + b"example updater",
            )
    return data.getvalue()


class Storage:
    def __init__(self):
        self.blobs = {}
        self.deleted = []

    def get_bucket(self, _bucket):
        return {"public": False}

    def from_(self, _bucket):
        return self

    def upload(self, path, file, file_options):
        assert path not in self.blobs
        self.blobs[path] = file

    def download(self, path):
        return self.blobs[path]

    def remove(self, paths):
        self.deleted.extend(paths)
        for path in paths:
            self.blobs.pop(path, None)


class Query:
    def __init__(self, db):
        self.db = db
        self.filters = []
        self.order_desc = False
        self.count = None
        self.insert_data = None
        self.update_data = None
        self.deleting = False

    def select(self, *_fields):
        return self

    def order(self, field, desc=False):
        self.order_field = field
        self.order_desc = desc
        return self

    def limit(self, number):
        self.count = number
        return self

    def eq(self, name, value):
        self.filters.append((name, value))
        return self

    def insert(self, record):
        self.insert_data = record
        return self

    def update(self, values):
        self.update_data = values
        return self

    def delete(self):
        self.deleting = True
        return self

    def execute(self):
        if self.insert_data is not None:
            new = dict(self.insert_data)
            new["id"] = self.db.next_id
            self.db.next_id += 1
            new["created_at"] = (
                datetime(2026, 11, 29, tzinfo=timezone.utc)
                + timedelta(seconds=new["id"])
            ).isoformat()
            self.db.rows.append(new)
            return SimpleNamespace(data=[dict(new)])
        selected = [row for row in self.db.rows
                    if all(row.get(k) == v for k, v in self.filters)]
        field = getattr(self, "order_field", None)
        if field:
            selected.sort(key=lambda row: row.get(field, ""), reverse=self.order_desc)
        if self.count is not None:
            selected = selected[:self.count]
        if self.update_data is not None:
            for row in selected:
                row.update(self.update_data)
        result = [dict(row) for row in selected]
        if self.deleting:
            for row in selected:
                self.db.rows.remove(row)
        return SimpleNamespace(data=result)


class DB:
    def __init__(self):
        self.rows = []
        self.next_id = 1
        self.storage = Storage()

    def table(self, name):
        assert name == TABLE, name
        return Query(self)


class AutomaticHypeClientUploadTests(unittest.TestCase):
    def setUp(self):
        key = Ed25519PrivateKey.generate()
        private_pem = key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
        )
        public_der = key.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo
        )
        env = patch.dict(os.environ, {
            "HYPE_MOD_STAGING_ENABLED": "1",
            "HYPE_AUTO_SIMPLE_PUBLISH_ENABLED": "1",
            "HYPE_AUTO_SIGNED_CATALOG_ENABLED": "1",
            "HYPE_AUTO_SIGNED_DOWNLOADS_ENABLED": "1",
            "HYPE_AUTO_REQUIRE_APPROVED_CANDIDATE": "0",
            "HYPE_AUTO_SIGNING_PRIVATE_KEY_PEM_B64":
                base64.b64encode(private_pem).decode("ascii"),
            "HYPE_PRIVATE_MOD_ROLLOUT_SCOPE": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        key_patch = patch.object(
            signed, "PUBLIC_KEY_DER_B64",
            base64.b64encode(public_der).decode("ascii"),
        )
        key_patch.start()
        self.addCleanup(key_patch.stop)

        self.db = DB()
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="test")
        bp = Blueprint("hype_mod_admin", __name__)
        register_mod_release_routes(bp, lambda: True, None, self.db)
        app.register_blueprint(bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["usuario_email"] = "owner@example.test"

    def upload(self, raw, filename="hypeclient.jar"):
        return self.client.post(
            "/admin/modulos/releases/upload",
            data={"jar": (io.BytesIO(raw), filename)},
            content_type="multipart/form-data",
            headers={"X-HYPE-BATCH": "1"},
        ).get_json()

    def active_client(self):
        mods = verify_auto_catalogue(signed_catalog_for_uploaded_mods(self.db))["mods"]
        return next((m for m in mods if m["id"] == "hypeclient"), None)

    def test_client_activates_on_upload_and_new_one_replaces_it(self):
        original = make_jar(marker="A")
        first = self.upload(original)
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["auto_published"])
        self.assertEqual(self.active_client()["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(self.db.rows[0]["meta"]["bootstrap_publication"]["source"], "original")

        new = make_jar(version="1.1", marker="B")
        second = self.upload(new)
        self.assertTrue(second["ok"], second)
        self.assertTrue(second["auto_published"])
        self.assertEqual(self.active_client()["sha256"], hashlib.sha256(new).hexdigest())
        self.assertEqual(len(self.db.rows), 2)
        self.assertEqual(self.db.storage.deleted, [])

    def test_existing_same_jar_can_be_reactivated_without_duplicate(self):
        raw = make_jar()
        first = self.upload(raw)
        self.assertTrue(first["ok"], first)
        self.assertEqual(len(self.db.rows), 1)
        same = self.upload(raw)
        self.assertTrue(same["ok"], same)
        self.assertTrue(same["duplicate"])
        self.assertTrue(same["auto_published"])
        self.assertEqual(len(self.db.rows), 1)
        self.assertEqual(self.active_client()["sha256"], hashlib.sha256(raw).hexdigest())

    def test_client_without_auto_updater_is_rejected_before_saving(self):
        result = self.upload(make_jar(updater=False))
        self.assertFalse(result["ok"])
        self.assertEqual(self.db.rows, [])
        self.assertEqual(self.db.storage.blobs, {})

    def test_incompatible_minecraft_is_rejected(self):
        result = self.upload(make_jar(minecraft="1.20.1"))
        self.assertFalse(result["ok"])
        self.assertEqual(self.db.rows, [])

    def test_restricted_mod_is_never_auto_published(self):
        raw = make_jar(mod_id="hype_pokedex", updater=False)
        result = self.upload(raw, "pokedex.jar")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["auto_published"])
        self.assertNotIn("bootstrap_publication", self.db.rows[0]["meta"])
        self.assertNotIn("hype_pokedex", [m["id"] for m in verify_auto_catalogue(
            signed_catalog_for_uploaded_mods(self.db))["mods"]])

    def test_client_auto_activation_does_not_require_other_mods_manual_toggle(self):
        with patch.dict(os.environ, {"HYPE_AUTO_SIMPLE_PUBLISH_ENABLED": "0"}):
            result = self.upload(make_jar())
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["auto_published"])
            self.assertIsNotNone(self.active_client())

    def test_approved_candidate_only_mode_never_publishes_unapproved_upload(self):
        with patch.dict(os.environ, {"HYPE_AUTO_REQUIRE_APPROVED_CANDIDATE": "1"}):
            result = self.upload(make_jar())
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["auto_published"])
        self.assertNotIn("bootstrap_publication", self.db.rows[0]["meta"])

    def test_disabled_distribution_keeps_client_private(self):
        with patch.dict(os.environ, {
            "HYPE_AUTO_SIGNED_CATALOG_ENABLED": "0",
            "HYPE_AUTO_SIGNED_DOWNLOADS_ENABLED": "0",
        }):
            result = self.upload(make_jar())
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["auto_published"])
        self.assertNotIn("bootstrap_publication", self.db.rows[0]["meta"])

    def test_failed_post_insert_signature_check_rolls_back_without_orphan(self):
        old = make_jar()
        self.assertTrue(self.upload(old)["auto_published"])
        paths = set(self.db.storage.blobs)
        with patch(
            "modules.hype_auto_signed_catalogue.verify_auto_catalogue",
            side_effect=RuntimeError("simulated signed-catalogue error"),
        ):
            result = self.upload(make_jar(version="2.0", marker="D"))
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["auto_published"])
        self.assertEqual(len(self.db.rows), 1)
        self.assertEqual(set(self.db.storage.blobs), paths)
        self.assertEqual(self.active_client()["sha256"], hashlib.sha256(old).hexdigest())

    def test_missing_key_rejects_client_and_preserves_current_binary(self):
        old = make_jar()
        self.assertTrue(self.upload(old)["auto_published"])
        with patch.dict(os.environ, {"HYPE_AUTO_SIGNING_PRIVATE_KEY_PEM_B64": ""}):
            result = self.upload(make_jar(version="2.0", marker="C"))
        self.assertFalse(result["ok"])
        self.assertEqual(self.active_client()["sha256"], hashlib.sha256(old).hexdigest())
        self.assertEqual(len(self.db.rows), 1)


if __name__ == "__main__":
    unittest.main()
