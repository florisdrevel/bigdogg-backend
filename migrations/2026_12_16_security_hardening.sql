-- 2026-12-16: security hardening + performance indexes.
--
-- Run this once in the Supabase SQL editor. It is safe to run again: every
-- step checks first and skips what is already done. Nothing in the backend
-- or the app depends on it, and it does not delete any business data.
--
-- BEFORE YOU RUN
--   * Production must be running backend commit 39337ef or later ("Keep the
--     shared service-role client free of user sessions"). Older builds
--     sometimes queried the database as the logged-in user instead of the
--     service role, and those queries need the policies removed below.
--   * Run the "inspect first" queries and save their output. It is your
--     record of what existed before, in case anything has to be put back
--     (see ROLLBACK at the bottom).
--   * Pick a quiet moment. The whole script runs as one transaction and
--     takes a few seconds; if anything fails, nothing is changed.
--
-- WHY
--   Supabase exposes every table in the public schema through its REST API
--   to anyone holding the public "anon" key (shipped inside the app) or a
--   user login token ("authenticated"). BigDogg does not use that API: the
--   app only talks to our backend, and the backend uses the service role,
--   which bypasses all of this. Some old policies still let a signed-up
--   user read or write rows through that API directly, including one that
--   let any user link themselves as another user's accountant and read
--   their books. This script closes that door completely.


-- ════════════════════════════════════════════════════════════════════
-- INSPECT FIRST (optional, read-only). Select a query and run it alone.
-- ════════════════════════════════════════════════════════════════════
--
-- Every row-level policy in the public schema, with who it applies to:
--   select tablename, policyname, roles, cmd, qual, with_check
--   from pg_policies where schemaname = 'public' order by tablename, policyname;
--
-- Which roles can read or write which tables directly:
--   select table_name, grantee, string_agg(privilege_type, ', ') as privileges
--   from information_schema.role_table_grants
--   where table_schema = 'public' and grantee in ('anon', 'authenticated')
--   group by 1, 2 order by 1, 2;
--
-- Existing indexes:
--   select tablename, indexname, indexdef
--   from pg_indexes where schemaname = 'public' order by tablename, indexname;
--
-- Rows in the unused accountant_clients table. Any row here was NOT made by
-- BigDogg (the backend never writes to it), so keep a copy before dropping:
--   select * from public.accountant_clients;
--
-- Functions in the public schema that run with their owner's rights
-- (worth a look; this script does not change who may call them):
--   select p.proname, pg_get_function_identity_arguments(p.oid) as args
--   from pg_proc p join pg_namespace n on n.oid = p.pronamespace
--   where n.nspname = 'public' and p.prosecdef;
--
-- Old links that will get an expiry date in step 4:
--   select count(*) from public.client_invites
--   where expires_at is null and coalesce(used, false) = false;
--   select count(*) from public.quotes
--   where share_token is not null and share_token_expires_at is null;


begin;

-- Give up instead of hanging if a busy table cannot be locked quickly.
-- Just run the script again a bit later.
set local lock_timeout = '10s';

create temp table if not exists _hardening_report (
  check_name text,
  item       text,
  detail     text
);
truncate _hardening_report;


-- ════════════════════════════════════════════════════════════════════
-- 1. Remove the old accountant-portal policies and the unused table.
-- ════════════════════════════════════════════════════════════════════
-- The accountant portal now works with an emailed link (accountant_invites,
-- read by the backend only). The older design used a table called
-- accountant_clients plus policies that let anyone who added a row there
-- read another user's invoices, expenses, clients and quotes. No code uses
-- accountant_clients any more.

do $$
declare
  p record;
begin
  for p in
    select * from (values
      ('accountant_clients', 'users see own accountants'),
      ('accountant_clients', 'accountants see own clients'),
      ('accountant_clients', 'users update own accountants'),
      ('accountant_clients', 'accountants insert own'),
      ('accountant_invites', 'users see own invites'),
      ('accountant_invites', 'users insert own invites'),
      ('accountant_invites', 'users delete own invites'),
      ('invoices',           'accountant reads invoices'),
      ('invoice_lines',      'accountant reads invoice_lines'),
      ('expenses',           'accountant reads expenses'),
      ('investments',        'accountant reads investments'),
      ('clients',            'accountant reads clients'),
      ('products',           'accountant reads products'),
      ('projects',           'accountant reads projects'),
      ('quotes',             'accountant reads quotes'),
      ('quote_lines',        'accountant reads quote_lines')
    ) as v(tablename, policyname)
  loop
    if exists (
      select 1 from pg_policies pp
      where pp.schemaname = 'public'
        and pp.tablename = p.tablename
        and pp.policyname = p.policyname
    ) then
      insert into _hardening_report
      select 'dropped policy',
             pp.tablename || ' / ' || pp.policyname,
             'roles ' || pp.roles::text || ', ' || pp.cmd
               || coalesce(', using ' || pp.qual, '')
               || coalesce(', check ' || pp.with_check, '')
      from pg_policies pp
      where pp.schemaname = 'public'
        and pp.tablename = p.tablename
        and pp.policyname = p.policyname;
      execute format('drop policy %I on public.%I', p.policyname, p.tablename);
      raise notice 'dropped policy "%" on public.%', p.policyname, p.tablename;
    end if;
  end loop;
end $$;

-- The table itself is only dropped when it is empty. If it has rows, someone
-- created them by hand or through the old hole: the script leaves the table
-- alone (it is harmless once steps 2 and 3 have run) so you can look at the
-- rows first, then drop it yourself with:
--   drop table public.accountant_clients;
do $$
declare
  n bigint;
begin
  if to_regclass('public.accountant_clients') is null then
    raise notice 'public.accountant_clients does not exist, nothing to drop';
    return;
  end if;
  execute 'select count(*) from public.accountant_clients' into n;
  if n > 0 then
    raise notice 'public.accountant_clients has % row(s): NOT dropped, review them first', n;
    return;
  end if;
  begin
    drop table if exists public.accountant_clients;
    raise notice 'dropped empty table public.accountant_clients';
  exception when dependent_objects_still_exist then
    raise notice 'public.accountant_clients NOT dropped: other objects still depend on it';
  end;
end $$;


-- ════════════════════════════════════════════════════════════════════
-- 2. Remove every other policy that applies to app users or the public.
-- ════════════════════════════════════════════════════════════════════
-- These "users manage own ..." policies (quotes, quote_lines, notifications,
-- fcm_device_tokens, bank_transactions, bank_transaction_links,
-- file_imports, user_devices, and anything added in the dashboard) let a
-- logged-in user change their rows directly, skipping the checks the
-- backend does. The backend does not need them.
--
-- Only policies that apply to nobody but anon, authenticated and/or public
-- (= everyone) are removed. Policies "to service_role" and policies for
-- Supabase's own roles (for example supabase_auth_admin) are kept. Nothing
-- in the storage schema is touched.

do $$
declare
  p record;
begin
  for p in
    select tablename, policyname, roles, cmd, qual, with_check
    from pg_policies
    where schemaname = 'public'
      and roles <@ array['anon', 'authenticated', 'public']::name[]
    order by tablename, policyname
  loop
    insert into _hardening_report
    values ('dropped policy',
            p.tablename || ' / ' || p.policyname,
            'roles ' || p.roles::text || ', ' || p.cmd
              || coalesce(', using ' || p.qual, '')
              || coalesce(', check ' || p.with_check, ''));
    execute format('drop policy %I on public.%I', p.policyname, p.tablename);
    raise notice 'dropped policy "%" on public.% (roles %)', p.policyname, p.tablename, p.roles;
  end loop;
end $$;


-- ════════════════════════════════════════════════════════════════════
-- 3. Take away direct table access from the anon key and user logins.
-- ════════════════════════════════════════════════════════════════════
-- Even with no policies, a table without row-level security switched on
-- (referrals, referral_signups, and any table created later) is fully
-- readable and writable by anyone with the anon key. Removing the grants
-- closes that for every table at once, including future ones.
--
-- What keeps working: the backend (service role, re-granted below as a
-- safety net), the Supabase dashboard (postgres role), logins and password
-- resets (Supabase Auth, a different schema), and file storage (storage
-- schema).

grant all on all tables    in schema public to service_role;
grant all on all sequences in schema public to service_role;

revoke all on all tables    in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
revoke all on all functions in schema public from anon, authenticated;

alter default privileges in schema public revoke all on tables    from anon, authenticated;
alter default privileges in schema public revoke all on sequences from anon, authenticated;
alter default privileges in schema public revoke all on functions from anon, authenticated;

-- Supabase also sets defaults for its internal supabase_admin role. Change
-- them too when allowed; on most projects this is not permitted and is
-- skipped with a notice.
do $$
begin
  alter default privileges for role supabase_admin in schema public
    revoke all on tables from anon, authenticated;
  alter default privileges for role supabase_admin in schema public
    revoke all on sequences from anon, authenticated;
  alter default privileges for role supabase_admin in schema public
    revoke all on functions from anon, authenticated;
  raise notice 'default privileges for supabase_admin updated';
exception when others then
  raise notice 'default privileges for supabase_admin not changed (%), this is fine', sqlerrm;
end $$;


-- ════════════════════════════════════════════════════════════════════
-- 4. Give old share links an expiry date.
-- ════════════════════════════════════════════════════════════════════
-- New client-onboarding links expire after 14 days and new quote links
-- 30 days after the quote is e-mailed. Links made before that change have
-- no expiry and would work forever. They now get the same window, counted
-- from today, so nothing stops working right away. Re-sending a quote or
-- creating a new onboarding link issues a fresh window as before.

do $$
declare
  n bigint;
begin
  if exists (select 1 from information_schema.columns
             where table_schema = 'public' and table_name = 'client_invites'
               and column_name = 'expires_at')
     and exists (select 1 from information_schema.columns
                 where table_schema = 'public' and table_name = 'client_invites'
                   and column_name = 'used') then
    update public.client_invites
       set expires_at = now() + interval '14 days'
     where expires_at is null
       and coalesce(used, false) = false;
    get diagnostics n = row_count;
    raise notice 'client_invites: % open invite(s) now expire in 14 days', n;
    insert into _hardening_report
    select 'open link', 'client_invites without expiry', count(*)::text
    from public.client_invites
    where expires_at is null and coalesce(used, false) = false;
  else
    raise notice 'client_invites.expires_at or .used missing, skipped (run token_expiry.sql first)';
  end if;

  if exists (select 1 from information_schema.columns
             where table_schema = 'public' and table_name = 'quotes'
               and column_name = 'share_token_expires_at')
     and exists (select 1 from information_schema.columns
                 where table_schema = 'public' and table_name = 'quotes'
                   and column_name = 'share_token') then
    update public.quotes
       set share_token_expires_at = now() + interval '30 days'
     where share_token is not null
       and share_token_expires_at is null;
    get diagnostics n = row_count;
    raise notice 'quotes: % share link(s) now expire in 30 days', n;
    insert into _hardening_report
    select 'open link', 'quote share links without expiry', count(*)::text
    from public.quotes
    where share_token is not null and share_token_expires_at is null;
  else
    raise notice 'quotes.share_token_expires_at or .share_token missing, skipped (run token_expiry.sql first)';
  end if;
end $$;


-- ════════════════════════════════════════════════════════════════════
-- 5. Indexes for the queries the backend runs most.
-- ════════════════════════════════════════════════════════════════════
-- An index is a lookup table that lets the database find, for example,
-- one user's invoices for a year without reading every invoice. Each line
-- below is one index. An index is skipped when its table or a column is
-- missing, or when an equivalent index already exists. Indexes never
-- change data; they only make reads faster. None of them is unique.

do $$
declare
  ix       record;
  rel      oid;
  want     int2[];
  ncols    int;
  col_list text;
begin
  for ix in
    select * from (values
      ('invoice_lines_invoice_id_idx',           'invoice_lines',                array['invoice_id'],              null),
      ('invoices_user_id_invoice_date_idx',      'invoices',                     array['user_id', 'invoice_date'], null),
      ('invoices_project_id_idx',                'invoices',                     array['project_id'],              'project_id is not null'),
      ('expenses_user_id_expense_date_idx',      'expenses',                     array['user_id', 'expense_date'], null),
      ('expenses_project_id_idx',                'expenses',                     array['project_id'],              'project_id is not null'),
      ('hours_user_id_date_idx',                 'hours',                        array['user_id', 'date'],         null),
      ('hours_project_id_idx',                   'hours',                        array['project_id'],              'project_id is not null'),
      ('trip_registrations_user_id_trip_date_idx','trip_registrations',          array['user_id', 'trip_date'],    null),
      ('investments_user_id_idx',                'investments',                  array['user_id'],                 null),
      ('quotes_user_id_idx',                     'quotes',                       array['user_id'],                 null),
      ('quote_lines_quote_id_idx',               'quote_lines',                  array['quote_id'],                null),
      ('clients_user_id_idx',                    'clients',                      array['user_id'],                 null),
      ('projects_user_id_idx',                   'projects',                     array['user_id'],                 null),
      ('products_user_id_idx',                   'products',                     array['user_id'],                 null),
      ('product_groups_user_id_idx',             'product_groups',               array['user_id'],                 null),
      ('product_group_items_group_id_idx',       'product_group_items',          array['group_id'],                null),
      ('notifications_unread_idx',               'notifications',                array['user_id'],                 'read_at is null'),
      ('ai_usage_user_id_created_at_idx',        'ai_usage',                     array['user_id', 'created_at'],   null),
      ('accountant_portal_access_log_token_idx', 'accountant_portal_access_log', array['token'],                   null),
      ('client_invites_token_idx',               'client_invites',               array['token'],                   null),
      ('subscriptions_user_id_idx',              'subscriptions',                array['user_id'],                 null),
      ('subscriptions_stripe_customer_id_idx',   'subscriptions',                array['stripe_customer_id'],      'stripe_customer_id is not null')
    ) as v(name, tbl, cols, pred)
  loop
    rel := to_regclass(format('public.%I', ix.tbl));
    if rel is null then
      raise notice 'index %: table public.% does not exist, skipped', ix.name, ix.tbl;
      continue;
    end if;

    ncols := array_length(ix.cols, 1);
    select array_agg(a.attnum order by u.ord)
      into want
      from unnest(ix.cols) with ordinality as u(col, ord)
      join pg_attribute a
        on a.attrelid = rel and a.attname = u.col and a.attnum > 0 and not a.attisdropped;
    if want is null or array_length(want, 1) <> ncols then
      raise notice 'index %: a column of public.% (%) does not exist, skipped',
        ix.name, ix.tbl, array_to_string(ix.cols, ', ');
      continue;
    end if;

    if exists (
      select 1
      from pg_index i
      where i.indrelid = rel
        and i.indisvalid
        and i.indnatts >= ncols
        and (i.indkey::int2[])[0:ncols - 1] = want
        and (i.indpred is null or ix.pred is not null)
    ) or to_regclass(format('public.%I', ix.name)) is not null then
      raise notice 'index %: public.% (%) is already indexed, skipped',
        ix.name, ix.tbl, array_to_string(ix.cols, ', ');
      continue;
    end if;

    select string_agg(format('%I', c), ', ' order by o)
      into col_list
      from unnest(ix.cols) with ordinality as t(c, o);
    execute format('create index if not exists %I on public.%I (%s)%s',
                   ix.name, ix.tbl, col_list,
                   case when ix.pred is null then '' else ' where ' || ix.pred end);
    raise notice 'index %: created on public.% (%)', ix.name, ix.tbl, col_list;
  end loop;
end $$;

commit;


-- ════════════════════════════════════════════════════════════════════
-- 6. Verification. This is the result table the SQL editor shows.
-- ════════════════════════════════════════════════════════════════════
-- Expected:
--   * "open policy"            : no rows
--   * "anon/auth table access" : no rows
--   * "dropped policy"         : what this run removed (empty on a re-run)
--   * "open link"              : 0 and 0
--   * "kept policy"            : only service_role or Supabase-internal ones
--   * "accountant_clients"     : gone (or "still exists" if it had rows, see step 1)
--   * "index"                  : the indexes on the tables above

select check_name, item, detail
from _hardening_report
union all
select 'open policy', tablename || ' / ' || policyname, roles::text
from pg_policies
where schemaname = 'public'
  and roles && array['anon', 'authenticated', 'public']::name[]
union all
select 'kept policy', tablename || ' / ' || policyname, roles::text
from pg_policies
where schemaname = 'public'
union all
select 'anon/auth table access', c.relname, r.rolname
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
cross join (select rolname from pg_roles where rolname in ('anon', 'authenticated')) r
where n.nspname = 'public'
  and c.relkind in ('r', 'v', 'm', 'p', 'f')
  and has_table_privilege(r.rolname, c.oid, 'select, insert, update, delete')
union all
select 'accountant_clients',
       case when to_regclass('public.accountant_clients') is null then 'gone' else 'still exists' end,
       null

union all
select 'index', tablename || ' / ' || indexname, indexdef
from pg_indexes
where schemaname = 'public'
  and tablename in ('invoice_lines', 'invoices', 'expenses', 'hours', 'trip_registrations',
                    'investments', 'quotes', 'quote_lines', 'clients', 'projects', 'products',
                    'product_groups', 'product_group_items', 'notifications', 'ai_usage',
                    'accountant_portal_access_log', 'client_invites', 'subscriptions')
order by 1, 2;


-- ════════════════════════════════════════════════════════════════════
-- ROLLBACK (only if something turns out to need direct database access)
-- ════════════════════════════════════════════════════════════════════
-- Restore the table grants Supabase gives by default:
--   grant all on all tables    in schema public to anon, authenticated;
--   grant all on all sequences in schema public to anon, authenticated;
--   grant all on all functions in schema public to anon, authenticated;
--   alter default privileges in schema public grant all on tables    to anon, authenticated;
--   alter default privileges in schema public grant all on sequences to anon, authenticated;
--   alter default privileges in schema public grant all on functions to anon, authenticated;
-- Policies: re-create a specific one from the "inspect first" output or the
-- "dropped policy" rows above. Never re-create the accountant_* policies.
-- Indexes can stay; they are harmless. Expiry dates can be cleared with
--   update public.quotes set share_token_expires_at = null where ...;
