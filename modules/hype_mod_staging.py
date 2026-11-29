"""Admin-only drafts of HYPE Fabric JAR releases. NO automatic publication.

Feature flag is OFF by default. Never put service keys in templates or client JARs.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from uuid import UUID, uuid4
from zipfile import ZipFile, BadZipFile

from flask import abort, flash, redirect, render_template, request, session, send_file, url_for
from modules.hype_signed_release import InvalidRelease, verify_signed_manifest, validate_binary
from modules.hype_mod_build_checks import check_fabric_classes, check_candidate_compatibility, UnsafeBuild

BUCKET = "hype-mod-originals"
TABLE = "hype_mod_release_drafts"
PUBLISHED = "hype_mod_published_releases"
MAX_UPLOAD = 10 * 1024 * 1024
MAX_ENTRIES = 8000
MAX_UNCOMPRESSED = 300 * 1024 * 1024
IDS = {
    "hypeclient": "HYPE Client",
    "hype_pokedex": "HYPE Pokédex",
    "hype_breed_calculator": "HYPE Breed Calculator",
    "hype_battlefield": "HYPE Campo de Batalha",
    "hype_battle_ai": "HYPE Battle AI",
    "cobblemonextendedbattleui": "HYPE Extended Battle UI",
    "more_cobblemon_tweaks": "HYPE Auto Ovos",
}

class InvalidJar(ValueError):
    pass


def parse_draft_id(raw):
    """Accept live UUID draft IDs and older bigint IDs, rejecting malformed values."""
    value = (raw or "").strip()
    if value.isdecimal():
        numeric_id = int(value)
        if numeric_id > 0:
            return numeric_id
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Identificador da versão inválido.") from None


def inspect_original(raw):
    """Inspect any valid Fabric mod JAR before adding it to the private mod library."""
    if not raw or len(raw) > MAX_UPLOAD:
        raise InvalidJar("Arquivo vazio ou maior que 10 MiB.")
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise InvalidJar("JAR possui arquivos demais.")
            names, expanded = set(), 0
            for entry in entries:
                name = entry.filename
                if (not name or name in names or name.startswith("/")
                    or "\\" in name or ".." in name.split("/")
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise InvalidJar("JAR possui entrada ZIP insegura.")
                names.add(name)
                expanded += entry.file_size
                if expanded > MAX_UNCOMPRESSED:
                    raise InvalidJar("Conteúdo descompactado excede o limite.")
            if "fabric.mod.json" not in names:
                raise InvalidJar("Arquivo não contém fabric.mod.json.")
            if archive.getinfo("fabric.mod.json").file_size > 65536:
                raise InvalidJar("Metadados Fabric grandes demais.")
            metadata = json.loads(archive.read("fabric.mod.json"))
            if not isinstance(metadata, dict):
                raise InvalidJar("Metadados Fabric inválidos.")
            module_id = metadata.get("id")
            version = metadata.get("version")
            if not isinstance(module_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,63}", module_id):
                raise InvalidJar("ID Fabric inválido. Envie um JAR com fabric.mod.json válido.")
            if not isinstance(version, str) or not 0 < len(version) <= 120:
                raise InvalidJar("Versão do mod inválida.")
            depends = metadata.get("depends") or {}
            if not isinstance(depends, dict):
                raise InvalidJar("Dependências Fabric inválidas.")
            compatibility = {
                "minecraft": depends.get("minecraft") if isinstance(depends.get("minecraft"), str) else None,
                "fabricloader": depends.get("fabricloader") if isinstance(depends.get("fabricloader"), str) else None,
                "cobblemon": depends.get("cobblemon") if isinstance(depends.get("cobblemon"), str) else None,
                "java": depends.get("java") if isinstance(depends.get("java"), str) else None,
            }
            for entry in entries:
                if not entry.is_dir():
                    with archive.open(entry) as stream:
                        for _ in iter(lambda: stream.read(1024 * 1024), b""):
                            pass  # Verify CRC for every ZIP member
            return {
                "module_id": module_id,
                "name": (metadata.get("name")[:120] if isinstance(metadata.get("name"), str)
                         and metadata.get("name") else IDS.get(module_id, module_id)),
                "version": version,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size_bytes": len(raw),
                "compatibility": compatibility,
                "has_mixins": bool(metadata.get("mixins")),
                "requires_client": module_id == "hypeclient" or "hypeclient" in depends,
            }
    except (BadZipFile, OSError, EOFError, RuntimeError, UnicodeError, json.JSONDecodeError) as exc:
        raise InvalidJar("JAR Fabric inválido ou corrompido.") from exc


def assert_private_bucket(storage):
    """Fail closed before uploading original source-equivalent binaries."""
    bucket = storage.get_bucket(BUCKET)
    public = bucket.get("public") if isinstance(bucket, dict) else getattr(bucket, "public", None)
    if public is not False:
        raise RuntimeError("Bucket de originais não é comprovadamente privado.")


def audit_candidate_pair(original, candidate, draft):
    """Read-only, static checks of the exact archived binaries; never execute JAR code."""
    meta = draft.get("meta") or {}
    protected = meta.get("protected") or {}
    expected = protected.get("sha256")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise InvalidJar("Build candidato não registrado ou hash inválido.")
    validate_binary(original, expected_sha=draft["sha256"])
    validate_binary(candidate, expected_sha=expected)
    first = inspect_original(original)
    second = inspect_original(candidate)
    if (first["module_id"], first["version"]) != (draft["module_id"], draft["version"]):
        raise InvalidJar("Metadados do original divergentes do registro.")
    if (second["module_id"], second["version"]) != (draft["module_id"], draft["version"]):
        raise InvalidJar("Metadados do candidato divergentes do registro.")
    if protected.get("size_bytes") != len(candidate):
        raise InvalidJar("Tamanho do candidato não confere.")
    class_audit = check_candidate_compatibility(original, candidate)
    if draft["module_id"] == "hypeclient" and not class_audit.get("updater_present"):
        raise InvalidJar("Atualizador HYPE Client ausente.")
    return {
        "status": "passed",
        "candidate_sha256": expected,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "checks": {
            "integrity": "passed",
            "fabric_metadata": "passed",
            "classes": "passed",
            "updater": "passed" if draft["module_id"] == "hypeclient" else "not_applicable",
        },
        "entrypoints_checked": class_audit["entrypoints_checked"],
    }


def read_original_for_admin_test(db, draft_id):
    """Admin-gated caller only: read an archived original without publication.

    Never returns a public Storage URL, changes draft status, or puts the
    unprotected bytes into the player-facing update catalog.
    """
    parsed = parse_draft_id(str(draft_id))
    rows = (db.table(TABLE)
            .select("id,module_id,version,status,sha256,storage_path")
            .eq("id", parsed).limit(2).execute().data or [])
    if len(rows) != 1:
        raise InvalidJar("Original de teste nao encontrado.")
    draft = rows[0]
    module_id = draft.get("module_id")
    sha = draft.get("sha256")
    path = draft.get("storage_path")
    if (module_id not in IDS
            or draft.get("status") not in ("aguardando_protecao", "em_teste")
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
            or not isinstance(path, str)
            or not re.fullmatch(rf"{re.escape(module_id)}/[0-9a-f]{{32}}/{sha}\.jar", path)):
        raise InvalidJar("Original indisponivel para teste privado.")
    assert_private_bucket(db.storage)
    raw = db.storage.from_(BUCKET).download(path)
    if not isinstance(raw, bytes):
        raise InvalidJar("Leitura do JAR privado invalida.")
    validate_binary(raw, expected_sha=sha)
    report = inspect_original(raw)
    if (report["module_id"] != module_id
            or report["version"] != draft.get("version")
            or report["sha256"] != sha):
        raise InvalidJar("Arquivo privado nao corresponde a versao registrada.")
    return raw, report


def register_mod_release_routes(bp, is_admin, registrar_log, db=None):
    """Offer admin-only, non-persistent inspection; retain opt-in private staging."""
    staging_enabled = os.getenv("HYPE_MOD_STAGING_ENABLED", "").lower() in ("1", "true", "yes")
    publish_enabled = staging_enabled and os.getenv("HYPE_MOD_PUBLISH_ENABLED", "").lower() in ("1", "true", "yes")
    protected_upload_enabled = staging_enabled and os.getenv("HYPE_MOD_PROTECTED_UPLOAD_ENABLED", "").lower() in ("1", "true", "yes")
    protection_queue_enabled = staging_enabled and os.getenv("HYPE_MOD_PROTECTION_QUEUE_ENABLED", "").lower() in ("1", "true", "yes")
    original_test_download_enabled = staging_enabled and os.getenv(
        "HYPE_MOD_ORIGINAL_TEST_DOWNLOAD_ENABLED", ""
    ).lower() in ("1", "true", "yes")
    # Explicit one-click release to the signed Bootstrap catalogue. This is a
    # public binary channel, opt-in, and never publishes drafts on upload.
    from modules.hype_updates import _auto_client_distribution_enabled
    from modules.hype_auto_signed_catalogue import _simple_publish_enabled
    quick_publish_enabled = (
        staging_enabled and _auto_client_distribution_enabled()
        and _simple_publish_enabled()
        and os.getenv("HYPE_AUTO_REQUIRE_APPROVED_CANDIDATE", "").lower()
        not in ("1", "true", "yes")
    )
    # Explicit independent gate; must never be enabled by ordinary staging.
    private_publish_enabled = publish_enabled and os.getenv("HYPE_MOD_PRIVATE_PUBLISH_ENABLED", "").lower() in ("1", "true", "yes")
    from modules.hype_mod_pilot_scope import pilot_scope_status
    from modules.hype_mod_pilot_original import pilot_original_enabled
    from modules.hype_mod_owner_pilot import owner_pilot_enabled
    @bp.app_template_filter("hype_br_datetime")
    def hype_br_datetime(value):
        """Show upload timestamps in Brazil time, never fabricate missing dates."""
        if not value:
            return "Data não disponível"
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y às %H:%M")
        except (TypeError, ValueError, OverflowError):
            return "Data não disponível"

    # Reuse the site's existing server-side Supabase connection. Staging
    # stays disabled unless explicitly enabled in the Render environment.
    # Never expose a service_key or database credentials to templates or JAR files.
    if not staging_enabled:
        db = None

    def admin_only():
        email = session.get("usuario_email")
        if not email or not is_admin():
            abort(403)
        # O canal individual de teste restringe TODA a Central de Releases,
        # inclusive download do original, upload, revisao e publicacao.
        # A identidade vem exclusivamente da sessao Flask assinada.
        if os.getenv("HYPE_PRIVATE_MOD_ROLLOUT_SCOPE", "off").strip().lower() == "single":
            from modules.hype_mod_pilot_scope import can_account_download_private_mods
            if not can_account_download_private_mods(email):
                abort(403)

    def is_simple_bootstrap_enabled():
        # Dynamic check on POST so changing Render flags cannot silently
        # authorize a publication using stale request-scoped config.
        return (staging_enabled
                and _auto_client_distribution_enabled()
                and _simple_publish_enabled()
                and os.getenv("HYPE_AUTO_REQUIRE_APPROVED_CANDIDATE", "").lower()
                not in ("1", "true", "yes"))

    def is_auto_hypeclient_enabled():
        """Client-only signed Bootstrap activation, independent of the other mods'
        optional manual-publication switch. Never enable a disabled download API.
        """
        return (
            staging_enabled and _auto_client_distribution_enabled()
            and os.getenv("HYPE_AUTO_REQUIRE_APPROVED_CANDIDATE", "").lower()
            not in ("1", "true", "yes")
        )

    def legacy_client_ready():
        """Distinct from the Bootstrap catalogue: verifies the key in Client 10.0.42."""
        from modules.hype_client_legacy_auto import enabled, _signer, LegacyClientUnavailable
        if not enabled():
            return False
        try:
            _signer()
            return True
        except LegacyClientUnavailable:
            return False

    def respond_to_library(draft_id=None, duplicate=False, auto_published=False):
        """Keep legacy HTML forms working; batch UI receives an explicit result."""
        if request.headers.get("X-HYPE-BATCH") == "1":
            from flask import jsonify, get_flashed_messages
            messages = get_flashed_messages(with_categories=True)
            return jsonify({
                "ok": not any(category in ("erro", "error", "danger") for category, _ in messages),
                "messages": [{"type": category, "text": message} for category, message in messages],
                "draft_id": str(draft_id) if draft_id is not None else None,
                "duplicate": duplicate,
                "auto_published": auto_published,
            })
        return redirect(url_for("hype_mod_admin.mod_releases"))

    def load_drafts():
        """Display the actual release blockers without changing publication rules."""
        if db is None:
            return []
        rows = (db.table(TABLE).select(
            "id,module_id,version,status,created_at,sha256,meta,size_bytes,original_filename"
        ).order("created_at", desc=True).limit(100).execute().data or [])
        # Only one eligible row per Fabric ID is actually offered by the
        # signed catalog; historical publication receipts are not live releases.
        # The delete route checks the eligible live version even when legacy
        # public publication is disabled. The UI must use the SAME snapshot,
        # otherwise an active JAR is misleadingly shown as history and the
        # server rejects its deletion for lacking confirm_live_retire.
        # Use exactly the server's live signed/private delivery paths and
        # current site permissions; catalog presence alone is not distribution.
        from modules.hype_mod_distribution_status import distribution_statuses
        distribution = distribution_statuses(db, rows)
        # Mark the newest entry independently of the legacy public catalogue:
        # authenticated mod updates always read the latest private library upload.
        from modules.hype_mod_update_access import MOD_TO_SITE_MODULE
        private_latest_seen = set()
        for row in rows:
            mod_id = row.get("module_id")
            row["private_latest"] = (
                mod_id in MOD_TO_SITE_MODULE and mod_id not in private_latest_seen
            )
            private_latest_seen.add(mod_id)
        for row in rows:
            meta = row.get("meta") or {}
            publication = meta.get("bootstrap_publication")
            live_id, status, reason = distribution.get(
                row.get("module_id"), (None, "pending", "Distribuição não verificada")
            )
            is_active = bool(live_id and str(live_id) == str(row.get("id")))
            if not is_active and not row["private_latest"] and status in ("live", "pilot"):
                status = "replaced"
                reason = "Versão anterior; não é mais oferecida para download"
            elif not is_active and row.get("module_id") in distribution:
                # Even a disabled channel cannot make an older JAR current.
                first_id = next((r["id"] for r in rows if r.get("module_id") == row.get("module_id")), None)
                if first_id is not None and str(row["id"]) != str(first_id):
                    status = "replaced"
                    reason = "Versão anterior; não é mais oferecida para download"
            row["distribution_state"] = status
            row["distribution_label"] = reason
            active = next((r for r in rows if str(r.get("id")) == str(live_id)), None) if live_id else None
            is_redundant = bool(
                isinstance(publication, dict) and active and not is_active
                and active.get("sha256") == row.get("sha256")
                and active.get("version") == row.get("version")
                and row.get("status") in ("aguardando_protecao", "rejeitado")
                and not meta.get("protected") and not meta.get("pilot_original")
                and not meta.get("owner_pilot")
            )
            row["bootstrap_active"] = is_active
            row["bootstrap_history"] = bool(publication) and status == "replaced"
            row["bootstrap_duplicate"] = is_redundant
            candidate = meta.get("protected") or {}
            automatic = meta.get("automatic_review") or {}
            manual = meta.get("manual_review") or {}
            sha = candidate.get("sha256")
            if row.get("status") == "rejeitado":
                step = "Arquivo arquivado como rejeitado — reabra para testar"
            elif meta.get("pilot_original") and pilot_original_enabled():
                step = "Original publicado somente no piloto; protegê-lo antes de distribuir"
            elif not sha:
                step = "JAR armazenado. Disponível para teste privado; distribuição requer aprovação."
            elif automatic.get("status") != "passed" or automatic.get("candidate_sha256") != sha:
                step = "Falta validar a integridade do candidato"
            elif manual.get("candidate_sha256") != sha:
                step = "Falta registrar a aprovação do mesmo candidato"
            elif row.get("status") != "pronto_para_aprovacao":
                step = "Falta concluir a aprovação da versão"
            else:
                step = "Aguardando manifesto assinado e publicação"
            row["release_next_step"] = step
            row["display_name"] = (meta.get("mod_name") or IDS.get(row["module_id"], row["module_id"]))
        return rows

    def load_published_releases():
        """Read status from the immutable release catalogues, not from drafts."""
        if db is None:
            return []
        result = []
        for table_name, channel in (
            ("hype_mod_published_releases", "HYPE Client"),
            ("hype_mod_restricted_releases", "Mods HYPE"),
        ):
            rows = (db.table(table_name).select(
                "module_id,version,release,status,published_at"
            ).eq("status", "published").order(
                "published_at", desc=True
            ).limit(100).execute().data or [])
            for row in rows:
                result.append({**row, "channel_name": channel})
        if pilot_original_enabled():
            for draft in load_drafts():
                pilot = (draft.get("meta") or {}).get("pilot_original") or {}
                if pilot:
                    result.append({
                        "module_id": draft["module_id"],
                        "version": draft["version"],
                        "release": pilot["release"],
                        "status": "published",
                        "published_at": pilot.get("published_at"),
                        "channel_name": "PILOTO ORIGINAL - CONTA UNICA",
                    })
        return result

    def load_test_channels():
        """Owner-only per-module selection for the existing Bootstrap 0.8."""
        if db is None or not pilot_original_enabled(session.get("usuario_email")):
            return []
        from modules.hype_mod_pilot_original import find_pilot_original, pilot_selected_source
        from modules.hype_mod_private_releases import find_private_release
        from modules.hype_mod_update_access import MOD_TO_SITE_MODULE
        try:
            channels = []
            for mod_id in MOD_TO_SITE_MODULE:
                pilot = find_pilot_original(db, mod_id)
                protected = find_private_release(db, mod_id)
                if pilot is None and protected is None:
                    continue
                channels.append({
                    "module_id": mod_id,
                    "original_draft_id": pilot[0]["id"] if pilot else None,
                    "original_release": pilot[1]["release"] if pilot else None,
                    "protected_release": protected[1]["release"] if protected else None,
                    "source": pilot_selected_source(pilot[0]) if pilot else "protected",
                })
            return channels
        except Exception:
            flash("Nao foi possivel conferir os dois canais de teste.", "erro")
            return []

    def load_protection_jobs(drafts):
        """Show queued counts only for currently displayed files.

        Historical jobs without a displayed draft are preserved for audit,
        never silently deleted or counted as actionable mods.
        """
        if db is None:
            return {}, 0
        from modules.hype_mod_protection_queue import jobs_for_drafts
        jobs = jobs_for_drafts(db)
        visible_ids = {str(row["id"]) for row in drafts}
        return (
            {draft_id: job for draft_id, job in jobs.items() if draft_id in visible_ids},
            sum(1 for draft_id in jobs if draft_id not in visible_ids),
        )


    @bp.get("/admin/modulos/releases/arquivo/<draft_id>/baixar")
    def mod_release_library_download(draft_id):
        """Admin-only file download. No releases or Bootstrap catalogues are modified."""
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        try:
            selected_id = parse_draft_id(draft_id)
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,storage_path,original_filename"
            ).eq("id", selected_id).limit(1).execute().data or [])
            if len(rows) != 1:
                abort(404)
            record = rows[0]
            mod_id, sha, path = record.get("module_id"), record.get("sha256"), record.get("storage_path")
            if (not isinstance(mod_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,63}", mod_id)
                    or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
                    or not isinstance(path, str)
                    or not re.fullmatch(
                        rf"{re.escape(mod_id)}/[a-f0-9]{{32}}/{sha}\.jar", path)):
                abort(404)
            assert_private_bucket(db.storage)
            binary = db.storage.from_(BUCKET).download(path)
            validate_binary(binary, expected_sha=sha)
            info = inspect_original(binary)
            if (info["module_id"] != mod_id or info["version"] != record.get("version")
                    or info["size_bytes"] != record.get("size_bytes")):
                abort(404)
        except (InvalidJar, InvalidRelease, ValueError, TypeError, KeyError):
            abort(404)
        except Exception as exc:
            from werkzeug.exceptions import HTTPException
            if isinstance(exc, HTTPException):
                raise
            abort(503)
        from werkzeug.utils import secure_filename
        name = secure_filename(record.get("original_filename") or "") or f"{mod_id}-{sha[:12]}.jar"
        if not name.lower().endswith(".jar"):
            name += ".jar"
        response = send_file(io.BytesIO(binary), mimetype="application/java-archive",
                             as_attachment=True, download_name=name, max_age=0)
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @bp.get("/admin/modulos/releases/arquivo/<draft_id>/analisar")
    def mod_release_library_analyze(draft_id):
        """Admin-only read-only inspection or export of a private library JAR."""
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        from flask import jsonify
        from modules.hype_mod_library_analysis import (
            build_private_analysis_package, report_for_verified_jar,
        )

        try:
            selected_id = parse_draft_id(draft_id)
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,storage_path,original_filename,created_at"
            ).eq("id", selected_id).limit(1).execute().data or [])
            if len(rows) != 1:
                abort(404)
            record = rows[0]
            mod_id = record.get("module_id")
            sha = record.get("sha256")
            path = record.get("storage_path")
            # Never trust user-supplied names or paths as Storage locations.
            if (not isinstance(mod_id, str)
                    or not re.fullmatch(r"[a-z][a-z0-9_-]{1,63}", mod_id)
                    or not isinstance(sha, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", sha)
                    or not isinstance(path, str)
                    or not re.fullmatch(
                        rf"{re.escape(mod_id)}/[a-f0-9]{{32}}/{sha}\.jar", path
                    )):
                abort(404)

            assert_private_bucket(db.storage)
            binary = db.storage.from_(BUCKET).download(path)
            validate_binary(binary, expected_sha=sha)
            inspected = inspect_original(binary)
            if (inspected["module_id"] != mod_id
                    or inspected["version"] != record.get("version")
                    or inspected["size_bytes"] != record.get("size_bytes")):
                abort(404)
            report = report_for_verified_jar(binary, record, inspected)
        except (InvalidJar, InvalidRelease, ValueError, TypeError, KeyError):
            abort(404)
        except Exception as exc:
            from werkzeug.exceptions import HTTPException
            if isinstance(exc, HTTPException):
                raise
            abort(503)

        formato = request.args.get("formato", "json")
        if formato == "json":
            response = jsonify(report)
        elif formato == "pacote":
            data = build_private_analysis_package(binary, report)
            response = send_file(
                io.BytesIO(data), mimetype="application/zip",
                as_attachment=True, download_name=f"{mod_id}-analise-privada.zip",
                max_age=0,
            )
        else:
            abort(400)
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


    @bp.get("/admin/modulos/releases/original-teste/<draft_id>")
    def mod_release_original_test_download(draft_id):
        """Admin-only download for local testing. NEVER a Bootstrap release."""
        admin_only()
        if not original_test_download_enabled or db is None:
            abort(404)
        try:
            raw, report = read_original_for_admin_test(db, draft_id)
        except (InvalidJar, InvalidRelease, ValueError):
            abort(404)
        except Exception:
            abort(503)
        filename = f'{report["module_id"]}-original-teste-{report["sha256"][:12]}.jar'
        response = send_file(
            io.BytesIO(raw), mimetype="application/java-archive",
            as_attachment=True, download_name=filename, max_age=0,
        )
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


    @bp.get("/admin/modulos/releases/protegido-teste/<draft_id>")
    def mod_release_protected_test_download(draft_id):
        """Download ONLY the reviewed candidate for an admin's local game test.

        This endpoint never appears in the public or Bootstrap catalogues.
        """
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        try:
            selected_id = parse_draft_id(draft_id)
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,storage_path,meta"
            ).eq("id", selected_id).limit(1).execute().data or [])
            if not rows or rows[0].get("status") not in ("em_teste", "pronto_para_aprovacao"):
                abort(404)
            draft = rows[0]
            protected = (draft.get("meta") or {}).get("protected") or {}
            sha, path = protected.get("sha256"), protected.get("storage_path")
            if (not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
                    or not isinstance(path, str)
                    or not re.fullmatch(
                        rf"{re.escape(draft['module_id'])}/{re.escape(str(selected_id))}/protected/"
                        rf"[a-f0-9]{{32}}/{sha}\.jar", path)):
                abort(404)
            assert_private_bucket(db.storage)
            original = db.storage.from_(BUCKET).download(draft["storage_path"])
            candidate = db.storage.from_(BUCKET).download(path)
            validate_binary(original, expected_sha=draft["sha256"])
            audit_candidate_pair(original, candidate, draft)
        except (InvalidJar, InvalidRelease, UnsafeBuild, ValueError, KeyError, TypeError):
            abort(404)
        except Exception as exc:
            from werkzeug.exceptions import HTTPException
            if isinstance(exc, HTTPException):
                raise
            abort(503)
        response = send_file(
            io.BytesIO(candidate), mimetype="application/java-archive",
            as_attachment=True,
            download_name=f"{draft['module_id']}-protegido-teste-{sha[:12]}.jar",
            max_age=0,
        )
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @bp.get("/admin/modulos/releases")
    def mod_releases():
        admin_only()
        try:
            drafts = load_drafts()
        except Exception:
            drafts = []
            flash("Não foi possível carregar a biblioteca de mods.", "erro")
        try:
            protection_jobs, _ = load_protection_jobs(drafts)
        except Exception:
            protection_jobs = {}
            # Delete route rechecks jobs and rejects active operations.
        return render_template(
            "admin_hype_mod_releases.html", drafts=drafts,
            protection_jobs=protection_jobs, staging_enabled=staging_enabled,
            quick_publish_enabled=quick_publish_enabled,
            client_auto_publish_ready=(is_auto_hypeclient_enabled() or legacy_client_ready()
                                       or os.getenv("HYPE_UNIVERSAL_UPDATE_ENABLED", "").lower() in ("1","true","yes")),
            report=None, error=None,
        )

    @bp.post("/admin/modulos/releases/analisar")
    def mod_release_inspect():
        """Legacy in-memory inspector; does not upload or publish anything."""
        admin_only()
        file = request.files.get("jar")
        report, error = None, None
        if not file or not (file.filename or "").lower().endswith(".jar"):
            error = "Selecione um arquivo .jar válido."
        else:
            try:
                report = inspect_original(file.stream.read(MAX_UPLOAD + 1))
            except InvalidJar as exc:
                error = str(exc)
        try:
            drafts = load_drafts()
        except Exception:
            drafts = []
        return render_template(
            "admin_hype_mod_releases.html", drafts=drafts,
            protection_jobs={}, staging_enabled=staging_enabled,
            quick_publish_enabled=quick_publish_enabled,
            report=report, error=error,
        )

    @bp.post("/admin/modulos/releases/solicitar-protecao")
    def mod_release_request_protection():
        """Admin-only request. The web request NEVER executes the obfuscator."""
        admin_only()
        if not protection_queue_enabled or db is None:
            abort(404)
        try:
            from modules.hype_mod_protection_queue import queue_protection
            job_id = queue_protection(db, request.form.get("draft_id"), session["usuario_email"])
            if registrar_log:
                registrar_log("solicitar_protecao_jar", "hype_mods", "hype_mod_protection_jobs",
                              str(job_id), {"status": "queued"})
            flash("Protecao solicitada. O original continua privado e nada foi publicado.", "sucesso")
        except (InvalidJar, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Nao foi possivel agendar a protecao. Confira a fila e o banco de dados.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/publicar-bootstrap")
    def mod_release_distribute_bootstrap():
        """One explicit admin action publishes a verified original to Bootstrap.

        This does NOT protect/obfuscate the original. Enabling the channel makes
        the file publicly downloadable, so an affirmative confirmation is required.
        """
        admin_only()
        if db is None or not is_simple_bootstrap_enabled():
            abort(404)
        if request.form.get("confirm_public_distribution") != "yes":
            flash("Confirme a publicação pública do JAR para o Bootstrap.", "erro")
            return respond_to_library()

        try:
            from modules.hype_auto_signed_catalogue import (
                _eligible, _load_signing_key, signed_catalog_for_uploaded_mods,
                verify_auto_catalogue,
            )

            draft_id = parse_draft_id(request.form.get("draft_id"))
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,storage_path,meta,original_filename"
            ).eq("id", draft_id).limit(2).execute().data or [])
            if len(rows) != 1:
                raise ValueError("JAR não encontrado.")
            row = rows[0]
            if row.get("status") == "rejeitado":
                raise ValueError("Não é permitido publicar um JAR rejeitado.")
            if row.get("module_id") in ("hypebootstrap", "hypeegg"):
                raise ValueError("Este mod não pode ser publicado pelo catálogo comum.")
            from modules.hype_auto_signed_catalogue import latest_uploaded_mods
            currently_active = next(
                (item for item in latest_uploaded_mods(db)
                 if item["module_id"] == row["module_id"]), None,
            )
            if (currently_active and currently_active["sha256"] == row["sha256"]
                    and currently_active["version"] == row["version"]):
                flash("Este mesmo JAR já está ativo no Bootstrap. Não foi criada outra publicação.", "sucesso")
                return respond_to_library()
            # Use the existing strict Fabric/metadata/storage rules. During
            # publication, _eligible also requires the explicit receipt; check
            # against the validated, in-memory release row with that receipt.
            sha = row.get("sha256")
            publication = {
                "source": "original",
                "module_id": row.get("module_id"),
                "version": row.get("version"),
                "sha256": sha,
                "published_by": session["usuario_email"],
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
            meta = dict(row.get("meta") or {})
            meta["bootstrap_publication"] = publication
            if not _eligible(dict(row, meta=meta)):
                raise ValueError("JAR não elegível para o catálogo do Bootstrap.")
            # Verify the exact private bytes before marking this version public.
            assert_private_bucket(db.storage)
            raw = db.storage.from_(BUCKET).download(row["storage_path"])
            validate_binary(raw, expected_sha=sha)
            report = inspect_original(raw)
            if (report["module_id"] != row["module_id"]
                    or report["version"] != row["version"]
                    or report["size_bytes"] != row["size_bytes"]):
                raise ValueError("O JAR no armazenamento não corresponde ao registro.")
            # Fail before DB mutation if the Render private key cannot sign.
            _load_signing_key()
            written = (db.table(TABLE).update({"meta": meta})
                       .eq("id", draft_id).eq("status", row["status"])
                       .eq("sha256", sha).execute().data or [])
            if not written:
                raise ValueError("Esta versão mudou; atualize a página e tente novamente.")
            if registrar_log:
                try:
                    registrar_log("publicar_mod_bootstrap", "hype_mods", TABLE,
                                  str(draft_id),
                                  {"module_id": row["module_id"], "sha256": sha,
                                   "source": "original"})
                except Exception:
                    pass  # Release integrity never depends on audit-log uptime.
            signed = verify_auto_catalogue(signed_catalog_for_uploaded_mods(db))
            current = next((m for m in signed["mods"]
                            if m["id"] == row["module_id"]), None)
            if current is None or current["sha256"] != sha:
                flash(
                    "A publicação foi registrada, mas o catálogo ainda não "
                    "mostra este JAR. Confira os canais e a assinatura.", "erro",
                )
            else:
                flash(
                    f"{row['module_id']} publicado no catálogo do Bootstrap! "
                    "O jogador receberá a atualização na próxima verificação "
                    "e a instalará depois de fechar o Minecraft.", "sucesso",
                )
        except (InvalidJar, InvalidRelease, ValueError) as exc:
            flash(str(exc) or "Não foi possível publicar este JAR.", "erro")
        except Exception:
            from flask import current_app
            current_app.logger.exception("Falha ao publicar JAR no Bootstrap")
            flash("A publicação não pôde ser confirmada no catálogo assinado.", "erro")
        return respond_to_library()

    def auto_client_publication(report, binary, filename, storage_path):
        """Validate and prepare the HYPE Client public signed-catalogue receipt.

        This path is explicitly restricted to the universal HYPE Client and the
        already-enabled public Bootstrap channel. It does NOT activate the
        separate offline-signed legacy HYPE Client /manifest.properties route.
        """
        if report["module_id"] != "hypeclient" or not is_auto_hypeclient_enabled():
            return None
        if report["compatibility"].get("minecraft") != "1.21.1":
            raise InvalidJar(
                "HYPE Client não ativado: fabric.mod.json deve exigir Minecraft 1.21.1."
            )
        # More than ZIP integrity: reject missing updater/entrypoints/resources.
        check_fabric_classes(binary)
        from modules.hype_auto_signed_catalogue import _eligible, _load_signing_key
        _load_signing_key()  # Must match the public key pinned in Bootstrap.
        publication = {
            "source": "original", "module_id": "hypeclient",
            "version": report["version"], "sha256": report["sha256"],
            "published_by": session["usuario_email"],
            "published_at": datetime.now(timezone.utc).isoformat(),
        }
        # Validate EXACTLY the fields that the existing signed catalogue uses
        # before touching the old working release or making this new one public.
        candidate = {
            "module_id": "hypeclient", "version": report["version"],
            "sha256": report["sha256"], "size_bytes": report["size_bytes"],
            "storage_path": storage_path, "original_filename": filename,
            "status": "aguardando_protecao",
            "meta": {"library_upload": True, "bootstrap_publication": publication},
        }
        if not _eligible(candidate):
            raise InvalidJar(
                "HYPE Client não elegível para publicação automática. "
                "Confira versão, tamanho e metadados Fabric."
            )
        return publication

    def verify_auto_client_live(draft_id, report):
        """Verify the signed index and exact downloadable binary after saving."""
        from modules.hype_auto_signed_catalogue import (
            signed_catalog_for_uploaded_mods, verify_auto_catalogue,
            uploaded_mod_binary,
        )
        verified = verify_auto_catalogue(signed_catalog_for_uploaded_mods(db))
        active = next(
            (m for m in verified["mods"] if m["id"] == "hypeclient"), None,
        )
        if (not active or active["sha256"] != report["sha256"]
                or active["version"] != report["version"]
                or uploaded_mod_binary(db, "hypeclient", report["sha256"]) is None):
            raise InvalidJar(
                "O novo HYPE Client não apareceu no catálogo assinado. "
                "A versão anterior deve ser preservada."
            )

    @bp.post("/admin/modulos/releases/upload")
    def mod_release_upload():
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        file = request.files.get("jar")
        if not file or not (file.filename or "").lower().endswith(".jar"):
            flash("Escolha um arquivo .jar.", "erro")
            return respond_to_library()
        raw = file.stream.read(MAX_UPLOAD + 1)
        try:
            report = inspect_original(raw)
        except InvalidJar as exc:
            flash(str(exc), "erro")
            return respond_to_library()
        # Explicit private replacement: fail closed if the uploaded JAR has a
        # different Fabric ID or this module has no authenticated delivery path.
        # This NEVER opts in to the public Bootstrap catalogue.
        replace_id = (request.form.get("replace_module_id") or "").strip()
        if replace_id:
            from modules.hype_mod_update_access import MOD_TO_SITE_MODULE
            if (replace_id not in MOD_TO_SITE_MODULE
                    or report["module_id"] != replace_id):
                flash("Substituição recusada: o JAR precisa ser do mesmo mod autorizado.", "erro")
                return respond_to_library()
            filename = file.filename or ""
            if ("/" in filename or "\\" in filename
                    or not filename.lower().endswith(".jar")):
                flash("Nome de arquivo inválido para substituição.", "erro")
                return respond_to_library()
            # Validate the exact constraints of the private authenticated
            # catalogue *before* superseding the currently working upload.
            from modules.hype_signed_release import VERSION as SIGNED_VERSION
            if not SIGNED_VERSION.fullmatch(report["version"]):
                flash("A versão do JAR não é compatível com o atualizador privado. Corrija fabric.mod.json.", "erro")
                return respond_to_library()
            try:
                known = (db.table(TABLE).select("id").eq("module_id", replace_id)
                         .limit(1).execute().data or [])
            except Exception:
                flash("Não foi possível consultar os arquivos anteriores. Tente novamente.", "erro")
                return respond_to_library()
            if not known:
                flash("Mod não encontrado na biblioteca. Use Enviar JAR.", "erro")
                return respond_to_library()
            # The authenticated delivery API signs metadata using this key.
            # Do not supersede a working release if new metadata cannot be signed.
            try:
                from modules.hype_auto_signed_catalogue import _load_signing_key
                _load_signing_key()
            except Exception:
                from flask import current_app
                current_app.logger.warning(
                    "Assinatura do catalogo privado indisponivel na substituicao do mod %s",
                    replace_id,
                )
                flash("A assinatura privada do servidor está indisponível. A versão atual foi preservada. Verifique a configuração no Render.", "erro")
                return respond_to_library()
        # A normal drag-and-drop replacement must be checked just like the
        # explicit "Substituir JAR" action. Otherwise an unsigned newest upload
        # could replace the active role-gated release and break downloads.
        from modules.hype_mod_update_access import MOD_TO_SITE_MODULE
        from modules.hype_mod_pilot_scope import pilot_scope_status
        def switch(name):
            return os.getenv(name, "").strip().lower() in ("1", "true", "yes")
        private_role_update = (
            report["module_id"] in MOD_TO_SITE_MODULE
            and switch("HYPE_AUTH_MOD_ENTITLEMENTS_ENABLED")
            and switch("HYPE_PRIVATE_MOD_DOWNLOADS_ENABLED")
            and switch("HYPE_PRIVATE_LIBRARY_UPDATES_ENABLED")
            and pilot_scope_status() in ("clan_ready", "single_ready")
        )
        if private_role_update:
            try:
                from modules.hype_signed_release import VERSION as SIGNED_VERSION
                from modules.hype_auto_signed_catalogue import _load_signing_key
                if not SIGNED_VERSION.fullmatch(report["version"]):
                    raise InvalidJar("Versão Fabric incompatível com a atualização assinada.")
                _load_signing_key()
            except Exception:
                flash("Este mod não foi substituído: a assinatura privada ou a versão Fabric está inválida. A versão anterior foi preservada.", "erro")
                return respond_to_library()
        # Universal Client/Bootstrap feed: a valid admin upload IS the publication.
        # Keep the separate role-gated private distribution unchanged.
        from modules.hype_universal_feed import _enabled as universal_enabled
        universal_update = (report["module_id"] in ("hypeclient", "hypebootstrap")
                            and universal_enabled())
        if universal_update:
            try:
                from modules.hype_auto_signed_catalogue import _load_signing_key
                _load_signing_key()
            except Exception:
                flash("Assinatura universal do Bootstrap/Client indisponível no Render. "
                      "Nenhum JAR substituído.", "erro")
                return respond_to_library()
        # On existing Bootstrap 1.9.6, Client updates use the Client's separate
        # legacy manifest. Refuse to accept a "published" upload if its signing
        # key is absent or incompatible with the already-installed Client.
        from modules.hype_client_legacy_auto import enabled as legacy_enabled
        legacy_client = (report["module_id"] == "hypeclient" and legacy_enabled()
                         and not universal_update)
        if legacy_client and not legacy_client_ready():
            flash("O atualizador do HYPE Client não pode assinar esta versão. "
                  "A chave legada correspondente ao Client instalado precisa "
                  "ser configurada no Render; o arquivo ativo foi preservado.", "erro")
            return respond_to_library()
        # The separate Bootstrap public catalogue is still optional; never
        # silently enable it or expose restricted modules.
        auto_client = (report["module_id"] == "hypeclient"
                       and not legacy_client and not universal_update and is_auto_hypeclient_enabled())
        auto_receipt = None
        if auto_client:
            try:
                path_preview = f'{report["module_id"]}/{uuid4().hex}/{report["sha256"]}.jar'
                auto_receipt = auto_client_publication(
                    report, raw, file.filename or "", path_preview
                )
            except (InvalidJar, UnsafeBuild, InvalidRelease, ValueError) as exc:
                flash("HYPE Client não enviado: " + str(exc)
                      + " A versão em distribuição foi preservada.", "erro")
                return respond_to_library()
            except Exception:
                flash(
                    "Assinatura do HYPE Client indisponível. "
                    "A versão ativa foi preservada; confira as chaves no Render.", "erro",
                )
                return respond_to_library()
        # Do not archive another exact copy of the same Fabric mod binary.
        # A new hash is an actual update, even if the version string is equal.
        try:
            previous = (db.table(TABLE)
                        .select("id,module_id,version,sha256,status,meta,storage_path,size_bytes,original_filename")
                        .order("created_at", desc=True).limit(1000)
                        .execute().data or [])
            existing = next(
                (row for row in previous
                 if row.get("module_id") == report["module_id"]
                 and row.get("sha256") == report["sha256"]
                 and row.get("version") == report["version"]
                 and row.get("status") != "rejeitado"), None,
            )
        except Exception:
            flash("Não foi possível conferir arquivos existentes. Nenhum novo registro criado.", "erro")
            return respond_to_library()
        if existing:
            if universal_update:
                # Re-upload the newest retired exact JAR to restore distribution.
                newest = next((r for r in previous if r.get("module_id") == report["module_id"]), None)
                if not newest or str(newest["id"]) != str(existing["id"]):
                    flash("Este é um JAR histórico. Para ativar, envie a versão desejada "
                          "com novo conteúdo.", "erro")
                    return respond_to_library(draft_id=existing["id"], duplicate=True)
                old_meta = dict(existing.get("meta") or {})
                try:
                    assert_private_bucket(db.storage)
                    stored = db.storage.from_(BUCKET).download(existing["storage_path"])
                    validate_binary(stored, expected_sha=report["sha256"])
                    if stored != raw:
                        raise InvalidJar("Arquivo armazenado diferente do original enviado.")
                    new_meta = dict(old_meta, library_upload=True)
                    new_meta.pop("private_library_retired", None)
                    new_meta.pop("bootstrap_retired", None)
                    written = (db.table(TABLE).update({"meta": new_meta})
                               .eq("id", existing["id"]).eq("sha256", report["sha256"])
                               .eq("status", existing["status"]).execute().data or [])
                    if len(written) != 1:
                        raise InvalidJar("Arquivo alterado durante o envio.")
                    from modules.hype_universal_feed import _latest as universal_latest, _bytes as universal_bytes
                    active = universal_latest(db, report["module_id"])
                    if str(active["id"]) != str(existing["id"]):
                        raise InvalidJar("O arquivo reativado não é a versão ativa.")
                    universal_bytes(db, active)
                except Exception:
                    try:
                        db.table(TABLE).update({"meta": old_meta}).eq(
                            "id", existing["id"]).eq("sha256", report["sha256"]).execute()
                    except Exception:
                        pass
                    flash("Não foi possível reativar no feed universal assinado. "
                          "A versão anterior foi preservada.", "erro")
                    return respond_to_library(draft_id=existing["id"], duplicate=True)
                flash("JAR universal reativado automaticamente: "+report["module_id"], "sucesso")
                return respond_to_library(draft_id=existing["id"], duplicate=True,
                                          auto_published=True)
            if auto_client:
                # Re-sending an archived HYPE Client activates that exact file
                # without forcing another upload or creating duplicate storage.
                old_meta = dict(existing.get("meta") or {})
                if not old_meta.get("library_upload"):
                    flash("Este JAR antigo não é um upload elegível para o catálogo.", "erro")
                    return respond_to_library()
                try:
                    assert_private_bucket(db.storage)
                    stored = db.storage.from_(BUCKET).download(existing["storage_path"])
                    validate_binary(stored, expected_sha=report["sha256"])
                    if stored != raw:
                        raise InvalidJar("A cópia privada existente não confere com o envio.")
                    updated_meta = dict(old_meta, bootstrap_publication=auto_receipt)
                    written = (db.table(TABLE).update({"meta": updated_meta})
                               .eq("id", existing["id"]).eq("sha256", report["sha256"])
                               .eq("status", existing["status"]).execute().data or [])
                    if len(written) != 1:
                        raise InvalidJar("O arquivo mudou; tente novamente.")
                    try:
                        verify_auto_client_live(existing["id"], report)
                    except Exception:
                        db.table(TABLE).update({"meta": old_meta}).eq(
                            "id", existing["id"]
                        ).eq("sha256", report["sha256"]).execute()
                        raise
                except Exception:
                    from flask import current_app
                    current_app.logger.exception("Falha ao reativar HYPE Client existente")
                    flash("Não foi possível confirmar a ativação do HYPE Client. "
                          "Confira o catálogo; a versão anterior foi preservada.", "erro")
                    return respond_to_library()
                flash(
                    "HYPE Client existente ativado automaticamente no catálogo "
                    "assinado do Bootstrap. Não foi necessário reenviar o arquivo. "
                    "O canal legado de atualizações continua independente.", "sucesso",
                )
                return respond_to_library(
                    draft_id=existing["id"], duplicate=True, auto_published=True
                )
            if legacy_client:
                from modules.hype_client_legacy_auto import signed_current
                # Explicit re-upload of the newest, previously retired Client
                # is a publication decision: restore it only after exact-byte
                # verification. Never silently restore an older withdrawn JAR.
                newest = next(
                    (item for item in previous if item.get("module_id") == "hypeclient"), None
                )
                if newest is None or str(newest["id"]) != str(existing["id"]):
                    flash("Este JAR é uma versão antiga. Envie um novo HYPE Client.", "erro")
                    return respond_to_library(draft_id=existing["id"], duplicate=True)
                old_meta = dict(existing.get("meta") or {})
                try:
                    assert_private_bucket(db.storage)
                    stored = db.storage.from_(BUCKET).download(existing["storage_path"])
                    validate_binary(stored, expected_sha=report["sha256"])
                    if stored != raw:
                        raise InvalidJar("O JAR guardado não corresponde ao reenvio.")
                    if not old_meta.get("library_upload") or (
                            old_meta.get("bootstrap_retired")
                            or old_meta.get("private_library_retired")):
                        restored_meta = dict(old_meta, library_upload=True)
                        restored_meta.pop("bootstrap_retired", None)
                        restored_meta.pop("private_library_retired", None)
                        written = (db.table(TABLE).update({"meta": restored_meta})
                                   .eq("id", existing["id"]).eq("sha256", report["sha256"])
                                   .eq("status", existing["status"]).execute().data or [])
                        if len(written) != 1:
                            raise InvalidJar("O arquivo mudou; tente novamente.")
                    active, _release, _manifest = signed_current(db)
                    if str(active["id"]) != str(existing["id"]):
                        raise InvalidJar("O HYPE Client enviado não ficou ativo.")
                except Exception:
                    try:
                        db.table(TABLE).update({"meta": old_meta}).eq(
                            "id", existing["id"]
                        ).eq("sha256", report["sha256"]).execute()
                    except Exception:
                        from flask import current_app
                        current_app.logger.exception("Falha ao restaurar metadados do Client")
                    flash("Não foi possível ativar este HYPE Client no canal "
                          "compatível. A versão anterior foi preservada.", "erro")
                    return respond_to_library(draft_id=existing["id"], duplicate=True)
                flash("HYPE Client verificado e ativado na distribuição compatível. "
                      "Nenhum JAR duplicado foi criado.", "sucesso")
                return respond_to_library(
                    draft_id=existing["id"], duplicate=True, auto_published=True,
                )
            flash(
                "Este arquivo já está na biblioteca. Nenhum arquivo foi apagado ou alterado. "
                "Para atualizar, envie um JAR com conteúdo diferente.",
                "sucesso",
            )
            return respond_to_library(draft_id=existing["id"], duplicate=True)
        path = f'{report["module_id"]}/{uuid4().hex}/{report["sha256"]}.jar'
        uploaded = False
        uploaded_draft_id = None
        auto_client_verified = False
        private_role_verified = False
        try:
            assert_private_bucket(db.storage)
            db.storage.from_(BUCKET).upload(
                path=path, file=raw,
                file_options={"content-type": "application/java-archive", "upsert": "false"},
            )
            uploaded = True
            # No protection or advanced class analysis during a simple upload.
            # Strict Fabric/ZIP/CRC validation was already done by inspect_original.
            # The release pipeline still performs full checks before distribution.
            static_audit = {"status": "not_requested"}
            new_meta = {
                "has_mixins": report["has_mixins"],
                "requires_client": report["requires_client"],
                "compatibility": report["compatibility"],
                "static_audit": static_audit,
                "library_upload": True, "mod_name": report["name"],
            }
            if auto_receipt is not None:
                new_meta["bootstrap_publication"] = auto_receipt
            saved = db.table(TABLE).insert({
                "module_id": report["module_id"], "version": report["version"],
                "sha256": report["sha256"], "size_bytes": report["size_bytes"],
                "original_filename": (file.filename or "")[:200], "storage_path": path,
                "uploaded_by": session["usuario_email"], "status": "aguardando_protecao",
                "meta": new_meta,
            }).execute()
            uploaded_draft_id = (saved.data or [{}])[0].get("id")
            if private_role_update:
                from modules.hype_mod_library_distribution import (
                    find_latest_library_upload, read_library_original,
                )
                private_active = find_latest_library_upload(db, report["module_id"])
                if (private_active is None
                        or uploaded_draft_id is None
                        or str(private_active[0]["id"]) != str(uploaded_draft_id)
                        or private_active[1]["sha256"] != report["sha256"]):
                    raise InvalidJar("Novo arquivo privado não assumiu a versão atual.")
                read_library_original(db, private_active[0])
                private_role_verified = True
            if universal_update:
                from modules.hype_universal_feed import _latest as universal_latest, _bytes as universal_bytes
                from modules.hype_universal_feed import _canonical as universal_canonical
                active = universal_latest(db, report["module_id"])
                if (uploaded_draft_id is None
                        or str(active["id"]) != str(uploaded_draft_id)
                        or active["sha256"] != report["sha256"]):
                    raise InvalidJar("JAR universal novo não ficou ativo no feed.")
                universal_bytes(db, active)
                # Fail before reporting success if signing is unavailable.
                from modules.hype_auto_signed_catalogue import _load_signing_key
                _load_signing_key().sign(universal_canonical(active))
            if legacy_client:
                from modules.hype_client_legacy_auto import signed_current
                if uploaded_draft_id is None:
                    raise InvalidJar("Sem ID do novo HYPE Client.")
                active, _number, _signed = signed_current(db)
                if (str(active.get("id")) != str(uploaded_draft_id)
                        or active["sha256"] != report["sha256"]):
                    raise InvalidJar("O novo HYPE Client não ficou ativo no atualizador.")
            if auto_client:
                if uploaded_draft_id is None:
                    raise InvalidJar("O servidor não retornou o registro do novo HYPE Client.")
                try:
                    verify_auto_client_live(uploaded_draft_id, report)
                    auto_client_verified = True
                except Exception:
                    # Never leave a failed candidate marked as distributed. A
                    # failed post-insert check must not replace the last good JAR.
                    db.table(TABLE).update({
                        "meta": dict(new_meta, bootstrap_publication=None),
                    }).eq("id", uploaded_draft_id).eq("sha256", report["sha256"]).execute()
                    raise
            if registrar_log:
                try:
                    registrar_log("upload_jar_biblioteca", "hype_mods", TABLE,
                                  (saved.data or [{}])[0].get("id"),
                                  {"modulo": report["module_id"], "sha256": report["sha256"]})
                except Exception:
                    # Logging is best-effort; a saved private upload must not
                    # be rolled back merely because audit logging is unavailable.
                    pass
            if protection_queue_enabled and request.form.get("solicitar_protecao") == "yes":
                # Opção legada explicitamente solicitada; nunca enfileirar upload comum.
                # Enfileira automaticamente apenas depois do upload privado e
                # do registro do draft. Falha na fila nao apaga o original.
                try:
                    from modules.hype_mod_protection_queue import queue_after_upload
                    job_id = queue_after_upload(
                        db, (saved.data or [None])[0],
                        session["usuario_email"], enabled=True,
                    )
                except Exception:
                    flash(
                        "Original guardado em privado, mas a fila de proteção falhou. "
                        "Use 'Solicitar proteção' para tentar novamente.",
                        "erro",
                    )
                else:
                    if registrar_log:
                        try:
                            registrar_log(
                                "solicitar_protecao_jar_automatica", "hype_mods",
                                "hype_mod_protection_jobs", str(job_id),
                                {"status": "queued", "module_id": report["module_id"]},
                            )
                        except Exception:
                            pass  # Falha de log nao reverte o upload nem a fila.
                    flash(
                        "Original guardado em privado e enviado automaticamente "
                        "para a fila. Ainda NÃO foi ofuscado ou publicado.",
                        "sucesso",
                    )
            elif private_role_verified:
                flash(f"{report['module_id']} {report['version']} pronto no canal privado assinado. A versão anterior saiu do catálogo; somente cargos autorizados receberão o mod.", "sucesso")
            elif universal_update:
                flash(f"{report['module_id']} {report['version']} ativo para atualizações "
                      "universais assinadas ao fechar o Minecraft.", "sucesso")
            elif legacy_client:
                flash(f"HYPE Client {report['version']} ativado no atualizador "
                      "já instalado nos jogadores. Download validado; "
                      "substituição após fechar o Minecraft.", "sucesso")
            elif auto_client:
                flash(
                    f"HYPE Client {report['version']} ativado automaticamente no catálogo "
                    "assinado do Bootstrap! O JAR anterior foi preservado. "
                    "O atualizador legado do HYPE Client é um canal separado.",
                    "sucesso",
                )
            else:
                flash(f"Arquivo recebido! {report['name']} · {report['version']} guardado na biblioteca privada. Nenhuma atualização foi publicada.", "sucesso")
        except Exception:
            from flask import current_app
            current_app.logger.exception("Falha ao armazenar ou ativar JAR HYPE")
            # Clean the saved draft as well as the storage object. Otherwise a
            # failed publication looks like a duplicate on the next upload.
            if uploaded_draft_id is not None:
                try:
                    db.table(TABLE).delete().eq("id", uploaded_draft_id).eq(
                        "sha256", report["sha256"]
                    ).execute()
                except Exception:
                    current_app.logger.exception(
                        "Limpeza pendente de draft após falha na ativação HYPE"
                    )
            if uploaded:
                try:
                    db.storage.from_(BUCKET).remove([path])
                except Exception:
                    current_app.logger.exception(
                        "Limpeza pendente de JAR após falha na ativação HYPE"
                    )
            uploaded_draft_id = None
            flash(
                "Falha ao armazenar ou confirmar a ativação do JAR. "
                "A versão anterior não foi retirada da distribuição.",
                "erro",
            )
        return respond_to_library(
            draft_id=uploaded_draft_id,
            auto_published=(auto_client_verified or private_role_verified or
                            (universal_update and uploaded_draft_id is not None) or
                            (legacy_client and uploaded_draft_id is not None)),
        )


    @bp.post("/admin/modulos/releases/protegido")
    def mod_release_protected_upload():
        """Stage a separately built candidate, never an automatically published JAR."""
        admin_only()
        if not protected_upload_enabled or db is None:
            abort(404)
        path = None
        try:
            draft_id = parse_draft_id(request.form.get("draft_id"))
            file = request.files.get("jar")
            if not file or not (file.filename or "").lower().endswith(".jar"):
                raise InvalidJar("Escolha um build protegido .jar.")
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,original_filename,storage_path,meta"
            ).eq("id", draft_id).limit(1).execute().data or [])
            if not rows:
                abort(404)
            draft = rows[0]
            # Quick upload can transition a pending original to test in one
            # guarded operation. Never race a protection worker for the same JAR.
            if draft["status"] not in ("aguardando_protecao", "em_teste"):
                raise InvalidJar("O original precisa estar pendente ou em teste.")
            if (draft.get("meta") or {}).get("protected"):
                raise InvalidJar("Já existe um candidato neste registro. Crie um novo rascunho para outro JAR, preservando o histórico.")
            if draft["status"] == "aguardando_protecao" and protection_queue_enabled:
                from modules.hype_mod_protection_queue import JOBS
                jobs = (db.table(JOBS).select("status")
                        .eq("draft_id", str(draft_id)).limit(1).execute().data or [])
                if jobs and jobs[0].get("status") in ("queued", "running"):
                    raise InvalidJar("O original já está na fila de proteção. Aguarde o worker terminar.")
            assert_private_bucket(db.storage)
            original = db.storage.from_(BUCKET).download(draft["storage_path"])
            validate_binary(original, expected_sha=draft["sha256"])
            raw = file.stream.read(MAX_UPLOAD + 1)
            report = inspect_original(raw)
            check_candidate_compatibility(original, raw)
            if (report["module_id"], report["version"]) != (draft["module_id"], draft["version"]):
                raise InvalidJar("O build deve ter o mesmo módulo e versão do original.")
            path = f'{report["module_id"]}/{draft_id}/protected/{uuid4().hex}/{report["sha256"]}.jar'
            db.storage.from_(BUCKET).upload(
                path=path, file=raw,
                file_options={"content-type": "application/java-archive", "upsert": "false"},
            )
            try:
                meta = dict(draft.get("meta") or {})
                meta["protected"] = {
                    "storage_path": path, "sha256": report["sha256"],
                    "size_bytes": report["size_bytes"], "static_audit": "passed",
                    "obfuscation_verified": False,
                    "received_at": datetime.now(timezone.utc).isoformat(),
                }
                meta["automatic_review"] = audit_candidate_pair(
                    original, raw, {**draft, "meta": meta}
                )
                meta.pop("manual_review", None)
                saved = (db.table(TABLE).update({"meta": meta, "status": "em_teste"})
                         .eq("id", draft_id).eq("status", draft["status"]).execute())
                if not saved.data:
                    raise RuntimeError("Registro alterado durante o envio.")
            except Exception:
                db.storage.from_(BUCKET).remove([path])
                raise
            if registrar_log:
                try:
                    registrar_log("upload_jar_protected_candidate", "hype_mods", TABLE, draft_id,
                                  {"sha256": report["sha256"]})
                except Exception:
                    pass
            flash("Build candidato guardado e verificado. A ofuscação e o teste em jogo ainda precisam ser validados.", "sucesso")
        except (InvalidJar, UnsafeBuild, InvalidRelease, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Falha no armazenamento do build candidato. Confira o bucket e as permissões.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))



    @bp.post("/admin/modulos/releases/vincular-existente")
    def mod_release_link_existing():
        """Reuse an already archived candidate, copying it to a private protected path.

        This is a safe *linking* operation, NOT an obfuscator. Both input records
        stay immutable, and a candidate can never be published without Minecraft
        review plus a valid Ed25519-signed manifest.
        """
        admin_only()
        if not protected_upload_enabled or db is None:
            abort(404)
        path = None
        try:
            draft_id = parse_draft_id(request.form.get("draft_id"))
            source_id = parse_draft_id(request.form.get("source_id"))
            if draft_id == source_id:
                raise InvalidJar("O candidato e o original devem ser arquivos diferentes.")
            target_rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,storage_path,meta"
            ).eq("id", draft_id).limit(1).execute().data or [])
            source_rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,storage_path,meta"
            ).eq("id", source_id).limit(1).execute().data or [])
            if not target_rows or not source_rows:
                raise InvalidJar("Original ou candidato armazenado nao encontrado.")
            draft, source = target_rows[0], source_rows[0]
            if draft["status"] != "em_teste":
                raise InvalidJar("Escolha um original que esteja em teste.")
            if (draft.get("meta") or {}).get("protected"):
                raise InvalidJar("Esse original ja tem um candidato. Crie outro rascunho.")
            if source["status"] not in ("aguardando_protecao", "em_teste"):
                raise InvalidJar("O arquivo candidato selecionado nao esta disponivel.")
            if (source.get("meta") or {}).get("protected"):
                raise InvalidJar("Escolha um arquivo simples, sem candidato vinculado.")
            if (source["module_id"], source["version"]) != (draft["module_id"], draft["version"]):
                raise InvalidJar("O candidato deve ter o mesmo modulo e versao do original.")
            if source["sha256"] == draft["sha256"]:
                raise InvalidJar("O candidato e identico ao original. Nenhuma protecao detectavel.")

            assert_private_bucket(db.storage)
            original = db.storage.from_(BUCKET).download(draft["storage_path"])
            candidate = db.storage.from_(BUCKET).download(source["storage_path"])
            validate_binary(original, expected_sha=draft["sha256"])
            validate_binary(candidate, expected_sha=source["sha256"])
            report = inspect_original(candidate)
            if (report["module_id"], report["version"]) != (draft["module_id"], draft["version"]):
                raise InvalidJar("Metadados Fabric do candidato divergentes.")
            check_candidate_compatibility(original, candidate)
            path = (f'{report["module_id"]}/{draft_id}/protected/'
                    f'{uuid4().hex}/{report["sha256"]}.jar')
            db.storage.from_(BUCKET).upload(
                path=path, file=candidate,
                file_options={"content-type": "application/java-archive", "upsert": "false"},
            )
            try:
                meta = dict(draft.get("meta") or {})
                meta["protected"] = {
                    "storage_path": path,
                    "sha256": report["sha256"],
                    "size_bytes": report["size_bytes"],
                    "static_audit": "passed",
                    "obfuscation_verified": False,
                    "received_at": datetime.now(timezone.utc).isoformat(),
                    "source_draft_id": str(source_id),
                }
                meta["automatic_review"] = audit_candidate_pair(
                    original, candidate, {**draft, "meta": meta}
                )
                meta.pop("manual_review", None)
                saved = (db.table(TABLE).update({"meta": meta})
                         .eq("id", draft_id).eq("status", "em_teste").execute())
                if not saved.data:
                    raise RuntimeError("A versao mudou. Atualize a pagina.")
            except Exception:
                db.storage.from_(BUCKET).remove([path])
                raise
            if registrar_log:
                try:
                    registrar_log("vincular_jar_protegido_armazenado", "hype_mods", TABLE, draft_id,
                                  {"candidate_sha256": report["sha256"],
                                   "source_draft_id": str(source_id)})
                except Exception:
                    pass
            flash("Candidato armazenado vinculado e verificado. Ainda falta testar no Minecraft e aprovar.", "sucesso")
        except (InvalidJar, InvalidRelease, UnsafeBuild, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Falha ao vincular o arquivo. Nada foi publicado.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/verificar")
    def mod_release_verify():
        """Re-run static checks against private stored bytes; no Minecraft runtime execution."""
        admin_only()
        if not protected_upload_enabled or db is None:
            abort(404)
        try:
            draft_id = parse_draft_id(request.form.get("draft_id"))
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,storage_path,meta"
            ).eq("id", draft_id).limit(1).execute().data or [])
            if not rows:
                raise ValueError("Rascunho não encontrado.")
            draft = rows[0]
            if draft["status"] != "em_teste":
                raise ValueError("Somente versões em teste podem ser verificadas novamente.")
            meta = dict(draft.get("meta") or {})
            protected = meta.get("protected") or {}
            if not protected.get("storage_path"):
                raise ValueError("Registre o JAR candidato antes da verificação.")
            assert_private_bucket(db.storage)
            original = db.storage.from_(BUCKET).download(draft["storage_path"])
            candidate = db.storage.from_(BUCKET).download(protected["storage_path"])
            report = audit_candidate_pair(original, candidate, draft)
            meta["automatic_review"] = report
            meta.pop("manual_review", None)
            saved = (db.table(TABLE).update({"meta": meta})
                     .eq("id", draft_id).eq("status", "em_teste").execute())
            if not saved.data:
                raise ValueError("A versão mudou durante a verificação. Atualize a página.")
            if registrar_log:
                registrar_log("verificar_jar_candidato", "hype_mods", TABLE, draft_id,
                              {"sha256": report["candidate_sha256"], "resultado": "passed"})
            flash("Verificações estáticas passaram. Falta confirmar os testes dentro do Minecraft.", "sucesso")
        except (InvalidJar, UnsafeBuild, InvalidRelease, ValueError, RuntimeError) as exc:
            # A failed recheck must never leave an older passing report trusted.
            if "draft" in locals() and draft.get("status") == "em_teste":
                try:
                    meta = dict(draft.get("meta") or {})
                    meta["automatic_review"] = {
                        "status": "failed",
                        "candidate_sha256": (meta.get("protected") or {}).get("sha256"),
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                        "reason": str(exc)[:300],
                    }
                    meta.pop("manual_review", None)
                    db.table(TABLE).update({"meta": meta}).eq("id", draft_id).eq("status", "em_teste").execute()
                except Exception:
                    pass
            flash(str(exc), "erro")
        except Exception:
            flash("Não foi possível verificar os arquivos privados. Não aprove até corrigir.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))


    @bp.post("/admin/modulos/releases/reabrir-teste")
    def mod_release_reopen_rejected():
        """Explicitly retry an archived original; no new upload or publication."""
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        try:
            if request.form.get("confirm_retry") != "yes":
                raise InvalidJar("Confirme a reabertura para teste privado.")
            draft_id = parse_draft_id(request.form.get("draft_id"))
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,storage_path,meta"
            ).eq("id", draft_id).limit(1).execute().data or [])
            if not rows or rows[0].get("status") != "rejeitado":
                raise InvalidJar("Somente originais rejeitados podem ser reabertos.")
            draft = rows[0]
            meta = dict(draft.get("meta") or {})
            if any(meta.get(k) for k in ("protected", "owner_pilot", "pilot_original")):
                raise InvalidJar("Esta versão já tem candidato ou registro de publicação; envie outro original.")
            mod_id, sha, path = draft["module_id"], draft["sha256"], draft["storage_path"]
            if (not isinstance(mod_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,63}", mod_id)
                    or not isinstance(sha, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", sha)
                    or not isinstance(path, str)
                    or not re.fullmatch(
                        rf"{re.escape(mod_id)}/[a-f0-9]{{32}}/{sha}\.jar", path)):
                raise InvalidJar("Caminho do original inválido; teste bloqueado.")
            # Never reactivate a file connected to an immutable publication.
            for catalog in (PUBLISHED, "hype_mod_restricted_releases"):
                if (db.table(catalog).select("release").eq("draft_id", draft_id)
                        .limit(1).execute().data or []):
                    raise InvalidJar("Este original já pertence a uma publicação.")
            from modules.hype_mod_protection_queue import JOBS
            # Old rejected originals may still have queued jobs. Remove only
            # idle jobs after validating the archived original. Compare-and-
            # delete prevents a worker from claiming a job mid-retry.
            stale_jobs = (db.table(JOBS).select("id,status").eq("draft_id", str(draft_id))
                          .limit(100).execute().data or [])
            if len(stale_jobs) >= 100 or any(
                j.get("status") not in ("queued", "failed", "completed") for j in stale_jobs
            ):
                raise InvalidJar("A fila está processando este arquivo. Aguarde.")
            assert_private_bucket(db.storage)
            original = db.storage.from_(BUCKET).download(path)
            validate_binary(original, expected_sha=sha)
            report = inspect_original(original)
            if ((report["module_id"], report["version"], report["size_bytes"])
                    != (mod_id, draft["version"], draft["size_bytes"])):
                raise InvalidJar("O original armazenado não corresponde ao registro.")
            for job in stale_jobs:
                removed = (db.table(JOBS).delete()
                           .eq("id", job["id"]).eq("draft_id", str(draft_id))
                           .eq("status", job["status"]).execute().data or [])
                if not removed:
                    raise InvalidJar("A fila mudou durante a reabertura. Atualize a página.")
            meta.pop("automatic_review", None)
            meta.pop("manual_review", None)
            updated = (db.table(TABLE).update({
                "status": "aguardando_protecao", "meta": meta,
            }).eq("id", draft_id).eq("status", "rejeitado").execute())
            if not updated.data:
                raise InvalidJar("O estado mudou. Atualize a página e tente de novo.")
            if registrar_log:
                try:
                    registrar_log("reabrir_original_para_teste", "hype_mods", TABLE,
                                  draft_id, {"sha256": sha, "publicado": False})
                except Exception:
                    pass
            flash("Original reaberto para teste privado. Vincule agora o Piloto 6 protegido; ninguém recebeu atualização.", "sucesso")
        except (InvalidJar, InvalidRelease, ValueError, UnsafeBuild) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Não foi possível reabrir o original privado. Confira o armazenamento e a fila.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/excluir")
    def mod_release_delete():
        """Delete a chosen owner JAR; active mod removal first retires its catalog.

        Previous release receipts must not silently reactivate an older version.
        Existing signed / restricted release references and running jobs stay locked.
        """
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        if request.form.get("confirm_delete") != "yes":
            flash("Confirme a exclusão do JAR antes de continuar.", "erro")
            return respond_to_library()
        try:
            from modules.hype_auto_signed_catalogue import latest_uploaded_mods
            from modules.hype_mod_protection_queue import JOBS

            draft_id = parse_draft_id(request.form.get("draft_id"))
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,storage_path,original_filename,created_at,meta"
            ).eq("id", draft_id).limit(2).execute().data or [])
            if len(rows) != 1:
                raise ValueError("Arquivo não encontrado; atualize a biblioteca.")
            draft = rows[0]
            state = draft.get("status")
            if state not in {
                "aguardando_protecao", "rejeitado", "em_teste",
                "pronto_para_aprovacao", "protegido",
            }:
                raise ValueError(
                    "Este mod está sendo processado. Aguarde o fim da proteção para apagá-lo."
                )

            module_id, sha, original_path = (
                draft.get("module_id"), draft.get("sha256"), draft.get("storage_path")
            )
            if (not isinstance(module_id, str)
                    or not re.fullmatch(r"[a-z][a-z0-9_-]{1,63}", module_id)
                    or not isinstance(sha, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", sha)
                    or not isinstance(original_path, str)
                    or not re.fullmatch(
                        rf"{re.escape(module_id)}/[0-9a-f]{{32}}/{sha}\.jar",
                        original_path,
                    )):
                raise ValueError("Caminho do JAR inválido. Exclusão bloqueada.")

            meta = draft.get("meta") or {}
            if meta.get("pilot_original"):
                raise ValueError(
                    "Este arquivo pertence a uma release piloto assinada. "
                    "Retire a release desse canal antes de excluir o arquivo."
                )
            owner_pilot = meta.get("owner_pilot")
            if owner_pilot:
                publisher = owner_pilot.get("published_by") if isinstance(owner_pilot, dict) else None
                email = session.get("usuario_email")
                if (request.form.get("confirm_owner_pilot_retire") != "yes"
                        or not isinstance(publisher, str)
                        or not isinstance(email, str)
                        or publisher.strip().casefold() != email.strip().casefold()):
                    raise ValueError("Confirme a retirada do teste privado do proprietário.")

            paths = [original_path]
            protected = meta.get("protected") or {}
            if protected:
                protected_sha, protected_path = (
                    protected.get("sha256"), protected.get("storage_path")
                )
                if (not isinstance(protected_sha, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", protected_sha)
                        or not isinstance(protected_path, str)
                        or not re.fullmatch(
                            rf"{re.escape(module_id)}/{re.escape(str(draft_id))}/protected/"
                            rf"[0-9a-f]{{32}}/{protected_sha}\.jar", protected_path,
                        )):
                    raise ValueError("Caminho do JAR protegido inválido.")
                paths.append(protected_path)

            jobs = (db.table(JOBS).select("id,status")
                    .eq("draft_id", str(draft_id)).limit(100).execute().data or [])
            if len(jobs) >= 100 or any(
                job.get("status") not in ("queued", "failed", "completed") for job in jobs
            ):
                raise ValueError("Proteção em execução; aguarde antes de excluir.")

            # Do not remove bytes needed by signed/restricted release channels.
            for catalog in (PUBLISHED, "hype_mod_restricted_releases"):
                if (db.table(catalog).select("release").eq("draft_id", draft_id)
                        .limit(1).execute().data or []):
                    raise ValueError(
                        "Arquivo usado por outra release assinada. Retire essa release primeiro."
                    )
                for path in paths:
                    if (db.table(catalog).select("release").eq("storage_path", path)
                            .limit(1).execute().data or []):
                        raise ValueError(
                            "Arquivo referenciado por outra publicação. Exclusão bloqueada."
                        )

            assert_private_bucket(db.storage)
            active = next(
                (item for item in latest_uploaded_mods(db)
                 if item["module_id"] == module_id), None,
            )
            is_active = bool(active and str(active["id"]) == str(draft_id))
            was_published = bool(meta.get("bootstrap_publication"))
            # The private role-gated library is a separate distribution
            # channel from the old public Bootstrap catalogue. Retiring a
            # private JAR must not depend on the obsolete public-publish flags.
            # A confirmed deletion retires *both* channels before touching
            # stored bytes, so earlier JARs cannot silently become current.
            latest_rows = (db.table(TABLE).select("id,meta")
                           .eq("module_id", module_id)
                           .order("created_at", desc=True)
                           .order("id", desc=True)
                           .limit(1).execute().data or [])
            latest_private = bool(
                latest_rows and str(latest_rows[0]["id"]) == str(draft_id)
                and meta.get("library_upload") is True
            )
            retire_live = is_active or latest_private
            if retire_live and request.form.get("confirm_live_retire") != "yes":
                raise ValueError(
                    "Este JAR é o mais recente na distribuição HYPE. "
                    "Confirme 'Apagar e retirar da distribuição'."
                )
            if (was_published and not retire_live
                    and request.form.get("confirm_duplicate_retire") != "yes"):
                raise ValueError(
                    "Confirme a exclusão do histórico publicado. O arquivo ativo permanece."
                )

            # Retire ALL older distribution receipts and private library
            # eligibility. Otherwise deleting the most recent private JAR
            # could automatically expose the previous one on the next sync.
            # If a retirement write fails, the active JAR remains untouched.
            if retire_live:
                candidates = (db.table(TABLE).select(
                    "id,module_id,sha256,status,meta"
                ).eq("module_id", module_id)
                 .order("created_at", desc=True).limit(1000)
                 .execute().data or [])
                if len(candidates) >= 1000:
                    raise ValueError("Há arquivos demais para retirar com segurança.")
                retirement = {
                    "by": session["usuario_email"],
                    "at": datetime.now(timezone.utc).isoformat(),
                    "reason": "exclusive_owner_removal",
                }
                for record in candidates:
                    if str(record["id"]) == str(draft_id):
                        continue
                    old_meta = record.get("meta") or {}
                    if not old_meta.get("bootstrap_publication") and not old_meta.get("library_upload"):
                        continue
                    new_meta = dict(old_meta)
                    new_meta.pop("bootstrap_publication", None)
                    if old_meta.get("library_upload"):
                        new_meta["library_upload"] = False
                        new_meta["private_library_retired"] = retirement
                    new_meta["bootstrap_retired"] = retirement
                    changed = (db.table(TABLE).update({"meta": new_meta})
                               .eq("id", record["id"])
                               .eq("sha256", record["sha256"])
                               .eq("status", record["status"])
                               .execute().data or [])
                    if len(changed) != 1:
                        raise ValueError(
                            "Não foi possível desativar todas as versões antigas. "
                            "O mod ativo foi preservado."
                        )
                # Protect against a concurrent replacement or publication.
                # No historic row may become the eligible latest release.
                latest_now = (db.table(TABLE).select("id")
                              .eq("module_id", module_id)
                              .order("created_at", desc=True)
                              .order("id", desc=True)
                              .limit(1).execute().data or [])
                if latest_private and (
                    not latest_now or str(latest_now[0]["id"]) != str(draft_id)
                ):
                    raise ValueError(
                        "Um novo JAR chegou durante a exclusão. O arquivo foi preservado; atualize a página."
                    )
                if is_active:
                    active_now = next(
                        (item for item in latest_uploaded_mods(db)
                         if item["module_id"] == module_id), None,
                    )
                    if not active_now or str(active_now["id"]) != str(draft_id):
                        raise ValueError(
                            "A publicação ativa mudou durante a exclusão. Tente novamente."
                        )

            for job in jobs:
                removed_job = (db.table(JOBS).delete().eq("id", job["id"])
                               .eq("draft_id", str(draft_id))
                               .eq("status", job["status"]).execute().data or [])
                if len(removed_job) != 1:
                    raise ValueError("A fila de proteção mudou; exclusão interrompida.")

            removed = (db.table(TABLE).delete().eq("id", draft_id)
                       .eq("status", state)
                       .eq("sha256", sha).execute().data or [])
            if len(removed) != 1:
                raise ValueError(
                    "O arquivo mudou durante a exclusão; confira a biblioteca."
                )
            try:
                db.storage.from_(BUCKET).remove(paths)
            except Exception:
                if registrar_log:
                    try:
                        registrar_log("limpeza_jar_pendente", "hype_mods", TABLE,
                                      str(draft_id), {"storage_paths": paths})
                    except Exception:
                        pass
                flash(
                    "Registro removido, mas o armazenamento privado precisa de limpeza. "
                    "Confira o histórico antes de repetir.", "erro",
                )
                return respond_to_library()
            if registrar_log:
                try:
                    registrar_log("excluir_jar_admin", "hype_mods", TABLE, str(draft_id),
                                  {"modulo": module_id, "sha256": sha,
                                   "retirado_do_bootstrap": is_active,
                                   "retirado_da_biblioteca_privada": latest_private,
                                   "arquivos": len(paths)})
                except Exception:
                    pass
            flash(
                "JAR removido e mod retirado da distribuição HYPE. Versões anteriores não serão reativadas."
                if retire_live else "JAR histórico removido sem alterar a versão ativa.",
                "sucesso",
            )
        except ValueError as exc:
            flash(str(exc), "erro")
        except Exception:
            from flask import current_app
            current_app.logger.exception("Falha na exclusão do JAR HYPE")
            flash("Não foi possível concluir a exclusão. Confira o catálogo.", "erro")
        return respond_to_library()


    @bp.post("/admin/modulos/releases/revisar")
    def mod_release_review():
        """Keep manual evidence bound to the same candidate SHA-256 as the static report."""
        admin_only()
        if not staging_enabled or db is None:
            abort(404)
        try:
            draft_id = parse_draft_id(request.form.get("draft_id"))
            target = request.form.get("status") or ""
            if target not in {"em_teste", "pronto_para_aprovacao", "rejeitado"}:
                raise ValueError("Etapa de revisão inválida.")
            items = (db.table(TABLE).select("id,status,module_id,meta")
                     .eq("id", draft_id).limit(1).execute().data or [])
            if not items:
                abort(404)
            old = items[0]["status"]
            # Nao permitir que o admin mova manualmente um original enquanto
            # um worker ja esta trabalhando na mesma versao.
            if protection_queue_enabled and old == "aguardando_protecao" and target == "em_teste":
                from modules.hype_mod_protection_queue import JOBS
                jobs = (db.table(JOBS).select("status")
                        .eq("draft_id", str(draft_id)).limit(1).execute().data or [])
                if jobs and jobs[0].get("status") in ("queued", "running"):
                    raise ValueError("Esta versao esta na fila de protecao. Aguarde o resultado.")
            permitted = {
                "aguardando_protecao": {"em_teste", "rejeitado"},
                "em_teste": {"pronto_para_aprovacao", "rejeitado"},
                "pronto_para_aprovacao": {"em_teste", "rejeitado"},
            }
            if target not in permitted.get(old, set()):
                raise ValueError("Transição de revisão inválida. Atualize a página e tente novamente.")
            meta = dict(items[0].get("meta") or {})
            if target == "pronto_para_aprovacao":
                protected = meta.get("protected") or {}
                sha = protected.get("sha256")
                if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
                    raise ValueError("Registre um build candidato verificado antes de aprovar.")
                auto = meta.get("automatic_review") or {}
                if auto.get("status") != "passed" or auto.get("candidate_sha256") != sha:
                    raise ValueError("Execute as verificações automáticas deste candidato antes de aprovar.")
                if request.form.get("candidate_sha256") != sha:
                    raise ValueError("O candidato mudou. Atualize a página e confira o SHA-256.")
                required = ("game_launch", "menus", "server_connection", "no_crashes")
                if any(request.form.get("test_" + key) != "yes" for key in required):
                    raise ValueError("Confirme os quatro testes no Minecraft antes da aprovação.")
                meta["manual_review"] = {
                    "candidate_sha256": sha,
                    "checks": {key: True for key in required},
                    "tested_by": session["usuario_email"],
                    "tested_at": datetime.now(timezone.utc).isoformat(),
                    "notes": (request.form.get("test_notes") or "").strip()[:1000],
                }
            else:
                # A returning/rejected build cannot keep a stale approval receipt.
                meta.pop("manual_review", None)
            updated = (db.table(TABLE).update({"status": target, "meta": meta})
                       .eq("id", draft_id).eq("status", old).execute())
            if not updated.data:
                raise ValueError("A versão mudou. Atualize a página e tente novamente.")
            if registrar_log:
                registrar_log("revisar_release_jar", "hype_mods", TABLE, draft_id,
                              {"antes": old, "depois": target,
                               "candidate_sha256": (meta.get("protected") or {}).get("sha256")})
            flash("Revisão registrada. O mod não foi publicado.", "sucesso")
        except ValueError as exc:
            flash(str(exc) or "Revisão inválida.", "erro")
        except Exception:
            flash("Não foi possível atualizar a revisão.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/selecionar-canal-teste")
    def mod_release_select_test_channel():
        """Select original or protected for ONE authorized Bootstrap pilot account."""
        admin_only()
        if db is None or not pilot_original_enabled(session.get("usuario_email")):
            abort(404)
        from modules.hype_mod_pilot_original import select_pilot_source
        from modules.hype_mod_private_releases import InvalidPrivateRelease
        try:
            record = select_pilot_source(
                db,
                draft_id=parse_draft_id(request.form.get("draft_id")),
                source=request.form.get("source"),
                selected_by=session["usuario_email"],
            )
            if registrar_log:
                registrar_log("selecionar_canal_teste_bootstrap", "hype_mods",
                              TABLE, record["module_id"],
                              {"source": record["source"]})
            flash("Bootstrap piloto configurado para baixar o JAR "
                  + ("original" if record["source"] == "original" else "protegido")
                  + " desse mod. A atualizacao so ocorre com release assinada mais nova.",
                  "sucesso")
        except (ValueError, InvalidPrivateRelease) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Nao foi possivel trocar o canal de teste.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/publicar-original-proprietario")
    def mod_release_publish_owner_pilot():
        """Authenticated owner-only DEV channel; never publishes to stable players."""
        admin_only()
        if db is None or not owner_pilot_enabled(session.get("usuario_email")):
            abort(404)
        from modules.hype_mod_owner_pilot import publish_owner_pilot
        from modules.hype_mod_private_releases import InvalidPrivateRelease
        try:
            if request.form.get("confirm_pilot") != "yes":
                raise InvalidPrivateRelease("Confirme que so sua conta recebera o JAR original.")
            draft_id = parse_draft_id(request.form.get("draft_id"))
            record = publish_owner_pilot(
                db, draft_id=draft_id, published_by=session["usuario_email"],
            )
            if registrar_log:
                registrar_log(
                    "publicar_original_piloto_proprietario", "hype_mods", TABLE, draft_id,
                    {"module_id": record["module_id"], "release": record["release"],
                     "sha256": record["sha256"]},
                )
            flash("Atualizacao original disponivel APENAS no seu Bootstrap de teste 0.9. "
                  "Nenhum JAR foi publicado para jogadores.", "sucesso")
        except (InvalidPrivateRelease, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Falha ao liberar original de teste: nenhum JAR foi publicado.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/publicar-original-piloto")
    def mod_release_publish_original_pilot():
        """Owner-only experiment: signed ORIGINAL; never replaces protected stable."""
        admin_only()
        if db is None or not pilot_original_enabled(session.get("usuario_email")):
            abort(404)
        from modules.hype_mod_pilot_original import publish_pilot_original
        from modules.hype_mod_private_releases import InvalidPrivateRelease
        try:
            if request.form.get("confirm_pilot") != "yes":
                raise InvalidPrivateRelease("Confirme a publicacao privada sem ofuscacao.")
            draft_id = parse_draft_id(request.form.get("draft_id"))
            manifest_file = request.files.get("manifest")
            if not manifest_file or not (manifest_file.filename or "").endswith(".properties"):
                raise InvalidPrivateRelease("Anexe o manifesto .properties assinado offline.")
            record = publish_pilot_original(
                db, draft_id=draft_id, manifest_bytes=manifest_file.stream.read(16385),
                published_by=session["usuario_email"],
            )
            if registrar_log:
                registrar_log(
                    "publicar_jar_original_piloto", "hype_mods", TABLE, draft_id,
                    {"module_id": record["module_id"], "release": record["release"],
                     "sha256": record["sha256"]},
                )
            flash("Original assinado liberado SOMENTE no piloto desta conta. "
                  "Protecao continua obrigatoria para jogadores.", "sucesso")
        except (InvalidPrivateRelease, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Falha ao publicar original de teste: nada foi liberado.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/publicar-privado")
    def mod_release_publish_private():
        """Publish one admin-approved private JAR; no automatic signing/upload."""
        admin_only()
        if not private_publish_enabled or db is None:
            abort(404)
        from modules.hype_mod_private_publication import (
            publish_first_private_release,
        )
        from modules.hype_mod_private_releases import InvalidPrivateRelease
        try:
            if request.form.get("confirm_release") != "yes":
                raise InvalidPrivateRelease("Confirme explicitamente a publicacao deste JAR.")
            draft_id = parse_draft_id(request.form.get("draft_id"))
            manifest_file = request.files.get("manifest")
            if not manifest_file or not (manifest_file.filename or "").endswith(".properties"):
                raise InvalidPrivateRelease("Envie o manifesto assinado .properties.")
            manifest = manifest_file.stream.read(16385)
            record = publish_first_private_release(
                db, draft_id=draft_id, manifest_bytes=manifest,
                published_by=session["usuario_email"])
            if registrar_log:
                registrar_log(
                    "publicar_release_mod_privado", "hype_mods",
                    "hype_mod_restricted_releases", record["release"],
                    {"modulo": record["module_id"], "draft_id": draft_id,
                     "sha256": record["sha256"]})
            flash("Release privada registrada. Downloads continuam protegidos pelas flags e permissoes.", "sucesso")
        except (InvalidPrivateRelease, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Nao foi possivel publicar a release privada; nada foi liberado automaticamente.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))

    @bp.post("/admin/modulos/releases/publicar")
    def mod_release_publish():
        """Publish only a JAR with an independently signed, matching manifest.

        No private signing key is stored on the web server. A human must review
        the protected build, game-test it, and supply the Ed25519-signed manifest.
        """
        admin_only()
        if not publish_enabled or db is None:
            abort(404)
        try:
            draft_id = parse_draft_id(request.form.get("draft_id"))
            signed_file = request.files.get("manifest")
            if not signed_file or not (signed_file.filename or "").endswith(".properties"):
                raise InvalidRelease("Envie o manifesto assinado .properties.")
            signed_bytes = signed_file.stream.read(16385)
            rows = (db.table(TABLE).select(
                "id,module_id,version,status,sha256,size_bytes,storage_path,meta"
            ).eq("id", draft_id).limit(1).execute().data or [])
            if not rows:
                raise InvalidRelease("Versão não encontrada.")
            draft = rows[0]
            if draft["module_id"] != "hypeclient" or draft["status"] != "pronto_para_aprovacao":
                raise InvalidRelease("Somente o Client aprovado e testado pode ser publicado.")
            draft_meta = draft.get("meta") or {}
            protected = draft_meta.get("protected") or {}
            sha = protected.get("sha256")
            automatic = draft_meta.get("automatic_review") or {}
            manual = draft_meta.get("manual_review") or {}
            if (automatic.get("status") != "passed"
                    or automatic.get("candidate_sha256") != sha
                    or manual.get("candidate_sha256") != sha
                    or not all(manual.get("checks", {}).get(key) is True for key in
                               ("game_launch", "menus", "server_connection", "no_crashes"))):
                raise InvalidRelease("Revisão automática e teste manual deste JAR não estão completos.")
            size = protected.get("size_bytes")
            storage_path = protected.get("storage_path") or ""
            if not (isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha)
                    and isinstance(size, int) and 1000 <= size <= MAX_UPLOAD
                    and storage_path.startswith(f'hypeclient/{draft_id}/protected/')
                    and storage_path.endswith("/" + sha + ".jar")):
                raise InvalidRelease("Falta o build candidato protegido verificado.")
            assert_private_bucket(db.storage)
            original = db.storage.from_(BUCKET).download(draft["storage_path"])
            raw = db.storage.from_(BUCKET).download(storage_path)
            validate_binary(original, expected_sha=draft["sha256"])
            validate_binary(raw, expected_sha=sha)
            check_candidate_compatibility(original, raw)
            report = inspect_original(raw)
            if (report["module_id"] != draft["module_id"] or
                    report["version"] != draft["version"] or
                    report["size_bytes"] != size):
                raise InvalidRelease("Metadados do JAR não conferem com a versão aprovada.")
            # Reject a release that cannot check for subsequent updates.
            with ZipFile(io.BytesIO(raw)) as archive:
                if "br/clanhype/client/update/HypeAutoUpdateClient.class" not in archive.namelist():
                    raise InvalidRelease("O HYPE Client enviado não possui o atualizador.")
            signed = verify_signed_manifest(
                signed_bytes, version=draft["version"], sha256=sha,
                size_bytes=size)
            prior = (db.table(PUBLISHED).select("release")
                     .order("release", desc=True).limit(1).execute().data or [])
            if prior and signed["release"] <= int(prior[0]["release"]):
                raise InvalidRelease("A nova release precisa ter número maior que as anteriores.")
            db.table(PUBLISHED).insert({
                "release": signed["release"], "draft_id": draft_id,
                "module_id": "hypeclient", "version": signed["version"],
                "sha256": signed["sha256"], "size_bytes": signed["size_bytes"],
                "storage_path": storage_path, "manifest": signed["content"],
                "status": "published", "published_by": session["usuario_email"],
            }).execute()
            if registrar_log:
                registrar_log("publicar_release_hypeclient", "hype_mods", PUBLISHED,
                              signed["release"], {"sha256": signed["sha256"], "draft_id": draft_id})
            flash("Versão assinada registrada. A entrega exige HYPE_MOD_DISTRIBUTION_ENABLED=1.", "sucesso")
        except (InvalidRelease, InvalidJar, UnsafeBuild, ValueError) as exc:
            flash(str(exc), "erro")
        except Exception:
            flash("Falha na publicação; confira o catálogo, o bucket e a configuração.", "erro")
        return redirect(url_for("hype_mod_admin.mod_releases"))
