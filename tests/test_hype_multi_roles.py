"""Regressões para múltiplos cargos HYPE — não escreve no banco de produção."""
import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from modules.hype_multi_roles import (
    MAX_ADDITIONAL_ROLES, RESERVED_ADDITIONAL, read_secondary_roles,
    combine_permissions, can_add_secondary,
)

ROOT = Path(__file__).resolve().parents[1]


class Query:
    def __init__(self, entries):
        self.entries = entries

    def select(self, *_args):
        return self

    def eq(self, key, value):
        self.entries = [r for r in self.entries if r.get(key) == value]
        return self

    def limit(self, number):
        self.entries = self.entries[:number]
        return self

    def execute(self):
        return SimpleNamespace(data=self.entries)


class Database:
    def __init__(self, entries):
        self.entries=entries

    def table(self, name):
        if name != 'usuarios_cargos_adicionais':
            raise AssertionError('Unexpected table: '+name)
        return Query(list(self.entries))


class MultiRolesTests(unittest.TestCase):
    def test_read_is_per_user_unique_and_server_owned(self):
        db=Database([
            {'usuario_email':'first@example.com','cargo_id':'mods'},
            {'usuario_email':'first@example.com','cargo_id':'builder'},
            {'usuario_email':'second@example.com','cargo_id':'lider'},
            {'usuario_email':'first@example.com','cargo_id':'mods'},
        ])
        self.assertEqual(read_secondary_roles(db,'first@example.com'),
                         ['builder','mods'])
        self.assertEqual(read_secondary_roles(db,'unknown@example.com'),[])
        self.assertEqual(read_secondary_roles(db,None),[])

    def test_union_does_not_erase_primary_permissions(self):
        original={'cargo_id':'breeder','pode_ver_fila_breed':True,
                  'pode_gerenciar_torneios':False,
                  'pode_gerenciar_cargos':False}
        extras=[{'cargo_id':'mods','pode_ver_fila_breed':False,
                 'pode_revisar_builds':True},
                {'cargo_id':'builder','pode_gerenciar_torneios':True}]
        effective=combine_permissions(original,extras)
        self.assertTrue(effective['pode_ver_fila_breed'])
        self.assertTrue(effective['pode_revisar_builds'])
        self.assertTrue(effective['pode_gerenciar_torneios'])
        self.assertEqual(effective['cargo_id'],'breeder')
        self.assertEqual(original['pode_gerenciar_torneios'],False)

    def test_admin_self_privilege_and_virtual_roles_are_rejected(self):
        self.assertEqual(MAX_ADDITIONAL_ROLES,8)
        self.assertIn('membro_hype',RESERVED_ADDITIONAL)
        self.assertTrue(can_add_secondary('breeder','mods',True))
        self.assertFalse(can_add_secondary('breeder','mods',False))
        self.assertFalse(can_add_secondary('breeder','breeder',True))
        self.assertFalse(can_add_secondary('breeder','membro_hype',True))
        self.assertFalse(can_add_secondary('breeder','lider',True,role_is_admin=True))

    def test_routes_require_admin_protect_self_and_keep_main_role(self):
        src=(ROOT/'app.py').read_text(encoding='utf-8')
        tree=ast.parse(src)
        fn=next(x for x in tree.body
                if isinstance(x, ast.FunctionDef) and x.name=='alterar_cargo_adicional')
        code=ast.get_source_segment(src,fn)
        self.assertIn("'pode_gerenciar_cargos'",code)
        self.assertIn('str(email_usuario).strip().casefold()',code)
        self.assertIn("str(admin_email or '').strip().casefold()",code)
        self.assertIn('membro_hype_ativo(email_usuario)',code)
        self.assertIn('role_is_admin=privilegio_admin',code)
        self.assertIn("table('usuarios_cargos_adicionais')",code)
        self.assertNotIn("table('usuarios_clan').update",code)
        perms=next(x for x in tree.body
                   if isinstance(x,ast.FunctionDef) and x.name=='obter_permissoes_usuario')
        psrc=ast.get_source_segment(src,perms)
        self.assertIn('combine_permissions',psrc)
        self.assertIn('read_secondary_roles',psrc)
        self.assertIn("if cargo_id == 'visitante':",psrc)
        self.assertIn('if not membro_hype_ativo(email):',psrc)

    def test_departing_member_loses_secondary_roles(self):
        src=(ROOT/'app.py').read_text(encoding='utf-8')
        func=next(x for x in ast.parse(src).body
                  if isinstance(x,ast.FunctionDef) and x.name=='admin_membros_hype')
        code=ast.get_source_segment(src,func)
        self.assertIn("table('usuarios_cargos_adicionais').delete()",code)
        self.assertIn("if usuarios[0].get('cargo') != BASIC_ROLE:",code)

    def test_template_and_migration(self):
        env=Environment(loader=FileSystemLoader(str(ROOT/'templates')),autoescape=True)
        self.assertIsNotNone(env.get_template('admin_cargos.html'))
        ui=(ROOT/'templates/admin_cargos.html').read_text(encoding='utf-8')
        for marker in ("alterar_cargo_adicional","name=\"cargo_adicional\"",
                       "name=\"acao\" value=\"adicionar\"",
                       "name=\"acao\" value=\"remover\"",
                       "u.cargos_adicionais","csrf_token()","hype_multi_roles.css"):
            self.assertIn(marker,ui)
        sql=(ROOT/'sql/20261128_hype_cargos_adicionais.sql').read_text(encoding='utf-8').lower()
        self.assertIn('create table if not exists public.usuarios_cargos_adicionais',sql)
        self.assertIn('primary key (usuario_email, cargo_id)',sql)
        self.assertIn('enable row level security',sql)
        self.assertNotIn('update public.usuarios_clan',sql)


    def test_cargos_responsive_layout_preserves_all_actions(self):
        template=(ROOT/'templates/admin_cargos.html').read_text(encoding='utf-8')
        css=(ROOT/'static/hype_multi_roles.css').read_text(encoding='utf-8')
        self.assertIn('hype-cargos-page',template)
        self.assertIn('hype-cargos-table-wrap',template)
        self.assertIn('tabindex="0"',template)
        self.assertIn('role="region"',template)
        for label in ('Jogador', 'E-mail', 'Cargo atual / Clã',
                      'Moradia', 'Alterar cargo', 'Cargos adicionais'):
            self.assertIn('data-label="'+label+'"',template)
        self.assertIn("url_for('alterar_cargo_adicional'",template)
        self.assertIn("url_for('alterar_cargo'",template)
        self.assertIn('hype-cargos-table-wrap:focus-visible',css)
        self.assertIn('@media (max-width:1100px)',css)
        self.assertIn('@media (max-width:590px)',css)
        self.assertIn('td[data-label]::before',css)
        self.assertIn('tr[data-player][hidden]{display:none!important}',css)
        self.assertIn('grid-template-columns:minmax(0,1fr);gap:0',css)
        self.assertIn('overflow-x:auto',css)


if __name__ == '__main__':
    unittest.main()
