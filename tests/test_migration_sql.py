"""Static checks on the 2026-12-16 security-hardening migration."""
import re
from pathlib import Path

SQL = (
    Path(__file__).resolve().parent.parent
    / "migrations" / "2026_12_16_security_hardening.sql"
)


def _code() -> str:
    lines = []
    for line in SQL.read_text(encoding="utf-8").splitlines():
        lines.append(line.split("--", 1)[0])
    return re.sub(r"\s+", " ", "\n".join(lines)).lower()


def test_file_is_non_empty_sql():
    code = _code()
    assert code.strip()
    assert code.count("$$") % 2 == 0
    assert "begin;" in code and "commit;" in code
    assert code.index("begin;") < code.index("commit;")


def test_only_accountant_clients_table_is_dropped():
    dropped = re.findall(r"drop table (?:if exists )?([\w.\"]+)", _code())
    assert dropped
    assert set(dropped) == {"public.accountant_clients"}


def test_no_data_destroying_statements():
    code = _code()
    for bad in ("truncate public", "delete from", "drop schema", " cascade",
                "drop column", "drop index"):
        assert bad not in code, bad


def test_policy_sweep_keeps_service_role_and_storage():
    code = _code()
    assert "roles <@ array['anon', 'authenticated', 'public']::name[]" in code
    assert "storage." not in code
    assert "from anon, authenticated" in code
    assert "from service_role" not in code
    assert "grant all on all tables in schema public to service_role" in code


def test_indexes_are_plain_and_guarded():
    code = _code()
    assert "concurrently" not in code
    assert "create unique" not in code
    assert "unique index" not in code
    assert "create index if not exists %i on public.%i" in code
    assert "to_regclass(format('public.%i', ix.tbl))" in code


def test_index_columns_match_backend_queries():
    code = _code()
    for table, cols in [
        ("invoice_lines", "'invoice_id'"),
        ("invoices", "'user_id', 'invoice_date'"),
        ("expenses", "'user_id', 'expense_date'"),
        ("hours", "'user_id', 'date'"),
        ("trip_registrations", "'user_id', 'trip_date'"),
        ("notifications", "'user_id'"),
    ]:
        assert f"'{table}', array[{cols}]" in code, table


def test_backfills_only_touch_open_tokens():
    code = _code()
    assert (
        "update public.client_invites set expires_at = now() + interval '14 days' "
        "where expires_at is null and coalesce(used, false) = false;"
    ) in code
    assert (
        "update public.quotes set share_token_expires_at = now() + interval '30 days' "
        "where share_token is not null and share_token_expires_at is null;"
    ) in code
