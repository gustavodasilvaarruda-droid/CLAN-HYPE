"""Relatório administrativo de permissões efetivas dos módulos HYPE.

Somente dados já existentes no site. Não afirma instalação ou presença online:
esses estados exigem telemetria consentida/autenticada do HYPE Client no futuro.
"""
from collections import defaultdict
from datetime import datetime, timezone

from modules.hype_mod_access import visible_modules_for_user
from modules.hype_presence import calcular_presenca, identificador_presenca
from modules.hype_multi_roles import MAX_ADDITIONAL_ROLES, RESERVED_ADDITIONAL


def _email(value):
    return str(value or '').strip().casefold()


def montar_relatorio_jogadores(usuarios, membros, adicionais, modulos, grupos, acessos, agora=None, presencas=None, segredo=None):
    """Reutiliza a mesma avaliação do cliente, sem conceder ou revogar permissões.

    A presença HYPE depende apenas do registro ativo em membros_hype; cargo,
    mesmo 'lider' ou 'breeder', não comprova filiação. Mod oculto não é autorizado.
    """
    agora = agora or datetime.now(timezone.utc)
    presenca_habilitada = presencas is not None
    presenca_por_email = {
        _email(r.get('usuario_email')): r
        for r in (presencas or [])
        if _email(r.get('usuario_email'))
    }
    ativos = {_email(r.get('usuario_email')) for r in membros
              if r.get('ativo') is True and _email(r.get('usuario_email'))}
    extras_por_email = defaultdict(list)
    for row in adicionais:
        email, role = _email(row.get('usuario_email')), row.get('cargo_id')
        if email and isinstance(role, str) and role not in RESERVED_ADDITIONAL:
            if 0 < len(role) <= 100 and role.strip() == role:
                extras_por_email[email].append(role)

    acessos_por_email = defaultdict(list)
    for row in acessos:
        email = _email(row.get('usuario_email'))
        if email:
            acessos_por_email[email].append(row)

    catalogo = [
        {'codigo': m['codigo'], 'nome': m.get('nome') or m['codigo'],
         'estado': m.get('estado') or 'desativado', 'versao': m.get('versao') or '',
         'visivel': m.get('visivel') is not False, 'autorizados': 0}
        for m in modulos if m.get('codigo') and m.get('codigo') != 'trainer_ai'
    ]
    catalogo.sort(key=lambda m: str(m['nome']).casefold())
    modulos_atuais = [m for m in modulos if m.get('codigo') and m.get('codigo') != 'trainer_ai']

    jogadores = []
    vistos = set()
    for row in usuarios:
        email = _email(row.get('email'))
        if not email or email in vistos:
            continue
        vistos.add(email)
        hype = email in ativos
        extras = sorted(set(extras_por_email.get(email, []))) if hype else []
        if len(extras) > MAX_ADDITIONAL_ROLES:
            raise ValueError('Cadastro de cargos adicionais inconsistente')
        cargo = row.get('cargo') or 'membro'
        decisoes = visible_modules_for_user(
            modulos_atuais, grupos, acessos_por_email.get(email, []), cargo,
            hype, now=agora, additional_roles=extras,
        )
        por_codigo = {m['codigo']: m for m in decisoes}
        permissoes = []
        liberados = []
        for mod in catalogo:
            code = mod['codigo']
            decisao = por_codigo.get(code)
            permitido = bool(decisao and decisao['permitido'] is True)
            motivo = decisao['motivo'] if decisao else 'modulo_oculto'
            permissoes.append({'codigo': code, 'nome': mod['nome'],
                               'permitido': permitido, 'motivo': motivo})
            if permitido:
                liberados.append(code)
                mod['autorizados'] += 1
        status_cliente = calcular_presenca(presenca_por_email.get(email), agora) if presenca_habilitada else {
            'situacao': 'indisponivel', 'online': False,
            'ultimo_sinal_em': None, 'versao_cliente': None,
        }
        jogadores.append({
            'presenca': status_cliente,
            'identificador': identificador_presenca(email, segredo),
            'nick': str(row.get('nick_jogo') or 'Sem nick'),
            'cargo': str(cargo), 'extras': extras, 'hype': hype,
            'modulos': permissoes, 'liberados': liberados,
            'quantidade_liberada': len(liberados),
        })

    jogadores.sort(key=lambda p: p['nick'].casefold())
    return {
        'presenca_habilitada': presenca_habilitada,
        'jogadores': jogadores,
        'catalogo': catalogo,
        'resumo': {
            'total_jogadores': len(jogadores),
            'online_client': sum(1 for p in jogadores if p['presenca']['online']),
            'client_conhecido': sum(1 for p in jogadores if p['presenca']['situacao'] in ('online','offline')),
            'hype_ativos': sum(1 for p in jogadores if p['hype']),
            'com_acesso': sum(1 for p in jogadores if p['quantidade_liberada'] > 0),
            'sem_acesso': sum(1 for p in jogadores if p['quantidade_liberada'] == 0),
        },
    }
