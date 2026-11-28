"""Testes da comunicação opcional do HYPE Client com o site."""
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from flask import Flask
from itsdangerous import URLSafeTimedSerializer

from modules.hype_client_api import create_hype_client_api_blueprint
from modules.hype_mod_players import montar_relatorio_jogadores
from modules.hype_presence import calcular_presenca, identificador_presenca, validar_heartbeat

AGORA = datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


class TestPresencaPura(unittest.TestCase):
    def test_payload_nao_aceita_lista_mods_falsa_para_autorizar(self):
        result = validar_heartbeat({
            "versao_cliente": "R7.19-PILOTO",
            "mods_reportados": ["algum-mod-que-nao-existe", "pokedex"],
            "usuario_email": "intruso@example.com",
        })
        self.assertEqual(result, {
            'versao_cliente': 'R7.19-PILOTO',
            'mods_reportados': ['hypeclient'],
        })
        for invalido in ({}, [], None, {'versao_cliente': ''},
                         {'versao_cliente': 'x' * 81},
                         {'versao_cliente': 'quebra\nlinha'}):
            with self.assertRaises(ValueError):
                validar_heartbeat(invalido)

    def test_online_ate_180_segundos_offline_depois(self):
        row = {'ultimo_sinal_em': (AGORA - timedelta(seconds=180)).isoformat(),
               'versao_cliente': 'PILOTO'}
        self.assertTrue(calcular_presenca(row, AGORA)['online'])
        row['ultimo_sinal_em'] = (AGORA - timedelta(seconds=181)).isoformat()
        self.assertEqual(calcular_presenca(row, AGORA)['situacao'], 'offline')
        self.assertEqual(calcular_presenca(None, AGORA)['situacao'], 'sem_dados')
        self.assertEqual(calcular_presenca({'ultimo_sinal_em': 'invalido'}, AGORA)['situacao'], 'sem_dados')
        row['ultimo_sinal_em'] = (AGORA + timedelta(minutes=5)).isoformat()
        self.assertFalse(calcular_presenca(row, AGORA)['online'])

    def test_identificador_pseudonimo_e_estavel(self):
        a = identificador_presenca('USER@EXAMPLE.COM', 'segredo')
        self.assertEqual(a, identificador_presenca('user@example.com', 'segredo'))
        self.assertNotIn('example', a)
        self.assertNotEqual(a, identificador_presenca('user@example.com', 'outro-segredo'))

    def test_presenca_nao_muda_permissoes_existentes(self):
        jogadores = [{'email': 'a@example.com', 'nick_jogo': 'Alpha', 'cargo': 'visitante'}]
        mods = [{'codigo': 'clan', 'nome': 'Clã', 'estado': 'ativo', 'visivel': True}]
        grupo = [{'modulo_codigo': 'clan', 'cargo_id': 'membro_hype'}]
        presencas = [{'usuario_email': 'a@example.com', 'ultimo_sinal_em': AGORA.isoformat(),
                     'versao_cliente': 'PILOTO'}]
        rel = montar_relatorio_jogadores(jogadores, [], [], mods, grupo, [], AGORA,
                                         presencas=presencas)
        self.assertEqual(rel['resumo']['online_client'], 1)
        self.assertEqual(rel['resumo']['com_acesso'], 0)
        self.assertEqual(rel['jogadores'][0]['liberados'], [])
        self.assertNotIn('a@example.com', str(rel))


class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters = {}
    def select(self, *_): return self
    def eq(self, column, value):
        self.filters[column] = value
        return self
    def limit(self, *_): return self
    def upsert(self, registro, **_):
        self.db.last_write = dict(registro)
        return self
    def execute(self):
        if self.table == 'usuarios_clan':
            return SimpleNamespace(data=[
                {'email': 'a@example.com', 'nick_jogo': 'Alpha', 'cargo': 'membro'}
            ] if self.filters.get('email') == 'a@example.com' else [])
        if self.table == 'hype_client_presenca':
            return SimpleNamespace(data=[self.db.last_write] if self.db.last_write else [])
        return SimpleNamespace(data=[])


class FakeDB:
    def __init__(self): self.last_write = None
    def table(self, name): return FakeQuery(self, name)


class TestRotaCliente(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.app = Flask(__name__)
        self.app.secret_key = 'teste'
        self.app.register_blueprint(create_hype_client_api_blueprint(
            self.db, 'teste',
            get_permissions=lambda email: {},
            is_member=lambda email: False,
            login_blocked=lambda email: False,
            login_fail=lambda email: None,
            login_clear=lambda email: None
        ))
        self.client = self.app.test_client()
        serializador = URLSafeTimedSerializer('teste', salt='hype-client-api-v1')
        self.token = serializador.dumps({'email': 'a@example.com'})

    def post(self, data, token=True):
        return self.client.post(
            '/api/hype/v1/presenca', json=data,
            headers={'Authorization': 'Bearer ' + self.token} if token else {},
        )

    def test_anonymous_does_not_write(self):
        r = self.post({'versao_cliente': 'PILOTO'}, token=False)
        self.assertEqual(r.status_code, 401)
        self.assertIsNone(self.db.last_write)

    def test_authenticated_presence_binds_user_from_token(self):
        r = self.post({'versao_cliente': 'PILOTO', 'usuario_email': 'b@example.com',
                       'mods_reportados': ['pokedex']})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.db.last_write['usuario_email'], 'a@example.com')
        self.assertEqual(self.db.last_write['mods_reportados'], ['hypeclient'])
        self.assertEqual(self.db.last_write['versao_cliente'], 'PILOTO')
        self.assertEqual(r.get_json()['intervalo_segundos'], 60)

    def test_invalid_payload_does_not_write(self):
        r = self.post({'versao_cliente': 'x' * 300})
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.db.last_write)

    def test_admin_ui_exibe_status_sem_token_ou_email(self):
        page = (ROOT/'templates/admin_hype_mod_players.html').read_text(encoding='utf-8')
        js = (ROOT/'static/hype_mod_players.js').read_text(encoding='utf-8')
        self.assertIn('data-client-status=', page)
        self.assertIn('data-player-presence', page)
        self.assertIn("row.dataset.clientStatus === presence.value", js)
        self.assertNotIn('data-player-email', page)
        self.assertNotIn('access_token', page)
        self.assertIn('setInterval(atualizarPresenca, 60_000)', js)
        self.assertIn("url_for('hype_mod_admin.jogadores_presenca_atual')", page)


if __name__ == '__main__':
    unittest.main()
