from __future__ import annotations

from decimal import Decimal
from typing import Any
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from db import get_cursor
from .config import settings
from .ledger_batches import PROJECT_VAULT_PROFILES, _err, _ok

router = APIRouter()


def _to_dec(val: Any) -> Decimal:
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal("0")


def _fetch_report_data(cur: Any) -> dict[str, Any]:
    cur.execute(
        """
        SELECT r.account_id, r.account_name, r.balance::text,
               r.account_balance_status, r.last_updated::text,
               a.id::text AS account_uuid,
               'KZT'::text AS currency_code
        FROM reports.v_active_account_report r
        LEFT JOIN dicts.accounts a
               ON a.account_id = r.account_id OR a.id::text = r.account_id
        LEFT JOIN dicts.dicts_currencies c
               ON c.id = a.currency
        ORDER BY r.account_id
        """
    )
    acc_rows = cur.fetchall()

    cur.execute(
        """
        SELECT s.snapshot_id::text, s.account_id, s.balance::text,
               s.snapshot_date::text, s.snapshot_time::text, s.status,
               s.tr_id, s.captured_at::text, s.raw_payload,
               a.account_id AS acc_code
        FROM processing.mobile_snapshot_pre_staging s
        LEFT JOIN dicts.accounts a
               ON a.id::text = s.account_id OR a.account_id = s.account_id
        WHERE s.status IN ('pending', 'needs_attention')
        ORDER BY s.captured_at DESC
        LIMIT 30
        """
    )
    snap_rows = cur.fetchall()

    cur.execute(
        """
        SELECT DISTINCT ON (account_id)
               account_id, balance::text, registration_date::text, tr_id
        FROM public.acc_balance_snapshot_register
        ORDER BY account_id, registration_date DESC, code DESC
        """
    )
    last_reg_by_code = {
        r[0]: {"balance": r[1], "date": r[2], "tr_id": r[3]}
        for r in cur.fetchall()
    }

    acc_names = [r[1] for r in acc_rows if r[1]]
    tx_by_name: dict[str, list[dict[str, Any]]] = {name: [] for name in acc_names}
    if acc_names:
        cur.execute(
            """
            WITH ranked AS (
                SELECT code,
                       operation_date::text AS op_date,
                       operation_time::text AS op_time,
                       entity_name,
                       category_name,
                       contragent_from_name,
                       contragent_from_address,
                       contragent_to_name,
                       contragent_to_address,
                       account_name,
                       type_name,
                       amount::text AS amount,
                       ROW_NUMBER() OVER (
                           PARTITION BY account_name
                           ORDER BY code DESC
                       ) AS rn
                FROM reports.transactions
                WHERE account_name = ANY(%s)
            )
            SELECT code, op_date, op_time, entity_name, category_name,
                   contragent_from_name, contragent_from_address,
                   contragent_to_name, contragent_to_address,
                   account_name, type_name, amount
            FROM ranked
            WHERE rn BETWEEN 1 AND 10
            ORDER BY account_name, code DESC
            """,
            (acc_names,),
        )
        for tr in cur.fetchall():
            tx_by_name.setdefault(tr[9], []).append(
                {
                    "code": tr[0],
                    "operation_date": tr[1] or "",
                    "operation_time": (tr[2] or "")[:5],
                    "entity_name": tr[3] or "",
                    "category_name": tr[4] or "",
                    "contragent_from_name": tr[5] or "",
                    "contragent_from_address": tr[6] or "",
                    "contragent_to_name": tr[7] or "",
                    "contragent_to_address": tr[8] or "",
                    "type_name": tr[10] or "",
                    "amount": tr[11] or "0",
                }
            )

    snap_by_code: dict[str, dict[str, Any]] = {}
    pending_snapshots: list[dict[str, Any]] = []
    for s in snap_rows:
        raw = s[8] if isinstance(s[8], dict) else {}
        rec = raw.get("reconcile_result") if isinstance(raw.get("reconcile_result"), dict) else {}
        acc_code = s[9] or s[1]
        snap_obj = {
            "snapshot_id": s[0],
            "account_id": acc_code,
            "raw_account_id": s[1],
            "balance": s[2],
            "snapshot_date": s[3] or "",
            "snapshot_time": (s[4] or "")[:5],
            "status": s[5],
            "tr_id": s[6] or "",
            "captured_at": s[7] or "",
            "reconcile": rec,
        }
        pending_snapshots.append(snap_obj)
        if acc_code not in snap_by_code:
            snap_by_code[acc_code] = snap_obj

    accounts: list[dict[str, Any]] = []
    for r in acc_rows:
        acc_code, acc_name, calc_bal_str, status, last_upd, acc_uuid, currency = r
        snap = snap_by_code.get(acc_code) or (snap_by_code.get(acc_uuid) if acc_uuid else None)
        last_reg = last_reg_by_code.get(acc_code)
        attention: dict[str, Any] | None = None

        if snap is not None or status != "verified":
            if snap is not None:
                snap_dec = _to_dec(snap["balance"])
                calc_dec = _to_dec(calc_bal_str)
                diff_dec = snap_dec - calc_dec
                rec = snap.get("reconcile") or {}
                scenario = rec.get("action_scenario") or ""
                if not scenario:
                    if diff_dec == Decimal("0"):
                        scenario = "Баланс снимка совпадает с расчётным остатком; требуется подтверждение сверки."
                    elif diff_dec.is_signed():
                        scenario = "Факт по снимку меньше расчётного: проверьте неучтённый расход или перевод."
                    else:
                        scenario = "Факт по снимку больше расчётного: проверьте неучтённый приход или корректировку."
                attention = {
                    "snapshot_id": snap["snapshot_id"],
                    "snapshot_status": snap["status"],
                    "snapshot_balance": snap["balance"],
                    "ledger_balance": calc_bal_str,
                    "discrepancy": f"{diff_dec:.4f}",
                    "snapshot_date": snap["snapshot_date"],
                    "snapshot_time": snap["snapshot_time"],
                    "tr_id": snap["tr_id"],
                    "last_verified_balance": last_reg["balance"] if last_reg else "",
                    "last_verified_date": last_reg["date"] if last_reg else "",
                    "action_scenario": scenario,
                }
            else:
                attention = {
                    "snapshot_id": "",
                    "snapshot_status": status,
                    "snapshot_balance": "",
                    "ledger_balance": calc_bal_str,
                    "discrepancy": "",
                    "snapshot_date": "",
                    "snapshot_time": "",
                    "tr_id": last_reg["tr_id"] if last_reg else "",
                    "last_verified_balance": last_reg["balance"] if last_reg else "",
                    "last_verified_date": last_reg["date"] if last_reg else "",
                    "action_scenario": "Требуется новый снимок баланса для сверки счёта.",
                }

        accounts.append(
            {
                "account_id": acc_code,
                "account_name": acc_name,
                "balance": calc_bal_str,
                "status": status,
                "last_updated": last_upd,
                "currency": currency,
                "attention": attention,
                "recent_transactions": tx_by_name.get(acc_name, []),
            }
        )

    cur.execute("SELECT id::text, verified_at::text, total_accounts_processed, verified_count, total_balance_sum::text, verification_hash, last_tx_code FROM reports.get_verification_log(10)")
    verification_log = [
        {
            "id": v[0],
            "verified_at": v[1] or "",
            "total_accounts": v[2],
            "verified_count": v[3],
            "total_balance_sum": v[4] or "0",
            "verification_hash": v[5] or "",
            "last_tx_code": v[6] or 0,
        }
        for v in cur.fetchall()
    ]
    return {"accounts": accounts, "pending_snapshots": pending_snapshots, "verification_log": verification_log}


@router.get("/api/v1/projects/{project}/ledger/accounts-report")
def get_accounts_report(project: str) -> JSONResponse:
    if project not in settings.allowed_projects:
        return _err("PROJECT_NOT_ALLOWED", f"Project '{project}' is not allowed", 404)
    vault_project = PROJECT_VAULT_PROFILES.get(project, project)
    with get_cursor(vault_project) as cur:
        data = _fetch_report_data(cur)
    return _ok(data)


@router.post("/api/v1/projects/{project}/ledger/reconcile")
def run_ledger_reconcile(project: str) -> JSONResponse:
    if project not in settings.allowed_projects:
        return _err("PROJECT_NOT_ALLOWED", f"Project '{project}' is not allowed", 404)
    vault_project = PROJECT_VAULT_PROFILES.get(project, project)
    with get_cursor(vault_project) as cur:
        cur.execute("SELECT * FROM processing.process_all_pending_snapshots()")
        snap_results = cur.fetchall()
        cur.execute("SELECT public.refresh_account_state_report()")
        data = _fetch_report_data(cur)
        data["processed_count"] = len(snap_results)
    return _ok(data)
