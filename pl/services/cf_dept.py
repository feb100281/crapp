"""Подразделение у строк ДДС (витрина dashboard_cash_flow) — по тем же правилам, что в P&L."""

from __future__ import annotations

from django.db import connection

TABLE = "dashboard_cash_flow"
INTERNAL = 4                                   # внутригрупповые: переводы, конвертации — без подразделения


def refresh(log=lambda *_: None) -> int:
    from dashboard.models import CashFlow

    from ..models import CFPLMap, Department
    from .build import DeptResolver, src_key
    from .seed import COMMON, COMPANY

    with connection.cursor() as cur:
        if TABLE not in connection.introspection.table_names():
            return 0
        cols = {c.name for c in connection.introspection.get_table_description(cur, TABLE)}
        if "department" not in cols:
            cur.execute(f"ALTER TABLE {TABLE} ADD COLUMN department varchar(100)")
    common = Department.objects.get(name=COMMON)
    company = Department.objects.filter(name=COMPANY).first()
    resolver = DeptResolver(common, company)
    from .build import split_shares

    splits = {k: max(v, key=lambda x: x[1])[0] for k, v in split_shares().items()}   # в ДДС — большая часть
    maps = {m.cf_item.code: m for m in CFPLMap.objects.select_related(
        "cf_item", "account", "department", "fallback_account")}
    updates = []
    for pk, d, source, cf, amount, text, cp, inn, line_id, jl_id, ba_id, act, conv in (
            CashFlow.objects.exclude(source__in=["OPENING", "FX"]).values_list(
                "id", "date", "source", "cf_code", "amount_rub", "description", "cp_name", "inn",
                "line_id", "journal_line_id", "ba_id", "activity", "is_conversion").iterator(chunk_size=5000)):
        if act == INTERNAL or conv or not cf:
            updates.append((None, pk))
            continue
        m = maps.get(cf)
        key = src_key(source, line_id, jl_id, d, ba_id, amount or 0.0, cp, text)
        acc = (m.account or m.fallback_account) if m else None
        section = acc.section if acc else 0
        dept = splits.get(key) or resolver.find(key, d, cf, inn, text, m.department if m else None, section)[0]
        updates.append((dept.name, pk))
    # у витрины от DuckDB нет индекса по id — обновляем одним проходом через временную таблицу
    with connection.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS _cf_dept")
        cur.execute("CREATE TEMP TABLE _cf_dept (id integer PRIMARY KEY, department varchar(100))")
        cur.executemany("INSERT INTO _cf_dept (department, id) VALUES (%s, %s)", updates)
        cur.execute(f"UPDATE {TABLE} SET department = (SELECT department FROM _cf_dept WHERE _cf_dept.id = {TABLE}.id)")
        cur.execute("DROP TABLE _cf_dept")
    log(f"     подразделения в ДДС: {sum(1 for u in updates if u[0])} строк")
    return len(updates)
