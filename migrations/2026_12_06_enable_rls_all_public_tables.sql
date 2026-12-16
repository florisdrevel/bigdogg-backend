-- Enable Row-Level Security on every table in the public schema that lacks it.
-- The backend uses the service-role key (bypasses RLS) and the app only uses
-- Supabase Auth, so no policies are needed: anon/authenticated get no direct access.
-- This does not remove policies that already exist; see
-- 2026_12_16_security_hardening.sql for that.

-- 1. See which tables are currently exposed:
select tablename from pg_tables where schemaname = 'public' and not rowsecurity order by 1;

-- 2. Lock them down:
do $$
declare t record;
begin
  for t in select tablename from pg_tables where schemaname = 'public' and not rowsecurity loop
    execute format('alter table public.%I enable row level security', t.tablename);
    raise notice 'RLS enabled on public.%', t.tablename;
  end loop;
end $$;

-- 3. Verify: should return zero rows.
select tablename from pg_tables where schemaname = 'public' and not rowsecurity;
