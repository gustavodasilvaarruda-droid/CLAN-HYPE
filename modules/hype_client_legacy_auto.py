"""Optional automatic HYPE Client updates for the *existing* Java updater.

The Bootstrap 1.9.6 installs an embedded Client seed. Unlike the Bootstrap's
permission-gated mods, that seed checks /hype-updates/manifest.properties
with a DIFFERENT pinned Ed25519 key. Keep these signing channels separate.
Only an administrator's newest valid, non-retired HYPE Client library upload
is eligible, and only after explicit server-side opt-in and legacy key setup.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
from datetime import datetime, timezone
from zipfile import ZipFile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding, PublicFormat, load_pem_private_key,
)

from modules import hype_signed_release as signed

# From the HYPE Client R7.19 Preview 10.0.42 jar, NOT the Bootstrap key.
CLIENT_UPDATER_PUBLIC_DER_B64 = (
    "MCowBQYDK2VwAyEAmC+/PJEh4q/O+WTqQdR6Z1fQibpKTy9zn0qYcuMQx/o="
)
ENABLE_FLAG = "HYPE_CLIENT_LEGACY_AUTO_ENABLED"
SECRET_NAME = "HYPE_CLIENT_LEGACY_SIGNING_PRIVATE_KEY_PEM_B64"
DRAFTS = "hype_mod_release_drafts"
BUCKET = "hype-mod-originals"
ORIGIN = datetime(2020, 1, 1, tzinfo=timezone.utc)
STATES = frozenset(("aguardando_protecao", "em_teste", "pronto_para_aprovacao"))
PATH_RE = re.compile(r"hypeclient/[a-f0-9]{32}/[a-f0-9]{64}\.jar\Z")
URL_PREFIX = "https://clan-hype.onrender.com/hype-updates/releases/"


class LegacyClientUnavailable(ValueError):
    """The existing HYPE Client may not be offered an unsigned update."""


def enabled():
    return os.getenv(ENABLE_FLAG, "").strip().lower() in ("1", "true", "yes")


def _signer():
    encoded = os.getenv(SECRET_NAME, "").strip()
    if not encoded:
        raise LegacyClientUnavailable("Chave do atualizador legado ausente")
    try:
        private = load_pem_private_key(base64.b64decode(encoded, validate=True), password=None)
        if not isinstance(private, Ed25519PrivateKey):
            raise ValueError("Not Ed25519")
        public = private.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo,
        )
        if public != base64.b64decode(CLIENT_UPDATER_PUBLIC_DER_B64, validate=True):
            raise ValueError("Legacy key does not match the existing Java Client")
        return private
    except (TypeError, ValueError) as exc:
        raise LegacyClientUnavailable("Chave incompatível com o HYPE Client instalado") from exc


def latest(db):
    """Return exactly the newest Client draft or fail closed; no stale fallback."""
    try:
        rows = (db.table(DRAFTS)
                .select("id,module_id,version,status,sha256,size_bytes,"
                        "storage_path,original_filename,meta,created_at")
                .eq("module_id", "hypeclient")
                .order("created_at", desc=True).limit(1).execute().data or [])
    except Exception as exc:
        raise LegacyClientUnavailable("Biblioteca do HYPE Client indisponível") from exc
    if len(rows) != 1:
        raise LegacyClientUnavailable("Nenhum HYPE Client na biblioteca")
    row = rows[0]
    meta = row.get("meta")
    filename = row.get("original_filename")
    size = row.get("size_bytes")
    sha = row.get("sha256")
    version = row.get("version")
    path = row.get("storage_path")
    if (row.get("status") not in STATES or not isinstance(meta, dict)
            or meta.get("library_upload") is not True
            or meta.get("bootstrap_retired") or meta.get("private_library_retired")
            or not isinstance(filename, str) or not filename.lower().endswith(".jar")
            or "/" in filename or "\\" in filename
            or not isinstance(version, str) or not signed.VERSION.fullmatch(version)
            or not isinstance(sha, str) or not signed.SHA.fullmatch(sha)
            or type(size) is not int or not 1000 <= size <= 10 * 1024 * 1024
            or not isinstance(path, str) or not PATH_RE.fullmatch(path)
            or not path.endswith("/" + sha + ".jar")):
        raise LegacyClientUnavailable("O último HYPE Client não está liberado para distribuição")
    try:
        when = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        if when.tzinfo is None:
            raise ValueError("Naive date")
        release = int((when.astimezone(timezone.utc) - ORIGIN).total_seconds())
        if not 1 <= release <= 999999999:
            raise ValueError("Out of release range")
    except (ValueError, TypeError, KeyError) as exc:
        raise LegacyClientUnavailable("Data de release do HYPE Client inválida") from exc
    return row, release


def verified_binary(db, row):
    """Validate the immutable private Storage bytes each time before serving."""
    from modules.hype_mod_staging import assert_private_bucket, inspect_original
    try:
        assert_private_bucket(db.storage)
        raw = db.storage.from_(BUCKET).download(row["storage_path"])
        if not isinstance(raw, bytes) or len(raw) != row["size_bytes"]:
            raise ValueError("Unexpected size")
        signed.validate_binary(raw, expected_sha=row["sha256"])
        inspected = inspect_original(raw)
        if (inspected["module_id"] != "hypeclient"
                or inspected["version"] != row["version"]
                or inspected["size_bytes"] != len(raw)
                or inspected["compatibility"].get("minecraft") != "1.21.1"):
            raise ValueError("Invalid Fabric metadata")
        with ZipFile(io.BytesIO(raw)) as jar:
            if "br/clanhype/client/update/HypeAutoUpdateClient.class" not in jar.namelist():
                raise ValueError("Updater missing")
        return raw
    except Exception as exc:
        raise LegacyClientUnavailable("O JAR atual não passou na verificação de integridade") from exc


def signed_current(db):
    """Return live row, stable numeric release, and canonical signed properties.

    There is no extra publish click: the newest valid upload is the release.
    The signing secret must match the key already embedded in player clients.
    """
    if not enabled():
        raise LegacyClientUnavailable("Canal legado desativado")
    key = _signer()
    row, release = latest(db)
    verified_binary(db, row)
    fields = {
        "release": str(release),
        "version": row["version"],
        "url": f"{URL_PREFIX}hypeclient-r{release}.jar",
        "sha256": row["sha256"],
        "size": str(row["size_bytes"]),
        "minecraft": "1.21.1",
        "mod_id": "hypeclient",
        "channel": "stable",
    }
    canonical = "".join(f"{name}={fields[name]}\n" for name in signed.FIELDS).encode("ascii")
    signature = base64.b64encode(key.sign(canonical)).decode("ascii")
    result = canonical + f"signature={signature}\n".encode("ascii")
    # Verify with the actual legacy Client pin; do not reuse Bootstrap verifier.
    try:
        key.public_key().verify(base64.b64decode(signature, validate=True), canonical)
    except Exception as exc:
        raise LegacyClientUnavailable("Falha na assinatura do Client") from exc
    return row, release, result


def current_binary(db, release_number):
    row, release, _manifest = signed_current(db)
    if type(release_number) is not int or release_number != release:
        raise LegacyClientUnavailable("Versão antiga ou desconhecida")
    return verified_binary(db, row)


def is_current(db, draft):
    """Admin-only badge: only show active if both manifest and JAR are verifiable."""
    if not enabled():
        return False
    try:
        row, _release, _manifest = signed_current(db)
        return str(row.get("id")) == str(draft.get("id"))
    except LegacyClientUnavailable:
        return False
