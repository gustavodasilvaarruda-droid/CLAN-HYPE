"""Universal Bootstrap/Client feed: test signatures, revocation, and isolation."""
import base64
import hashlib
import os
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, PublicFormat, NoEncryption
from flask import Blueprint, Flask

from modules import hype_signed_release as signed
from modules.hype_universal_feed import register_routes
from modules.hype_mod_staging import TABLE
from tests.test_hype_mod_client_upload_auto_activation import DB, make_jar

class UniversalFeedTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        pem = self.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        der = self.key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        a = patch.object(signed, "PUBLIC_KEY_DER_B64", base64.b64encode(der).decode("ascii"))
        b = patch.dict(os.environ, {
            "HYPE_UNIVERSAL_UPDATE_ENABLED": "1",
            "HYPE_AUTO_SIGNING_PRIVATE_KEY_PEM_B64": base64.b64encode(pem).decode("ascii"),
        })
        a.start(); b.start()
        self.addCleanup(a.stop); self.addCleanup(b.stop)
        self.db = DB()
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.extensions["hype_release_db"] = self.db
        bp = Blueprint("hype_universal_test", __name__)
        register_routes(bp)
        app.register_blueprint(bp)
        self.client = app.test_client()

    def add(self, mod_id, version="1.0", marker="A"):
        raw = make_jar(mod_id=mod_id, version=version, updater=False, marker=marker)
        sha = hashlib.sha256(raw).hexdigest()
        path = f"{mod_id}/{'a'*32}/{sha}.jar"
        row = {
            "module_id": mod_id, "version": version, "sha256": sha,
            "size_bytes": len(raw), "storage_path": path,
            "status": "aguardando_protecao", "original_filename": f"{mod_id}.jar",
            "meta": {"library_upload": True},
        }
        self.db.storage.blobs[path] = raw
        self.db.table(TABLE).insert(row).execute()
        return raw, sha

    def test_manifest_valid_and_newest_binary_is_only_download(self):
        old, oldsha = self.add("hypebootstrap", "1.9.6", "A")
        new, sha = self.add("hypebootstrap", "1.9.7", "B")
        response = self.client.get("/hype-universal/manifest/hypebootstrap.properties")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        fields = dict(line.split("=", 1) for line in response.data.decode("ascii").splitlines())
        sig = base64.b64decode(fields.pop("signature"))
        canonical = "".join(f"{k}={fields[k]}\n" for k in (
            "mod_id","version","url","sha256","size","minecraft","channel")).encode("ascii")
        self.key.public_key().verify(sig, canonical)
        self.assertEqual(fields["sha256"], sha)
        self.assertEqual(self.client.get(f"/hype-universal/download/hypebootstrap/{sha}.jar").data, new)
        self.assertEqual(self.client.get(f"/hype-universal/download/hypebootstrap/{oldsha}.jar").status_code, 404)

    def test_client_is_universal_but_private_modules_never_exposed(self):
        self.add("hype_pokedex")
        self.assertEqual(self.client.get("/hype-universal/manifest/hype_pokedex.properties").status_code, 404)
        raw, sha = self.add("hypeclient")
        self.assertEqual(self.client.get("/hype-universal/manifest/hypeclient.properties").status_code, 200)
        self.assertEqual(self.client.get(f"/hype-universal/download/hypeclient/{sha}.jar").data, raw)

    def test_removed_latest_does_not_fall_back_to_old(self):
        self.add("hypebootstrap", "1.9.6", "A")
        self.add("hypebootstrap", "1.9.7", "B")
        self.db.rows[-1]["meta"]["library_upload"] = False
        self.assertEqual(self.client.get("/hype-universal/manifest/hypebootstrap.properties").status_code, 404)

    def test_bad_storage_refuses_manifest_and_binary(self):
        _, sha = self.add("hypeclient")
        self.db.storage.blobs[self.db.rows[-1]["storage_path"]] = b"tampered"
        self.assertEqual(self.client.get("/hype-universal/manifest/hypeclient.properties").status_code, 503)
        self.assertEqual(self.client.get(f"/hype-universal/download/hypeclient/{sha}.jar").status_code, 503)

    def test_no_signer_fails_closed_and_switch_off_hides_feed(self):
        self.add("hypebootstrap")
        with patch.dict(os.environ, {"HYPE_AUTO_SIGNING_PRIVATE_KEY_PEM_B64": ""}):
            self.assertEqual(self.client.get("/hype-universal/manifest/hypebootstrap.properties").status_code, 503)
        with patch.dict(os.environ, {"HYPE_UNIVERSAL_UPDATE_ENABLED": "0"}):
            self.assertEqual(self.client.get("/hype-universal/manifest/hypebootstrap.properties").status_code, 404)


