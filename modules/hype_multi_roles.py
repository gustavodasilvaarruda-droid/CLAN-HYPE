"""Leitura e composição segura de cargos complementares HYPE.

O cargo principal continua em usuarios_clan.cargo (inclusive checks legados e
owner-only). A tabela de adicionais só concede permissões positivas a membros
HYPE ativos; nunca substitui bloqueios individuais ou bloqueios globais.
"""
MAX_ADDITIONAL_ROLES = 8
RESERVED_ADDITIONAL = frozenset({'visitante', 'membro', 'membro_hype', 'pedri'})


def read_secondary_roles(db, email):
    """Reconsulta o banco a cada operação. Erros propagam-se ao chamador."""
    if not isinstance(email, str) or not email:
        return []
    rows = (db.table('usuarios_cargos_adicionais')
            .select('cargo_id').eq('usuario_email', email)
            .limit(MAX_ADDITIONAL_ROLES + 1).execute().data or [])
    if len(rows) > MAX_ADDITIONAL_ROLES:
        raise ValueError('Quantidade de cargos adicionais excedida')
    return sorted({
        role for row in rows
        if isinstance((role := row.get('cargo_id')), str)
        and role not in RESERVED_ADDITIONAL and role.strip() == role
        and 0 < len(role) <= 100
    })


def combine_permissions(primary, secondary):
    """União dos booleans do site, nunca os metadados (cargo_id, timestamps)."""
    result = dict(primary or {})
    for row in secondary or ():
        for key, value in (row or {}).items():
            if key.startswith('pode_') and value is True:
                result[key] = True
    return result


def can_add_secondary(primary_cargo, secondary_cargo, member, role_is_admin=False):
    """Não atribuir duplicatas, grupos virtuais ou permissão administrativa extra."""
    return bool(member and isinstance(secondary_cargo, str)
                and secondary_cargo not in RESERVED_ADDITIONAL
                and secondary_cargo != primary_cargo
                and not role_is_admin
                and secondary_cargo.strip() == secondary_cargo
                and 0 < len(secondary_cargo) <= 100)
