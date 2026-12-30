-- GTI durable runtime + notification outbox (candidate only)
-- Apply manually to the existing GTI-BTCUSDT-RECOVERY-TEST Supabase project.
-- Backend-only access: service_role. Never expose the service key in clients.

create table if not exists public.gti_runtime_state (
    singleton_id smallint primary key default 1 check (singleton_id = 1),
    state jsonb not null default '{}'::jsonb,
    ntfy_cooldown_until timestamptz,
    updated_at timestamptz not null default now()
);

create table if not exists public.gti_notification_outbox (
    event_id text primary key,
    trade_id text not null,
    payload jsonb not null,
    status text not null default 'pending'
        check (status in ('pending', 'accepted')),
    attempts integer not null default 0 check (attempts >= 0),
    created_at timestamptz not null default now(),
    last_attempt_at timestamptz,
    accepted_at timestamptz,
    last_error text
);

create index if not exists gti_notification_outbox_pending_idx
    on public.gti_notification_outbox (created_at)
    where status = 'pending';

alter table public.gti_runtime_state enable row level security;
alter table public.gti_notification_outbox enable row level security;

revoke all on public.gti_runtime_state from anon, authenticated;
revoke all on public.gti_notification_outbox from anon, authenticated;
grant select, insert, update, delete on public.gti_runtime_state to service_role;
grant select, insert, update, delete on public.gti_notification_outbox to service_role;

create or replace function public.gti_runtime_load()
returns jsonb
language sql
security definer
set search_path = ''
as $$
    select jsonb_build_object(
        'state', coalesce((select state from public.gti_runtime_state where singleton_id = 1), '{}'::jsonb),
        'ntfy_cooldown_until', (select ntfy_cooldown_until from public.gti_runtime_state where singleton_id = 1),
        'pending_exits', coalesce((
            select jsonb_agg(jsonb_build_object(
                'event_id', event_id,
                'trade_id', trade_id,
                'payload', payload,
                'attempts', attempts,
                'created_at', created_at,
                'last_attempt_at', last_attempt_at,
                'last_error', last_error
            ) order by created_at)
            from public.gti_notification_outbox
            where status = 'pending'
        ), '[]'::jsonb),
        'accepted_exit_ids', coalesce((
            select jsonb_agg(event_id order by accepted_at desc)
            from public.gti_notification_outbox
            where status = 'accepted'
        ), '[]'::jsonb)
    );
$$;

create or replace function public.gti_runtime_save(
    p_state jsonb,
    p_ntfy_cooldown_until timestamptz
)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
    insert into public.gti_runtime_state(singleton_id, state, ntfy_cooldown_until, updated_at)
    values (1, coalesce(p_state, '{}'::jsonb), p_ntfy_cooldown_until, now())
    on conflict (singleton_id) do update
       set state = excluded.state,
           ntfy_cooldown_until = excluded.ntfy_cooldown_until,
           updated_at = now();
end;
$$;

create or replace function public.gti_exit_enqueue(
    p_event_id text,
    p_trade_id text,
    p_payload jsonb
)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
declare
    inserted_count integer;
begin
    insert into public.gti_notification_outbox(event_id, trade_id, payload)
    values (p_event_id, p_trade_id, p_payload)
    on conflict (event_id) do nothing;
    get diagnostics inserted_count = row_count;
    return inserted_count = 1;
end;
$$;

create or replace function public.gti_exit_attempt(
    p_event_id text,
    p_error text default null
)
returns void
language sql
security definer
set search_path = ''
as $$
    update public.gti_notification_outbox
       set attempts = attempts + 1,
           last_attempt_at = now(),
           last_error = p_error
     where event_id = p_event_id and status = 'pending';
$$;

create or replace function public.gti_exit_accept(p_event_id text)
returns void
language sql
security definer
set search_path = ''
as $$
    update public.gti_notification_outbox
       set status = 'accepted',
           accepted_at = now(),
           last_error = null
     where event_id = p_event_id and status = 'pending';
$$;

revoke all on function public.gti_runtime_load() from public, anon, authenticated;
revoke all on function public.gti_runtime_save(jsonb, timestamptz) from public, anon, authenticated;
revoke all on function public.gti_exit_enqueue(text, text, jsonb) from public, anon, authenticated;
revoke all on function public.gti_exit_attempt(text, text) from public, anon, authenticated;
revoke all on function public.gti_exit_accept(text) from public, anon, authenticated;

grant execute on function public.gti_runtime_load() to service_role;
grant execute on function public.gti_runtime_save(jsonb, timestamptz) to service_role;
grant execute on function public.gti_exit_enqueue(text, text, jsonb) to service_role;
grant execute on function public.gti_exit_attempt(text, text) to service_role;
grant execute on function public.gti_exit_accept(text) to service_role;
