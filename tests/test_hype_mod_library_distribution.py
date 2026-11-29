"""Fail-closed tests for private Arquivos por Mod distribution."""
import base64
import hashlib
import io
import json
import os
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace

import unittest
from unittest.mock import patch
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from modules import hype_mod_library_distribution as lib


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows
    def select(self, *_args):
        return self
    def eq(self, *_args):
        return self
    def order(self, *_args, **_kwargs):
        return self
    def limit(self, *_args):
        return self
    def execute(self):
        return SimpleNamespace(data=self.rows)


class FakeStorage:
    def __init__(self, payload):
        self.payload = payload
    def from_(self, name):
        assert name == lib.BUCKET
        return self
    def download(self, _path):
        return self.payload


class FakeDB:
    def __init__(self, rows, payload):
        self.rows = rows
        self.storage = FakeStorage(payload)
    def table(self, name):
        assert name == lib.DRAFTS
        return FakeQuery(self.rows)


def _jar(mod_id="hype_pokedex", version="2.0.0-beta.8"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("fabric.mod.json", json.dumps({
            "schemaVersion": 1, "id": mod_id, "version": version,
            "depends": {"minecraft": "1.21.1"}
        }))
        archive.writestr("assets/payload.dat", os.urandom(4096))
    return out.getvalue()


def _row(binary, mod_id="hype_pokedex", version="2.0.0-beta.8"):
    sha = hashlib.sha256(binary).hexdigest()
    return {
        "id": "8c72c22d-7662-4427-a768-2c07bfd86f50",
        "module_id": mod_id, "version": version, "status": "aguardando_protecao",
        "sha256": sha, "size_bytes": len(binary),
        "original_filename": "test-mod.jar",
        "storage_path": f"{mod_id}/" + "c" * 32 + f"/{sha}.jar",
        "meta": {"library_upload": True},
        "created_at": "2026-11-28T23:00:00+00:00",
    }


class LibraryDistributionTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self._key_patch = patch.object(lib, "_load_signing_key", return_value=self.key)
        self._manifest_patch = patch.object(lib, "parse_signed_manifest", return_value={})
        self._key_patch.start()
        self._manifest_patch.start()
        self.addCleanup(self._key_patch.stop)
        self.addCleanup(self._manifest_patch.stop)

    def test_latest_original_is_signed_without_changing_jar(self):
        binary = _jar()
        row = _row(binary)
        db = FakeDB([row], binary)
        found, release = lib.find_latest_library_upload(db, "hype_pokedex")
        self.assertEqual(found, row)
        self.assertEqual(release["sha256"], row["sha256"])
        self.assertEqual(release["version"], row["version"])
        self.assertEqual(release["url"], lib.BASE_URL + "hype_pokedex/" + row["sha256"] + ".jar")
        manifest = dict(line.split("=", 1) for line in release["manifest"].splitlines())
        canonical = "".join(
            f"{k}={manifest[k]}\n"
            for k in ("release", "version", "url", "sha256", "size",
                      "minecraft", "mod_id", "channel")
        ).encode("ascii")
        self.key.public_key().verify(
            base64.b64decode(manifest["signature"]), canonical
        )
        with patch.object(lib, "assert_private_bucket"):
            self.assertEqual(lib.read_library_original(db, row).read(), binary)

    def test_stale_sha_is_unavailable(self):
        binary = _jar()
        row = _row(binary)
        self.assertIsNone(lib.find_latest_library_upload(
            FakeDB([row], binary), "hype_pokedex", sha256="f" * 64
        ))

    def test_invalid_newest_upload_fails_closed(self):
        binary = _jar()
        cases = [
            {"status": "rejeitado"},
            {"meta": {}},
            {"meta": {"library_upload": True, "private_library_retired": True}},
            {"meta": {"library_upload": True, "bootstrap_retired": True}},
            {"storage_path": "../suspicious.jar"},
            {"original_filename": "evil/other.jar"},
            {"version": "../../unsafe"},
        ]
        for change in cases:
            with self.subTest(change=change):
                row = {**_row(binary), **change}
                with self.assertRaises(lib.LibraryReleaseUnavailable):
                    lib.find_latest_library_upload(FakeDB([row], binary), "hype_pokedex")

    def test_missing_or_unknown_is_not_a_release(self):
        self.assertIsNone(lib.find_latest_library_upload(
            FakeDB([], b""), "hype_pokedex"
        ))
        self.assertIsNone(lib.find_latest_library_upload(
            FakeDB([], b""), "untrusted_mod"
        ))

    def test_tampered_storage_is_rejected(self):
        binary = _jar()
        row = _row(binary)
        with patch.object(lib, "assert_private_bucket"):
            with self.assertRaises(lib.LibraryReleaseUnavailable):
                lib.read_library_original(FakeDB([row], binary[:-1] + b"!"), row)


if __name__ == "__main__":
    unittest.main()
