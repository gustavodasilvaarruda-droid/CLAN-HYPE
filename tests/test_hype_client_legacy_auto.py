"""End-to-end tests for the installed Client's *legacy* update contract.

No production key is embedded here. Generated test keys replace only the test
pin; the release route has to sign and serve a different SHA on every upload.
"""
import base64
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding, PrivateFormat, PublicFormat, NoEncryption,
)
from flask import Blueprint, Flask

from modules import hype_client_legacy_auto as legacy
from modules.hype_mod_staging import register_mod_release_routes
from modules.hype_updates import hype_updates_bp
from tests.test_hype_mod_client_upload_auto_activation import DB, make_jar


class LegacyClientAutoTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        pem = self.key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption(),
        )
        public = self.key.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo,
        )
        self.pinned = patch.object(
            legacy, "CLIENT_UPDATER_PUBLIC_DER_B64",
            base64.b64encode(public).decode("ascii"),
        )
        self.pinned.start()
        self.addCleanup(self.pinned.stop)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.secret = base64.b64encode(pem).decode("ascii")
        self.env = patch.dict(os.environ, {
            "HYPE_MOD_STAGING_ENABLED": "1",
            "HYPE_CLIENT_LEGACY_AUTO_ENABLED": "1",
            "HYPE_CLIENT_LEGACY_SIGNING_PRIVATE_KEY_PEM_B64": self.secret,
            "HYPE_AUTO_SIGNED_CATALOG_ENABLED": "0",
            "HYPE_AUTO_SIGNED_DOWNLOADS_ENABLED": "0",
            "HYPE_MOD_DISTRIBUTION_ENABLED": "0",
            "HYPE_PRIVATE_MOD_ROLLOUT_SCOPE": "off",
            "HYPE_UPDATES_DIR": self.tempdir.name,
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.db = DB()
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="test")
        app.extensions["hype_release_db"] = self.db
        bp = Blueprint("hype_mod_admin", __name__)
        register_mod_release_routes(bp, lambda: True, None, self.db)
        app.register_blueprint(bp)
        app.register_blueprint(hype_updates_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["usuario_email"] = "owner@example.test"

    def upload(self, raw, filename="hypeclient.jar"):
        return self.client.post(
            "/admin/modulos/releases/upload",
            data={"jar": (io.BytesIO(raw), filename)},
            headers={"X-HYPE-BATCH": "1"},
            content_type="multipart/form-data",
        ).get_json()

    def test_upload_immediately_serves_the_client_legacy_manifest_and_jar(self):
        old = make_jar(version="R7.19-ALPHA7-PREVIEW10.0.42", marker="A")
        first = self.upload(old)
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["auto_published"], first)
        manifest = self.client.get("/hype-updates/manifest.properties")
        self.assertEqual(manifest.status_code, 200)
        self.assertIn("no-store", manifest.headers["Cache-Control"])
        row, release = legacy.latest(self.db)
        self.assertIn(f"release={release}\n".encode(), manifest.data)
        self.assertIn(f"sha256={hashlib.sha256(old).hexdigest()}\n".encode(), manifest.data)
        fields = dict(
            line.split("=", 1) for line in manifest.data.decode("ascii").splitlines()
        )
        signature = base64.b64decode(fields.pop("signature"), validate=True)
        canonical = "".join(
            f"{name}={fields[name]}\n" for name in (
                "release", "version", "url", "sha256", "size", "minecraft", "mod_id", "channel"
            )
        ).encode("ascii")
        self.key.public_key().verify(signature, canonical)
        self.assertEqual(
            self.client.get(f"/hype-updates/releases/hypeclient-r{release}.jar").data,
            old,
        )
        self.assertEqual(
            self.client.get(f"/hype-updates/releases/hypeclient-r{release}.jar").status_code,
            200,
        )
        self.assertTrue(self.client.get("/hype-updates/health").json["manifest_present"])
        self.assertEqual(self.db.rows[0]["meta"]["library_upload"], True)

        new = make_jar(version="R7.19-ALPHA7-PREVIEW10.0.43", marker="B")
        second = self.upload(new)
        self.assertTrue(second["ok"], second)
        self.assertTrue(second["auto_published"], second)
        live, new_release = legacy.latest(self.db)
        self.assertGreater(new_release, release)
        new_manifest = self.client.get("/hype-updates/manifest.properties")
        self.assertIn(f"sha256={hashlib.sha256(new).hexdigest()}\n".encode(), new_manifest.data)
        self.assertEqual(
            self.client.get(f"/hype-updates/releases/hypeclient-r{new_release}.jar").data,
            new,
        )
        self.assertEqual(
            self.client.get(f"/hype-updates/releases/hypeclient-r{release}.jar").status_code,
            404,
        )
        self.assertEqual(len(self.db.rows), 2)
        self.assertEqual(self.db.storage.deleted, [])
        # No second click required on same already-active JAR.
        again = self.upload(new)
        self.assertTrue(again["duplicate"])
        self.assertTrue(again["auto_published"])

    def test_missing_or_wrong_legacy_key_refuses_new_client_before_upload(self):
        original = make_jar()
        with patch.dict(os.environ, {"HYPE_CLIENT_LEGACY_SIGNING_PRIVATE_KEY_PEM_B64": ""}):
            result = self.upload(original)
            self.assertFalse(result["ok"], result)
            self.assertEqual(self.db.rows, [])
        bad_key = Ed25519PrivateKey.generate().private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption(),
        )
        with patch.dict(os.environ, {
            "HYPE_CLIENT_LEGACY_SIGNING_PRIVATE_KEY_PEM_B64":
                base64.b64encode(bad_key).decode("ascii"),
        }):
            result = self.upload(original)
            self.assertFalse(result["ok"], result)
            self.assertEqual(self.db.rows, [])

    def test_retiring_latest_client_never_falls_back_to_old_jar(self):
        self.upload(make_jar(marker="A"))
        self.upload(make_jar(version="1.1", marker="B"))
        self.db.rows[-1]["meta"]["library_upload"] = False
        self.db.rows[-1]["meta"]["bootstrap_retired"] = {"reason": "owner_removed"}
        self.assertFalse(self.client.get("/hype-updates/health").json["manifest_present"])
        self.assertEqual(self.client.get("/hype-updates/manifest.properties").status_code, 503)

    def test_reupload_newest_retired_jar_reactivates_without_duplicate(self):
        raw = make_jar(version="1.1", marker="A")
        self.assertTrue(self.upload(raw)["auto_published"])
        self.db.rows[-1]["meta"]["library_upload"] = False
        self.db.rows[-1]["meta"]["bootstrap_retired"] = {"reason": "owner_removed"}
        self.db.rows[-1]["meta"]["private_library_retired"] = {"reason": "owner_removed"}
        self.assertFalse(self.client.get("/hype-updates/health").json["manifest_present"])
        again = self.upload(raw)
        self.assertTrue(again["ok"], again)
        self.assertTrue(again["duplicate"], again)
        self.assertTrue(again["auto_published"], again)
        self.assertEqual(len(self.db.rows), 1)
        self.assertEqual(self.db.rows[-1]["meta"]["library_upload"], True)
        self.assertNotIn("bootstrap_retired", self.db.rows[-1]["meta"])
        self.assertTrue(self.client.get("/hype-updates/health").json["manifest_present"])

    def test_public_legacy_channel_does_not_publish_private_mods(self):
        result = self.upload(make_jar(mod_id="hype_pokedex", updater=False), "pokedex.jar")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["auto_published"], result)
        self.assertEqual(self.client.get("/hype-updates/manifest.properties").status_code, 503)

    def test_legacy_channel_is_off_unless_explicitly_enabled(self):
        with patch.dict(os.environ, {"HYPE_CLIENT_LEGACY_AUTO_ENABLED": "0"}):
            result = self.upload(make_jar())
            self.assertTrue(result["ok"], result)
            self.assertFalse(result["auto_published"])
            self.assertEqual(self.client.get("/hype-updates/manifest.properties").status_code, 404)


if __name__ == "__main__":
    unittest.main()
