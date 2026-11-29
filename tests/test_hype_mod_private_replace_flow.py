"""Regression guards for secure replacement of authenticated HYPE mod JARs."""
import unittest
from pathlib import Path

from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[1]


class PrivateJarReplaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = (ROOT / "modules" / "hype_mod_staging.py").read_text(encoding="utf-8")
        cls.template = (ROOT / "templates" / "admin_hype_mod_releases.html").read_text(encoding="utf-8")
        cls.js = (ROOT / "static" / "hype_publish_center.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "static" / "hype_publish_center.css").read_text(encoding="utf-8")

    def test_jar_replace_ui_is_available_only_for_private_latest(self):
        Environment().parse(self.template)
        self.assertIn("item.private_latest|default(false)", self.template)
        self.assertIn("data-hpub-replace", self.template)
        self.assertIn("data-mod-id", self.template)
        self.assertIn("hpub-replace-file", self.template)
        self.assertIn("hpub-replace-button", self.css)

    def test_replacement_requires_same_authenticated_fabric_id_before_mutation(self):
        upload = self.backend.split("def mod_release_upload():", 1)[1].split(
            '    @bp.post("/admin/modulos/releases/protegido")', 1
        )[0]
        self.assertIn('request.form.get("replace_module_id")', upload)
        self.assertIn("replace_id not in MOD_TO_SITE_MODULE", upload)
        self.assertIn('report["module_id"] != replace_id', upload)
        self.assertIn("_load_signing_key()", upload)
        self.assertIn("if not known:", upload)
        self.assertLess(upload.index("replace_id ="), upload.index("db.storage.from_(BUCKET).upload("))
        self.assertLess(upload.index("_load_signing_key()"), upload.index("db.storage.from_(BUCKET).upload("))

    def test_replacement_never_invokes_public_publish_or_deletes_old_jar(self):
        replace_js = self.js.split("replaceFile?.addEventListener('change'", 1)[1].split(
            "form.addEventListener('submit'", 1
        )[0]
        self.assertIn("replace_module_id: target.modId", replace_js)
        self.assertIn("post(toolbar.dataset.uploadUrl, data)", replace_js)
        self.assertIn("await refreshLibrary()", replace_js)
        self.assertNotIn("toolbar.dataset.publishUrl", replace_js)
        self.assertNotIn("toolbar.dataset.deleteUrl", replace_js)
        self.assertNotIn("performAction('publish'", replace_js)

    def test_private_latest_is_not_taken_from_legacy_public_catalogue(self):
        listing = self.backend.split("def load_drafts():", 1)[1].split(
            "    def load_published_releases():", 1
        )[0]
        self.assertIn('row["private_latest"]', listing)
        self.assertIn("MOD_TO_SITE_MODULE", listing)
        self.assertIn("private_latest_seen", listing)


if __name__ == "__main__":
    unittest.main()
