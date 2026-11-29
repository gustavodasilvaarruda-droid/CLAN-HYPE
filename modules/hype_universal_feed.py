"""Signed, public, UNIVERSAL Client/Bootstrap feed; never serves role-restricted mods.

Opt-in remains disabled until the 1.9.7 pilot is independently tested.
The admin's current non-retired original JAR in Meus Mods is the sole source.
"""
import base64
import hashlib
import io
import os
import re

from flask import abort, current_app, make_response, send_file
from werkzeug.exceptions import HTTPException

from modules.hype_mod_staging import TABLE, BUCKET, inspect_original, assert_private_bucket
from modules.hype_auto_signed_catalogue import _load_signing_key
from modules.hype_signed_release import SHA, VERSION

ALLOWED = frozenset({"hypeclient", "hypebootstrap"})
FIELDS = ("mod_id", "version", "url", "sha256", "size", "minecraft", "channel")
ROOT = "https://clan-hype.onrender.com/hype-universal"
MAX_JAR = 15 * 1024 * 1024
PATH = re.compile(r"([a-z][a-z0-9_-]{1,63})/[0-9a-f]{32}/([0-9a-f]{64})\\.jar\\Z")

def _enabled():
    return os.getenv("HYPE_UNIVERSAL_UPDATE_ENABLED", "").strip().lower() in ("1", "true", "yes")

def _db():
    db = current_app.extensions.get("hype_release_db")
    if db is None:
        abort(503)
    return db

def _latest(db, mod_id):
    if mod_id not in ALLOWED:
        abort(404)
    try:
        rows = (db.table(TABLE)
                .select("id,module_id,version,sha256,size_bytes,storage_path,status,meta,original_filename")
                .eq("module_id", mod_id).order("created_at", desc=True)
                .limit(1).execute().data or [])
    except Exception:
        current_app.logger.exception("HYPE universal library unavailable")
        abort(503)
    if not rows:
        abort(404)
    row = rows[0]
    meta = row.get("meta") or {}
    # Deliberately no fallback: removing latest JAR must not resurrect an old release.
    if (row.get("status") == "rejeitado" or not isinstance(meta, dict)
            or meta.get("library_upload") is not True
            or meta.get("bootstrap_retired") or meta.get("private_library_retired")):
        abort(404)
    sha = row.get("sha256")
    size = row.get("size_bytes")
    version = row.get("version")
    path = row.get("storage_path")
    if (not isinstance(sha, str) or not SHA.fullmatch(sha)
            or not isinstance(version, str) or not VERSION.fullmatch(version)
            or type(size) is not int or not 1000 <= size <= MAX_JAR
            or not isinstance(path, str)
            or not PATH.fullmatch(path)
            or path != f"{mod_id}/{path.split('/')[1]}/{sha}.jar"):
        abort(503)
    return row

def _bytes(db, row):
    try:
        assert_private_bucket(db.storage)
        raw = db.storage.from_(BUCKET).download(row["storage_path"])
        if (not isinstance(raw, bytes)
                or len(raw) != row["size_bytes"]
                or hashlib.sha256(raw).hexdigest() != row["sha256"]):
            abort(503)
        report = inspect_original(raw)
        if (report["module_id"] != row["module_id"]
                or report["version"] != row["version"]
                or report["size_bytes"] != row["size_bytes"]):
            abort(503)
        if report["compatibility"].get("minecraft") != "1.21.1":
            abort(503)
        return raw
    except HTTPException:
        raise
    except Exception:
        current_app.logger.exception("HYPE universal JAR verification failed")
        abort(503)

def _canonical(row):
    sha, mod_id = row["sha256"], row["module_id"]
    fields = {
        "mod_id": mod_id,
        "version": row["version"],
        "url": f"{ROOT}/download/{mod_id}/{sha}.jar",
        "sha256": sha,
        "size": str(row["size_bytes"]),
        "minecraft": "1.21.1",
        "channel": "stable",
    }
    return ("".join(f"{key}={fields[key]}\\n" for key in FIELDS)).encode("ascii")

def register_routes(bp):
    @bp.get("/hype-universal/manifest/<mod_id>.properties")
    def universal_manifest(mod_id):
        if not _enabled():
            abort(404)
        db = _db()
        row = _latest(db, mod_id)
        _bytes(db, row)  # Do not advertise a JAR that cannot actually be delivered.
        try:
            signer = _load_signing_key()  # Must match Bootstrap 1.9.6/1.9.7 public key.
            canonical = _canonical(row)
            signature = base64.b64encode(signer.sign(canonical)).decode("ascii")
        except Exception:
            current_app.logger.exception("Universal signing unavailable")
            abort(503)
        body = canonical + f"signature={signature}\\n".encode("ascii")
        response = make_response(body, 200)
        response.headers["Content-Type"] = "text/plain; charset=ascii"
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @bp.get("/hype-universal/download/<mod_id>/<sha>.jar")
    def universal_download(mod_id, sha):
        if not _enabled() or mod_id not in ALLOWED:
            abort(404)
        db = _db()
        row = _latest(db, mod_id)
        if sha != row["sha256"]:
            abort(404)
        # Fail closed if the same signing key cannot currently serve the manifest.
        try:
            _load_signing_key()
        except Exception:
            abort(503)
        raw = _bytes(db, row)
        response = make_response(send_file(
            io.BytesIO(raw), mimetype="application/java-archive",
            as_attachment=True, download_name=f"{mod_id}-{sha[:12]}.jar",
            max_age=0))
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
