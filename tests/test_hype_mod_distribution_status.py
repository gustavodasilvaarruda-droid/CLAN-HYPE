"""Meus Mods status is delivery readiness, not an upload or installed-client claim."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from jinja2 import Environment

from modules.hype_mod_distribution_status import distribution_statuses


class Query:
    def __init__(self, rows):
        self.rows = rows

    def select(self, *_args):
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class Db:
    def __init__(self, modules=None, groups=None, overrides=None):
        self.rows = {
            "hype_modulos": modules or [],
            "hype_modulos_grupos": groups or [],
            "hype_modulos_acessos": overrides or [],
        }

    def table(self, name):
        return Query(self.rows[name])


class Key:
    def sign(self, _payload):
        return b"signature"


PRIVATE_FLAGS = {
    "HYPE_AUTH_MOD_ENTITLEMENTS_ENABLED": "1",
    "HYPE_PRIVATE_MOD_DOWNLOADS_ENABLED": "1",
    "HYPE_PRIVATE_LIBRARY_UPDATES_ENABLED": "1",
    "HYPE_PRIVATE_MOD_ROLLOUT_SCOPE": "clan",
    "HYPE_PRIVATE_MOD_CLAN_RELEASE_CONFIRMED": "yes",
}


class DistributionStatusTests(unittest.TestCase):
    def setUp(self):
        self.current = {
            "id": "new", "module_id": "hype_pokedex", "version": "2",
            "meta": {"library_upload": True},
        }
        self.old = {
            "id": "old", "module_id": "hype_pokedex", "version": "1",
            "meta": {"library_upload": True},
        }
        self.db = Db(
            modules=[{"codigo": "pokedex", "estado": "ativo", "visivel": True}],
            groups=[{"modulo_codigo": "pokedex", "cargo_id": "mods"}],
        )

    def test_private_current_is_live_only_with_permitted_role_and_signed_binary(self):
        from modules import hype_mod_library_distribution as lib
        with patch.object(lib, "find_latest_library_upload", return_value=(self.current, {"sha256": "x"})), \
             patch.object(lib, "read_library_original", return_value=b"verified"):
            result = distribution_statuses(self.db, [self.current, self.old], PRIVATE_FLAGS)
        self.assertEqual(result["hype_pokedex"][0], "new")
        self.assertEqual(result["hype_pokedex"][1], "live")
        self.assertIn("não confirma instalação", result["hype_pokedex"][2])

    def test_disable_or_missing_role_never_claims_active_distribution(self):
        no_scope = dict(PRIVATE_FLAGS, HYPE_PRIVATE_MOD_ROLLOUT_SCOPE="off")
        self.assertEqual(distribution_statuses(self.db, [self.current], no_scope)["hype_pokedex"][1], "disabled")
        denied_db = Db(modules=[{"codigo": "pokedex", "estado": "manutencao", "visivel": True}],
                       groups=[{"modulo_codigo": "pokedex", "cargo_id": "mods"}])
        self.assertEqual(distribution_statuses(denied_db, [self.current], PRIVATE_FLAGS)["hype_pokedex"][1], "blocked")
        no_grants = Db(modules=[{"codigo": "pokedex", "estado": "ativo", "visivel": True}])
        self.assertEqual(distribution_statuses(no_grants, [self.current], PRIVATE_FLAGS)["hype_pokedex"][1], "blocked")

    def test_failed_signed_private_release_is_not_active(self):
        from modules import hype_mod_library_distribution as lib
        with patch.object(lib, "find_latest_library_upload", side_effect=RuntimeError("signer broken")):
            result = distribution_statuses(self.db, [self.current], PRIVATE_FLAGS)
        self.assertEqual(result["hype_pokedex"][1], "unavailable")

    def test_unknown_new_mod_needs_explicit_site_permissions_mapping(self):
        novel = {"id": "new", "module_id": "hype_novo_mod"}
        result = distribution_statuses(self.db, [novel], PRIVATE_FLAGS)
        self.assertEqual(result["hype_novo_mod"][1], "unmapped")

    def test_universal_requires_signed_verified_newest_binary(self):
        from modules import hype_universal_feed as feed
        from modules import hype_auto_signed_catalogue as cat
        current = {"id": "universal-new", "module_id": "hypeclient"}
        with patch.object(feed, "_latest", return_value=current), \
             patch.object(feed, "_bytes", return_value=b"valid"), \
             patch.object(feed, "_canonical", return_value=b"manifest"), \
             patch.object(cat, "_load_signing_key", return_value=Key()):
            active = distribution_statuses(self.db, [current], {"HYPE_UNIVERSAL_UPDATE_ENABLED": "1"})
        self.assertEqual(active["hypeclient"][1], "live")
        disabled = distribution_statuses(self.db, [current], {})
        self.assertEqual(disabled["hypeclient"][1], "disabled")


class NoHistoricFallbackTests(unittest.TestCase):
    def test_retired_latest_does_not_resurrect_older_catalogue_jar(self):
        from modules import hype_auto_signed_catalogue as cat
        def row(marker, active):
            return {
                "module_id": "hype_pokedex", "version": marker,
                "sha256": marker * 64,
                "size_bytes": 4000,
                "storage_path": f"hype_pokedex/{'a'*32}/{marker*64}.jar",
                "original_filename": "pokedex.jar",
                "status": "aguardando_protecao",
                "meta": {"library_upload": active},
            }
        with patch.object(cat, "_uploaded_rows", return_value=[row("b", False), row("a", True)]), \
             patch.dict("os.environ", {"HYPE_AUTO_SIMPLE_PUBLISH_ENABLED": "0"}):
            self.assertEqual(cat.latest_uploaded_mods(object()), [])


if __name__ == "__main__":
    unittest.main()
