"""Regressoes da nova Central de Jogadores & Acessos, sem banco real."""
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader

from modules.hype_mod_admin import create_hype_mod_admin_blueprint
from modules.hype_mod_players import montar_relatorio_jogadores


ROOT = Path(__file__).resolve().parents[1]
AGORA = datetime(2026, 11, 28, 20, tzinfo=timezone.utc)


class TestRelatorioJogadores(unittest.TestCase):
    def test_permissoes_reais_cargos_extra_afilicao_e_bloqueios(self):
        usuarios = [
            {'email': 'a@example.com', 'nick_jogo': 'Alpha', 'cargo': 'breeder'},
            {'email': 'b@example.com', 'nick_jogo': 'Beta', 'cargo': 'breeder'},
            {'email': 'c@example.com', 'nick_jogo': 'Gamma', 'cargo': 'membro'},
        ]
        membros = [{'usuario_email': 'a@example.com', 'ativo': True},
                   {'usuario_email': 'b@example.com', 'ativo': False},
                   {'usuario_email': 'c@example.com', 'ativo': True}]
        extras = [{'usuario_email': 'a@example.com', 'cargo_id': 'mods'},
                  {'usuario_email': 'b@example.com', 'cargo_id': 'mods'}]
        modulos = [
            {'codigo': 'pokedex', 'nome': 'Pokédex', 'estado': 'ativo', 'visivel': True},
            {'codigo': 'battle_ai', 'nome': 'Battle IA', 'estado': 'ativo', 'visivel': True},
            {'codigo': 'clan', 'nome': 'Clã', 'estado': 'ativo', 'visivel': True},
            {'codigo': 'disabled', 'nome': 'Desativado', 'estado': 'desativado', 'visivel': True},
            {'codigo': 'hidden', 'nome': 'Oculto', 'estado': 'ativo', 'visivel': False},
        ]
        grupos = [
            {'modulo_codigo': 'pokedex', 'cargo_id': 'membro'},
            {'modulo_codigo': 'battle_ai', 'cargo_id': 'mods'},
            {'modulo_codigo': 'clan', 'cargo_id': 'membro_hype'},
        ]
        acessos = [
            {'usuario_email': 'a@example.com', 'modulo_codigo': 'pokedex',
             'decisao': 'bloquear', 'inicio_em': '2026-11-01T00:00:00Z'},
            {'usuario_email': 'b@example.com', 'modulo_codigo': 'clan',
             'decisao': 'permitir', 'inicio_em': '2026-11-01T00:00:00Z'},
            {'usuario_email': 'b@example.com', 'modulo_codigo': 'pokedex',
             'decisao': 'bloquear', 'inicio_em': '2026-01-01T00:00:00Z',
             'fim_em': '2026-02-01T00:00:00Z'},
            {'usuario_email': 'a@example.com', 'modulo_codigo': 'disabled',
             'decisao': 'permitir', 'inicio_em': '2026-11-01T00:00:00Z'},
            {'usuario_email': 'a@example.com', 'modulo_codigo': 'hidden',
             'decisao': 'permitir', 'inicio_em': '2026-11-01T00:00:00Z'},
        ]
        rel = montar_relatorio_jogadores(
            usuarios, membros, extras, modulos, grupos, acessos, AGORA)
        players = {p['nick']: p for p in rel['jogadores']}
        def allowed(nick):
            return players[nick]['liberados']
        self.assertEqual(allowed('Alpha'), ['battle_ai', 'clan'])
        self.assertEqual(allowed('Beta'), ['pokedex'])
        self.assertCountEqual(allowed('Gamma'), ['pokedex', 'clan'])
        self.assertEqual(players['Alpha']['extras'], ['mods'])
        self.assertEqual(players['Beta']['extras'], [])
        self.assertEqual(rel['resumo']['total_jogadores'], 3)
        self.assertEqual(rel['resumo']['hype_ativos'], 2)
        self.assertEqual(rel['resumo']['com_acesso'], 3)
        self.assertEqual({m['codigo']: m['autorizados'] for m in rel['catalogo']},
                         {'pokedex': 2, 'battle_ai': 1, 'clan': 2, 'disabled': 0, 'hidden': 0})
        self.assertNotIn('a@example.com', str(rel))
        self.assertFalse(rel['presenca_habilitada'])
        self.assertEqual(rel['resumo']['online_client'], 0)
        self.assertNotIn('instalado', str(rel).lower())

    def test_sem_cargos_ou_modulos_nao_inventa_acessos(self):
        rel = montar_relatorio_jogadores(
            [{'email': 'x@example.com', 'nick_jogo': 'X', 'cargo': 'visitante'}],
            [], [], [], [], [], AGORA)
        self.assertEqual(rel['resumo']['sem_acesso'], 1)
        self.assertEqual(rel['catalogo'], [])

    def test_integridade_do_limite_de_cargos_adicionais(self):
        with self.assertRaises(ValueError):
            montar_relatorio_jogadores(
                [{'email': 'a@example.com', 'cargo': 'membro'}],
                [{'usuario_email': 'a@example.com', 'ativo': True}],
                [{'usuario_email': 'a@example.com', 'cargo_id': 'role'+str(i)}
                 for i in range(9)],
                [], [], [], AGORA)


