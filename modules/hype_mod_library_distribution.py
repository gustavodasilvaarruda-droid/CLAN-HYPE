"""Signed, private delivery of the exact JAR archived by Arquivos por Mod.

No public Storage URL or automatic permission grant. The site admin's library
upload is the release decision; the bytes remain unchanged. The per-user API
must authenticate and authorize each request before calling this module.
"""
from __future__ import annotations

import base64
import io
import re
from datetime import datetime, timezone

from modules import hype_signed_release as signed
from modules.hype_auto_signed_catalogue import _load_signing_key
from modules.hype_mod_private_releases import BASE_URL, BUCKET, DRAFTS, MAX_BYTES, parse_signed_manifest
from modules.hype_mod_staging import assert_private_bucket, inspect_original
from modules.hype_mod_update_access import MOD_TO_SITE_MODULE

UPLOAD_STATES = frozenset(("aguardando_protecao", "em_teste", "pronto_para_aprovacao"))
ORIGIN = datetime(2020, 1, 1, tzinfo=timezone.utc)
ID_PATH = re.compile(r"[a-f0-9]{32}\\Z")


class LibraryReleaseUnavailable(ValueError):
    """Missing, invalid, or unavailable private upload; never publish on error."""


def _verified_row(row, mod_id):
    if not isinstance(row, dict) or row.get("module_id") != mod_id:
        raise LibraryReleaseUnavailable("ID do arquivo HYPE diferente do solicitado")
    meta = row.get("meta")
    if (not isinstance(meta, dict) or meta.get("library_upload") is not True
            or meta.get("private_library_retired") is True
            or meta.get("bootstrap_retired") is True
            or row.get("status") not in UPLOAD_STATES):
        raise LibraryReleaseUnavailable("Ultimo arquivo HYPE nao esta disponivel")
    version, sha, size = row.get("version"), row.get("sha256"), row.get("size_bytes")
    filename, path = row.get("original_filename"), row.get("storage_path")
    if (not isinstance(version, str) or not signed.VERSION.fullmatch(version)
            or not isinstance(sha, str) or not signed.SHA.fullmatch(sha)
            or type(size) is not int or not 1000 <= size <= MAX_BYTES
            or not isinstance(filename, str) or not filename.lower().endswith(".jar")
            or "/" in filename or "\\" in filename
            or not isinstance(path, str)
            or not re.fullmatch(re.escape(mod_id) + r"/[a-f0-9]{32}/" + sha + r"\.jar", path)):
        raise LibraryReleaseUnavailable("Metadados do JAR HYPE invalidos")
    try:
        created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        if created.tzinfo is None:
            raise ValueError("Fuso horario ausente")
        release = int((created.astimezone(timezone.utc) - ORIGIN).total_seconds())
    except (ValueError, TypeError, KeyError) as exc:
        raise LibraryReleaseUnavailable("Data de upload HYPE invalida") from exc
    if not 1 <= release <= 999999999:
        raise LibraryReleaseUnavailable("Numero de release HYPE invalido")
    return release


def _signed_release(row, mod_id):
    """Sign public metadata, not a modified JAR; the fixed URL still needs login."""
    release = _verified_row(row, mod_id)
    properties = {
        "release": str(release),
        "version": row["version"],
        "url": f"{BASE_URL}{mod_id}/{row['sha256']}.jar",
        "sha256": row["sha256"],
        "size": str(row["size_bytes"]),
        "minecraft": "1.21.1",
        "mod_id": mod_id,
        "channel": "stable",
    }
    canonical = "".join(f"{key}={properties[key]}\n" for key in signed.FIELDS).encode("ascii")
    try:
        sig = base64.b64encode(_load_signing_key().sign(canonical)).decode("ascii")
        manifest = canonical.decode("ascii") + f"signature={sig}\n"
        parse_signed_manifest(
            manifest, module_id=mod_id, version=row["version"],
            release=release, sha256=row["sha256"], size_bytes=row["size_bytes"],
        )
    except Exception as exc:
        raise LibraryReleaseUnavailable("Falha na assinatura privada do JAR") from exc
    return {
        "id": mod_id, "version": row["version"], "release": release,
        "sha256": row["sha256"], "size": row["size_bytes"],
        "url": properties["url"], "manifest": manifest,
    }


def find_latest_library_upload(db, mod_id, *, sha256=None):
    """Return ONLY the newest upload for this mod; never serve stale hashes.

    A rejected, withdrawn or corrupt newest row blocks that module, rather than
    silently reverting to an older JAR. No file contents are made public here.
    """
    if mod_id not in MOD_TO_SITE_MODULE:
        return None
    if sha256 is not None and (not isinstance(sha256, str) or not signed.SHA.fullmatch(sha256)):
        return None
    rows = (db.table(DRAFTS)
            .select("id,module_id,version,status,sha256,size_bytes,storage_path,"
                    "original_filename,meta,created_at")
            .eq("module_id", mod_id)
            .order("created_at", desc=True).order("id", desc=True)
            .limit(1).execute().data or [])
    if not rows:
        return None
    row = rows[0]
    release = _signed_release(row, mod_id)
    if sha256 is not None and release["sha256"] != sha256:
        return None
    return row, release


def read_library_original(db, row):
    """Private bucket read and full Fabric metadata/hash verification each download."""
    mod_id = row.get("module_id") if isinstance(row, dict) else None
    if mod_id not in MOD_TO_SITE_MODULE:
        raise LibraryReleaseUnavailable("Modulo HYPE nao autorizado")
    _verified_row(row, mod_id)
    try:
        assert_private_bucket(db.storage)
        raw = db.storage.from_(BUCKET).download(row["storage_path"])
        if not isinstance(raw, bytes) or len(raw) != row["size_bytes"]:
            raise LibraryReleaseUnavailable("Tamanho do arquivo original nao confere")
        signed.validate_binary(raw, expected_sha=row["sha256"])
        inspected = inspect_original(raw)
        if (inspected["module_id"] != mod_id
                or inspected["version"] != row["version"]
                or inspected["size_bytes"] != row["size_bytes"]):
            raise LibraryReleaseUnavailable("Arquivo Fabric diferente do upload")
    except Exception as exc:
        raise LibraryReleaseUnavailable("JAR original indisponivel ou alterado") from exc
    return io.BytesIO(raw)