class UniversalUploadIntegrationTests(unittest.TestCase):
    def setUp(self):
        import io
        from modules.hype_mod_staging import register_mod_release_routes
        self.io = io
        self.key = Ed25519PrivateKey.generate()
        pem = self.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        der = self.key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        a = patch.object(signed, "PUBLIC_KEY_DER_B64", base64.b64encode(der).decode("ascii"))
        b = patch.dict(os.environ, {
            "HYPE_MOD_STAGING_ENABLED": "1",
            "HYPE_UNIVERSAL_UPDATE_ENABLED": "1",
            "HYPE_CLIENT_LEGACY_AUTO_ENABLED": "0",
            "HYPE_PRIVATE_MOD_ROLLOUT_SCOPE": "off",
            "HYPE_AUTO_SIGNED_CATALOG_ENABLED": "0",
            "HYPE_AUTO_SIGNED_DOWNLOADS_ENABLED": "0",
            "HYPE_AUTO_SIGNING_PRIVATE_KEY_PEM_B64": base64.b64encode(pem).decode("ascii"),
        })
        a.start(); b.start()
        self.addCleanup(a.stop); self.addCleanup(b.stop)
        self.db = DB()
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="test")
        app.extensions["hype_release_db"] = self.db
        bp = Blueprint("admin_universal", __name__)
        register_mod_release_routes(bp, lambda: True, None, self.db)
        app.register_blueprint(bp)
        universal_bp = Blueprint("universal_feed_integration", __name__)
        register_routes(universal_bp)
        app.register_blueprint(universal_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["usuario_email"] = "owner@example.test"

    def upload(self, raw, filename):
        return self.client.post("/admin/modulos/releases/upload",
            data={"jar": (self.io.BytesIO(raw), filename)},
            headers={"X-HYPE-BATCH": "1"}, content_type="multipart/form-data").get_json()

    def test_bootstrap_upload_replaces_live_version_without_second_click(self):
        old = make_jar(mod_id="hypebootstrap", version="1.9.7", marker="A", updater=False)
        result = self.upload(old, "bootstrap.jar")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["auto_published"], result)
        current = self.client.get("/hype-universal/manifest/hypebootstrap.properties")
        self.assertEqual(current.status_code, 200)
        new = make_jar(mod_id="hypebootstrap", version="1.9.8", marker="B", updater=False)
        result = self.upload(new, "bootstrap.jar")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["auto_published"], result)
        self.assertIn(hashlib.sha256(new).hexdigest().encode(),
                      self.client.get("/hype-universal/manifest/hypebootstrap.properties").data)

    def test_newest_retired_reupload_restores_client_but_not_old_history(self):
        old = make_jar(mod_id="hypeclient", version="1.0", marker="A")
        newer = make_jar(mod_id="hypeclient", version="1.1", marker="B")
        self.assertTrue(self.upload(old, "hypeclient.jar")["auto_published"])
        self.assertTrue(self.upload(newer, "hypeclient.jar")["auto_published"])
        self.db.rows[-1]["meta"]["library_upload"] = False
        self.assertEqual(self.client.get("/hype-universal/manifest/hypeclient.properties").status_code, 404)
        self.assertFalse(self.upload(old, "hypeclient.jar")["ok"])
        result = self.upload(newer, "hypeclient.jar")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["duplicate"], result)
        self.assertTrue(result["auto_published"], result)
        self.assertEqual(self.client.get("/hype-universal/manifest/hypeclient.properties").status_code, 200)

if __name__ == "__main__":
    unittest.main()
