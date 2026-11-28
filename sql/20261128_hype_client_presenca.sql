-- Presença autenticada do HYPE Client (somente informativa).
-- Nunca usar estes registros como autorização para baixar/rodar qualquer módulo.
-- Somente o backend (service_role) consulta/grava; client Fabric chama API Flask.
create table if not exists public.hype_client_presenca (
    usuario_email text primary key
        references public.usuarios_clan(email) on delete cascade,
    versao_cliente text not null
        check (char_length(versao_cliente) between 1 and 80),
    mods_reportados text[] not null default array['hypeclient']::text[],
    ultimo_sinal_em timestamptz not null default now()
);

create index if not exists idx_hype_client_presenca_ultimo_sinal
    on public.hype_client_presenca (ultimo_sinal_em desc);

alter table public.hype_client_presenca enable row level security;
revoke all on table public.hype_client_presenca from PUBLIC, anon, authenticated;
grant select, insert, update, delete on table public.hype_client_presenca to service_role;

comment on table public.hype_client_presenca is
    'Último sinal autenticado do HYPE Client, sem IP, coordenadas ou dados de mods de terceiros; não confere permissões.';
comment on column public.hype_client_presenca.mods_reportados is
    'Informativo; contém apenas hypeclient nesta etapa. Nunca validar autorização com base nesta lista.';
