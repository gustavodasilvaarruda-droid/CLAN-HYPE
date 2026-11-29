"""Actual Meus Mods delivery readiness, never an installation/telemetry claim.

Use the same signed release selectors and private delivery checks as the update
routes. No role grants, public restricted URLs, or database writes happen here.
"""
import os

from modules.hype_mod_update_access import MOD_TO_SITE_MODULE

UNIVERSAL = frozenset(("hypeclient", "hypebootstrap"))


def _on(env, name):
    return str(env.get(name, "")).strip().lower() in ("1", "true", "yes")


def distribution_statuses(db, rows, environ=None):
    """Map Fabric ID to (live draft ID, status code, user-facing explanation).

    A signed release can be offered to eligible accounts but does not prove
    anyone has installed it. Historical JARs are never marked live.
    """
    env = os.environ if environ is None else environ
    result = {}
    newest = {}
    for row in rows:
        mod_id = row.get("module_id")
        if mod_id and mod_id not in newest:
            newest[mod_id] = row
    for mod_id in newest:
        result[mod_id] = (None, "pending", "Arquivo no site; distribuição não confirmada")

    if _on(env, "HYPE_UNIVERSAL_UPDATE_ENABLED"):
        try:
            from modules.hype_universal_feed import _latest, _bytes, _canonical
            from modules.hype_auto_signed_catalogue import _load_signing_key
            key = _load_signing_key()
            for mod_id in UNIVERSAL & newest.keys():
                try:
                    active = _latest(db, mod_id)
                    _bytes(db, active)
                    key.sign(_canonical(active))
                    if str(active["id"]) == str(newest[mod_id]["id"]):
                        result[mod_id] = (
                            active["id"], "live",
                            "Disponível no canal universal assinado (não confirma instalação)"
                        )
                except Exception:
                    result[mod_id] = (None, "unavailable", "Arquivo universal indisponível ou sem assinatura válida")
        except Exception:
            for mod_id in UNIVERSAL & newest.keys():
                result[mod_id] = (None, "unavailable", "Assinatura universal indisponível")
    else:
        for mod_id in UNIVERSAL & newest.keys():
            result[mod_id] = (None, "disabled", "Canal de atualização universal desativado")

    private = newest.keys() & MOD_TO_SITE_MODULE.keys()
    unknown = newest.keys() - UNIVERSAL - MOD_TO_SITE_MODULE.keys()
    for mod_id in unknown:
        result[mod_id] = (
            None, "unmapped",
            "Mod novo sem vínculo com as permissões do site; ainda não é distribuído"
        )

    if not private:
        return result
    if not all(_on(env, flag) for flag in (
            "HYPE_AUTH_MOD_ENTITLEMENTS_ENABLED",
            "HYPE_PRIVATE_MOD_DOWNLOADS_ENABLED",
            "HYPE_PRIVATE_LIBRARY_UPDATES_ENABLED",
    )):
        for mod_id in private:
            result[mod_id] = (None, "disabled", "Canal privado autenticado desativado")
        return result

    # The server rollout flag gates the real authenticated release and binary URLs.
    from modules.hype_mod_pilot_scope import pilot_scope_status
    scope = pilot_scope_status(env)
    if scope not in ("clan_ready", "single_ready"):
        for mod_id in private:
            result[mod_id] = (None, "disabled", "Distribuição por cargo ainda não habilitada")
        return result

    try:
        modules = (db.table("hype_modulos").select("codigo,estado,visivel")
                   .execute().data or [])
        groups = (db.table("hype_modulos_grupos").select("modulo_codigo,cargo_id")
                  .execute().data or [])
        overrides = (db.table("hype_modulos_acessos")
                     .select("modulo_codigo,decisao,inicio_em,fim_em")
                     .execute().data or [])
    except Exception:
        for mod_id in private:
            result[mod_id] = (None, "unavailable", "Não foi possível consultar as permissões")
        return result

    from datetime import datetime, timezone
    from modules.hype_mod_access import _active_override
    now = datetime.now(timezone.utc)
    for mod_id in private:
        code = MOD_TO_SITE_MODULE[mod_id]
        found = [m for m in modules if m.get("codigo") == code]
        if len(found) != 1 or found[0].get("estado") != "ativo" or found[0].get("visivel") is False:
            result[mod_id] = (None, "blocked", "Módulo oculto, desligado ou em manutenção no site")
            continue
        has_roles = any(g.get("modulo_codigo") == code and g.get("cargo_id") for g in groups)
        has_grant = any(o.get("modulo_codigo") == code and
                        o.get("decisao") == "permitir" and _active_override(o, now)
                        for o in overrides)
        if not (has_roles or has_grant):
            result[mod_id] = (None, "blocked", "Nenhum cargo ou jogador autorizado")
            continue
        try:
            from modules.hype_mod_library_distribution import (
                find_latest_library_upload, read_library_original,
            )
            record = find_latest_library_upload(db, mod_id)
            if not record or str(record[0]["id"]) != str(newest[mod_id]["id"]):
                raise ValueError("No current matching signed release")
            read_library_original(db, record[0])
        except Exception:
            result[mod_id] = (None, "unavailable", "Arquivo não está pronto para download autenticado")
            continue
        if scope == "clan_ready":
            result[mod_id] = (
                record[0]["id"], "live",
                "Disponível apenas para cargos e jogadores autorizados (não confirma instalação)"
            )
        else:
            result[mod_id] = (
                record[0]["id"], "pilot",
                "Disponível somente para a conta de teste autorizada"
            )
    return result
