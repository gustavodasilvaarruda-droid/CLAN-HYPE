-- CLAN HYPE · cargos adicionais (aditivo, preserva usuarios_clan.cargo)
-- A tabela não concede membresia HYPE nem altera cargos/mods existentes.
create table if not exists public.usuarios_cargos_adicionais (
    usuario_email text not null references public.usuarios_clan(email) on delete cascade,
    cargo_id text not null references public.cargos(id) on delete cascade,
    atribuido_por text,
    created_at timestamptz not null default now(),
    constraint usuarios_cargos_adicionais_pkey primary key (usuario_email, cargo_id)
);
create index if not exists idx_hype_cargos_adicionais_cargo
    on public.usuarios_cargos_adicionais (cargo_id);
alter table public.usuarios_cargos_adicionais enable row level security;
comment on table public.usuarios_cargos_adicionais is
    'Cargos complementares, administrados exclusivamente pelo backend. O cargo principal continua em usuarios_clan.cargo.';