class Query:
    def __init__(self, tabela, data, erro):
        self.tabela, self.data, self.erro = tabela, data, erro
        self.sort_cols = []
        self.start, self.stop = 0, 1000
    def select(self, *_args):
        return self
    def order(self, field, *_args, **_kwargs):
        self.sort_cols.append(field)
        return self
    def range(self, start, end):
        self.start, self.stop = start, end + 1
        return self
    def execute(self):
        if self.erro == self.tabela:
            raise RuntimeError('Falha no banco')
        rows = list(self.data.get(self.tabela, []))
        if self.sort_cols:
            rows.sort(key=lambda r: tuple(str(r.get(c, '')) for c in self.sort_cols))
        return SimpleNamespace(data=rows[self.start:self.stop])


class DB:
    def __init__(self, data, erro=None):
        self.data, self.erro = data, erro
    def table(self, name):
        return Query(name, self.data, self.erro)


class TestRotaJogadores(unittest.TestCase):
    def build_app(self, data=None, autorizado=True, erro=None):
        app = Flask(__name__)
        app.secret_key = 'teste'
        app.jinja_loader = ChoiceLoader([
            DictLoader({'hype_app_base.html': '{% block content %}{% endblock %}'}),
            FileSystemLoader(str(ROOT / 'templates')),
        ])
        app.jinja_env.globals['csrf_token'] = lambda: 'fake'
        app.jinja_env.globals['url_for'] = lambda *args, **kwargs: '/teste'
        app.register_blueprint(create_hype_mod_admin_blueprint(
            DB(data or {}, erro), login_required=lambda fn: fn,
            is_admin=lambda: autorizado,
            registrar_log=lambda *args, **kwargs: None,
        ))
        return app

    def test_rota_exige_admin_antes_de_consultar_dados(self):
        response = self.build_app(autorizado=False).test_client().get('/admin/modulos/jogadores')
        self.assertEqual(response.status_code, 403)

    def test_polling_de_presenca_exige_admin(self):
        resp = self.build_app(autorizado=False).test_client().get(
            '/admin/modulos/jogadores/presenca-atual')
        self.assertEqual(resp.status_code, 403)

    def test_polling_usa_identificador_opaco_sem_email(self):
        dados = {
            'usuarios_clan': [{'email': 'x@example.com', 'nick_jogo': 'Pessoa', 'cargo': 'membro'}],
            'hype_client_presenca': [],
        }
        resp = self.build_app(dados).test_client().get(
            '/admin/modulos/jogadores/presenca-atual')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body['online_client'], 0)
        self.assertEqual(body['client_conhecido'], 0)
        self.assertEqual(len(body['jogadores']), 1)
        self.assertNotIn('x@example.com', resp.get_data(as_text=True))
        self.assertEqual(next(iter(body['jogadores'].values()))['situacao'], 'sem_dados')

    def test_erro_no_banco_nao_mostra_totais_incompletos(self):
        resp = self.build_app(erro='usuarios_cargos_adicionais').test_client().get('/admin/modulos/jogadores')
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Nenhuma contagem parcial', html)
        self.assertNotIn('Jogadores cadastrados</span><strong>', html)

    def test_listagem_paginada_com_mais_de_500_jogadores(self):
        users = [{'email': 'u%04d@example.com' % i,
                  'nick_jogo': 'player%04d' % i, 'cargo': 'membro'}
                 for i in range(505)]
        dados = {
            'usuarios_clan': users,
            'membros_hype': [],
            'usuarios_cargos_adicionais': [],
            'hype_modulos': [{'codigo': 'pokedex', 'nome': 'Pokédex', 'estado': 'ativo', 'visivel': True}],
            'hype_modulos_grupos': [{'modulo_codigo': 'pokedex', 'cargo_id': 'membro'}],
            'hype_modulos_acessos': [],
        }
        resp = self.build_app(dados).test_client().get('/admin/modulos/jogadores')
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200, html[:500])
        self.assertIn('player0504', html)
        self.assertIn('505', html)
        self.assertIn('Jogadores & Acessos', html)
        self.assertIn('data-player-module', html)
        self.assertIn('data-player-permission', html)
        self.assertIn('Nunca conectado ao Client monitorado', html)
        self.assertNotIn('u0000@example.com', html)

    def test_link_na_barra_existente_e_filtros(self):
        tpl = (ROOT / 'templates/admin_hype_modulos.html').read_text(encoding='utf-8')
        self.assertIn("url_for('hype_mod_admin.jogadores_acessos')", tpl)
        js = (ROOT / 'static/hype_mod_players.js').read_text(encoding='utf-8')
        css = (ROOT / 'static/hype_mod_players.css').read_text(encoding='utf-8')
        self.assertIn("allowed.includes(selectedMod)", js)
        self.assertIn("[hidden]", css)


if __name__ == '__main__':
    unittest.main()
