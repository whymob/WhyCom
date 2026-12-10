"""Finance: Billing Plans, Invoices, Payments, Alerts."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pymongo.errors import OperationFailure
import csv
import io
import math
import re
import unicodedata
from typing import Optional
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from deps import db, mongo_client, get_current_user, require_roles, now_iso, new_id, TOLERANCE
from helpers import audit_log, get_order_or_404, recalc_order_status, compute_alerts

router = APIRouter()


def _import_key(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _parse_import_amount(value) -> float:
    text = str(value or "").strip().replace("€", "").replace(" ", "")
    if not text:
        raise ValueError("valor vazio")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    return round(float(text), 2)


def _parse_import_date(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("data de recebimento obrigatória")
    for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], pattern).date().isoformat()
        except ValueError:
            continue
    raise ValueError("data inválida; use DD/MM/AAAA ou AAAA-MM-DD")


def _read_payment_import(content: bytes, filename: str) -> list[dict]:
    if filename.lower().endswith((".xlsx", ".xls")):
        try:
            import pandas as pd
            frame = pd.read_excel(io.BytesIO(content), dtype=str).fillna("")
            return frame.to_dict(orient="records")
        except Exception as exc:
            raise HTTPException(400, f"Não foi possível ler o Excel: {exc}")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    sample = text[:4096]
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=";,\t,").delimiter
    except csv.Error:
        delimiter = ";" if ";" in sample else ","
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


def _canonical_import_row(raw: dict, index: int) -> dict:
    values = {_import_key(key): value for key, value in raw.items()}
    aliases = {
        "paid_at": ("data_recebimento", "data", "data_pagamento", "paid_at", "date"),
        "external_number": ("numero_fatura_externa", "n_fatura_externa", "no_fatura_externa", "fatura_externa", "numero_externo", "external_invoice_number"),
        "internal_number": ("numero_fatura_interna", "n_fatura_interna", "no_fatura_interna", "numero_fatura", "n_fatura", "no_fatura", "fatura", "invoice_number", "number"),
        "client": ("cliente", "client", "nome_cliente"),
        "amount": ("valor_recebido", "valor_recebido_c_iva", "valor", "amount", "recebido", "total"),
        "method": ("metodo", "metodo_pagamento", "method"),
        "reference": ("referencia", "reference", "id_transacao", "transaction_id"),
    }
    result = {"source_index": index}
    for target, keys in aliases.items():
        result[target] = next((values[key] for key in keys if key in values), "")
    try:
        result["amount"] = _parse_import_amount(result["amount"])
        result["paid_at"] = _parse_import_date(result["paid_at"])
        result["status"] = "validar"
        result["error"] = ""
    except ValueError as exc:
        result["status"] = "erro"
        result["error"] = str(exc)
        result["amount"] = 0.0
        result["paid_at"] = ""
    return result


# ------------- Billing Plan -------------
PLAN_VERSION_CONFLICT = "O plano foi alterado por outro utilizador. Atualize a página e reveja os valores antes de tentar novamente."


async def _advance_plan_version(order, payload, session):
    expected = payload.get("plan_version")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        raise HTTPException(400, "A versão do plano é obrigatória. Atualize a página e tente novamente.")
    current = order.get("plan_version", 0)
    if current != expected:
        raise HTTPException(409, PLAN_VERSION_CONFLICT)
    version_filter = {"plan_version": current} if "plan_version" in order else {"plan_version": {"$exists": False}}
    result = await db.orders.update_one({"id": order["id"], **version_filter}, {"$inc": {"plan_version": 1}}, session=session)
    if result.matched_count != 1:
        raise HTTPException(409, PLAN_VERSION_CONFLICT)


@router.get("/orders/{oid}/plan")
async def get_plan(oid: str, user: dict = Depends(get_current_user)):
    # The version is incremented atomically with every plan change. Checking it
    # on both sides of the read avoids returning lines with an unrelated version.
    for _ in range(5):
        order = await get_order_or_404(oid)
        version = order.get("plan_version", 0)
        lines = await db.plan_lines.find({"order_id": oid}, {"_id": 0}).sort("expected_date", 1).to_list(1000)
        current = await get_order_or_404(oid)
        if current.get("plan_version", 0) == version:
            return {"order_id": oid, "lines": lines, "plan_version": version}
    raise HTTPException(409, PLAN_VERSION_CONFLICT)


@router.put("/orders/{oid}/plan")
async def replace_plan(oid: str, payload: dict, user: dict = Depends(get_current_user)):
    async def replace(session):
        order = await db.orders.find_one({"id": oid}, {"_id": 0}, session=session)
        if not order:
            raise HTTPException(404, "Encomenda não encontrada")
        if order.get("status") == "cancelada":
            raise HTTPException(400, "Encomenda anulada: o plano não pode ser alterado")
        active_invoice = await db.invoices.find_one({"order_id": oid, "status": {"$ne": "anulada"}}, {"_id": 0, "number": 1}, session=session)
        change_reason = str(payload.get("change_reason") or "").strip()
        if active_invoice and user.get("role") != "admin":
            raise HTTPException(403, "A alteração de um plano com faturação ativa requer um administrador")
        if active_invoice and not change_reason:
            raise HTTPException(400, "Indique o motivo da alteração do plano")
        await _advance_plan_version(order, payload, session)
        lines_in = payload.get("lines", [])
        existing = await db.plan_lines.find({"order_id": oid}, {"_id": 0}, session=session).to_list(1000)
        used_ids = {
            ln["id"] for ln in existing
            if _reschedule_cents(ln.get("invoiced_amount") or 0) >= _reschedule_cents(ln.get("value") or 0)
            and _reschedule_cents(ln.get("invoiced_amount") or 0) > 0
        }
        existing_by_id = {ln["id"]: ln for ln in existing}
        existing_ids = {ln["id"] for ln in existing}
        existing_active_total = sum(float(ln.get("value") or 0) for ln in existing if ln.get("status") != "cancelada")
        requested_total = sum(float(ln.get("value") or 0) for ln in lines_in if ln.get("status") != "cancelada")
        if requested_total > float(order.get("total_net") or 0) + TOLERANCE:
            raise HTTPException(400, "O plano de faturação excede o valor da encomenda")
        has_new_line = any(ln.get("id") not in existing_ids for ln in lines_in)
        if has_new_line and existing_active_total + TOLERANCE >= float(order.get("total_net") or 0):
            raise HTTPException(400, "Esta encomenda nao tem valor disponivel para uma nova linha de faturacao")
        new_lines = []
        for ln in lines_in:
            line_id = ln.get("id")
            if line_id and line_id in used_ids:
                continue
            current = existing_by_id.get(line_id)
            if current and _reschedule_cents(current.get("invoiced_amount") or 0) > 0:
                if any(ln.get(field) != current.get(field) for field in ("source_item_key", "type", "description", "expected_date")):
                    raise HTTPException(400, "Os dados de uma linha parcialmente faturada não podem ser alterados")
                invoiced_amount = float(current.get("invoiced_amount") or 0)
                requested_value = float(ln.get("value") or 0)
                if _reschedule_cents(requested_value) < _reschedule_cents(invoiced_amount):
                    raise HTTPException(400, "O valor da linha não pode ficar abaixo do valor já faturado")
                new_lines.append({
                    **current,
                    "value": round(requested_value, 2),
                    "status": "faturada" if _reschedule_cents(requested_value) == _reschedule_cents(invoiced_amount) else "parcialmente_faturada",
                })
                continue
            new_lines.append({
                "id": new_id(),
                "order_id": oid,
                "source_item_key": ln.get("source_item_key"),
                "type": ln.get("type", "projeto"),
                "description": ln.get("description", ""),
                "expected_date": ln.get("expected_date"),
                "value": float(ln.get("value") or 0),
                "invoiced_amount": 0.0,
                "status": "planeada",
                "created_at": now_iso(),
            })
        await db.plan_lines.delete_many({"order_id": oid, "id": {"$nin": list(used_ids)}}, session=session)
        if new_lines:
            await db.plan_lines.insert_many(new_lines, session=session)
        if active_invoice:
            await audit_log(
                "update",
                "billing_plan",
                oid,
                {"active_invoice": active_invoice.get("number")},
                {"line_count": len(new_lines) + len(used_ids)},
                user,
                change_reason,
                session=session,
            )

    try:
        async with mongo_client.start_session() as session:
            await session.with_transaction(replace)
    except OperationFailure as exc:
        if exc.code in (20, 303):
            raise HTTPException(503, "A alteração do plano requer um MongoDB configurado para transações") from exc
        raise
    await recalc_order_status(oid)
    return await get_plan(oid, user)


def _reschedule_cents(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
            raise ValueError()
        return int(amount * 100)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise HTTPException(400, "Indique um valor válido com até duas casas decimais")


@router.post("/orders/{oid}/plan/reschedule")
async def reschedule_plan_balance(oid: str, payload: dict, user: dict = Depends(get_current_user)):
    """Atomically transfer unbilled amounts between existing plan lines."""
    allocations = payload.get("allocations")
    if not isinstance(allocations, list) or not allocations or len(allocations) > 100:
        raise HTTPException(400, "Indique entre uma e 100 transferências")
    moves = []
    for item in allocations:
        if not isinstance(item, dict):
            raise HTTPException(400, "Transferência inválida")
        source, target = item.get("source_line_id"), item.get("target_line_id")
        amount = _reschedule_cents(item.get("value"))
        if not isinstance(source, str) or not isinstance(target, str) or source == target or amount <= 0:
            raise HTTPException(400, "Escolha linhas diferentes e um valor superior a zero")
        moves.append((source, target, amount))
    sources = {source for source, _, _ in moves}
    targets = {target for _, target, _ in moves}
    if sources & targets:
        raise HTTPException(400, "Uma linha não pode ser origem e destino na mesma operação")
    reason = str(payload.get("reason") or "Reprogramação de saldo por faturar").strip()
    if not reason:
        raise HTTPException(400, "Indique o motivo da reprogramação")

    async def transfer(session):
        order = await db.orders.find_one({"id": oid}, {"_id": 0}, session=session)
        if not order:
            raise HTTPException(404, "Encomenda não encontrada")
        if order.get("status") == "cancelada":
            raise HTTPException(400, "Encomenda anulada: o plano não pode ser reprogramado")
        active_invoice = await db.invoices.find_one(
            {"order_id": oid, "status": {"$ne": "anulada"}}, {"_id": 0, "number": 1}, session=session)
        if active_invoice and user.get("role") not in {"admin", "comercial"}:
            raise HTTPException(403, "A reprogramação com faturação ativa requer perfil admin ou comercial")
        await _advance_plan_version(order, payload, session)
        lines = await db.plan_lines.find(
            {"order_id": oid, "status": {"$ne": "cancelada"}}, {"_id": 0}, session=session).to_list(1000)
        by_id = {line["id"]: line for line in lines}
        outgoing, incoming = {}, {}
        for source, target, amount in moves:
            if source not in by_id or target not in by_id:
                raise HTTPException(400, "Linha de plano inválida ou cancelada")
            outgoing[source] = outgoing.get(source, 0) + amount
            incoming[target] = incoming.get(target, 0) + amount
        for target in targets:
            if _reschedule_cents(by_id[target].get("invoiced_amount") or 0) != 0:
                raise HTTPException(400, "O destino não pode ter faturação")
        for source, amount in outgoing.items():
            line = by_id[source]
            available = _reschedule_cents(line.get("value") or 0) - _reschedule_cents(line.get("invoiced_amount") or 0)
            if amount > available:
                raise HTTPException(400, "O valor transferido excede o saldo por faturar da origem")
        changed = []
        timestamp = now_iso()
        for line_id in sorted(sources | targets):
            line = by_id[line_id]
            new_cents = _reschedule_cents(line.get("value") or 0) - outgoing.get(line_id, 0) + incoming.get(line_id, 0)
            invoiced = _reschedule_cents(line.get("invoiced_amount") or 0)
            status = "faturada" if invoiced > 0 and invoiced == new_cents else ("parcialmente_faturada" if invoiced > 0 else "planeada")
            before = {key: line.get(key) for key in ("id", "value", "invoiced_amount", "status", "expected_date")}
            after = {**before, "value": new_cents / 100, "status": status}
            await db.plan_lines.update_one(
                {"id": line_id, "order_id": oid},
                {"$set": {"value": new_cents / 100, "status": status, "rescheduled_at": timestamp}}, session=session)
            changed.append({"before": before, "after": after})
        await db.audit_log.insert_one({
            "id": new_id(), "at": timestamp, "user_id": user.get("id", "system"),
            "user_name": user.get("name", "system"), "action": "reschedule", "entity": "billing_plan",
            "entity_id": oid, "before": {"lines": [c["before"] for c in changed]},
            "after": {"lines": [c["after"] for c in changed],
                      "allocations": [{"source_line_id": s, "target_line_id": t, "value": v / 100} for s, t, v in moves]},
            "reason": reason,
        }, session=session)
        return sum(amount for _, _, amount in moves) / 100

    try:
        async with mongo_client.start_session() as session:
            total = await session.with_transaction(transfer)
    except OperationFailure as exc:
        if exc.code in (20, 303):
            raise HTTPException(503, "A reprogramação requer um MongoDB configurado para transações") from exc
        raise
    await recalc_order_status(oid)
    return {**await get_plan(oid, user), "rescheduled_value": total}

@router.get("/orders/{oid}/reconcile")
async def reconcile(oid: str, user: dict = Depends(get_current_user)):
    # Repara estados históricos calculados antes das regras atuais de
    # faturação/recebimento e mantém a reconciliação como fonte de verdade.
    await recalc_order_status(oid)
    order = await get_order_or_404(oid)
    plan = await db.plan_lines.find({"order_id": oid, "status": {"$ne": "cancelada"}}, {"_id": 0}).to_list(1000)
    invoices = await db.invoices.find({"order_id": oid, "status": {"$ne": "anulada"}}, {"_id": 0}).to_list(1000)
    payments = await db.payments.find({"order_id": oid, "status": {"$ne": "anulado"}}, {"_id": 0}).to_list(1000)
    plan_val = round(sum(p["value"] for p in plan), 2)
    inv_net = round(sum(i["total_net"] for i in invoices), 2)
    inv_gross = round(sum(i.get("total_gross", i["total_net"]) for i in invoices), 2)
    received = round(sum(p["amount"] for p in payments), 2)  # gross
    return {
        "order": {"value": order["total_net"], "vab": order["total_vab"], "status": order["status"]},
        "plan": {"value": plan_val, "count": len(plan)},
        "invoiced": {"value": inv_net, "gross": inv_gross, "count": len(invoices)},
        "received": {"value": received, "count": len(payments)},
        "deltas": {
            "plan_vs_order": round(plan_val - order["total_net"], 2),
            "invoiced_vs_plan": round(inv_net - plan_val, 2),
            "received_vs_invoiced": round(received - inv_gross, 2),
        },
    }


# ------------- Invoices -------------
@router.get("/invoices")
async def list_invoices(order_id: Optional[str] = None, client_id: Optional[str] = None, user: dict = Depends(get_current_user)):
    q = {"order_id": order_id} if order_id else {}
    if client_id:
        client_orders = await db.orders.find({"client_id": client_id}, {"_id": 0, "id": 1}).to_list(None)
        # The order owns the client relationship. A stale invoice client_id
        # must never include another client's order in a client report.
        client_order_ids = [order["id"] for order in client_orders if not order_id or order["id"] == order_id]
        q["order_id"] = {"$in": client_order_ids}
    invoices = await db.invoices.find(q, {"_id": 0}).sort("issued_at", -1).to_list(None if client_id else 2000)
    invoice_ids = [invoice["id"] for invoice in invoices]
    order_ids = {invoice.get("order_id") for invoice in invoices if invoice.get("order_id")}
    plan_line_ids = {line.get("plan_line_id") for invoice in invoices for line in invoice.get("lines", []) if line.get("plan_line_id")}
    orders = await db.orders.find({"id": {"$in": list(order_ids)}}, {"_id": 0, "id": 1, "number": 1, "client_id": 1, "description": 1, "total_net": 1, "total_vab": 1}).to_list(len(order_ids) or 1)
    order_map = {order["id"]: order for order in orders}
    client_ids = {order.get("client_id") for order in orders if order.get("client_id")}
    clients = await db.clients.find({"id": {"$in": list(client_ids)}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(client_ids) or 1)
    client_names = {client["id"]: client.get("name", "-") for client in clients}
    plan_lines = await db.plan_lines.find({"id": {"$in": list(plan_line_ids)}}, {"_id": 0, "id": 1, "expected_date": 1, "value": 1}).to_list(len(plan_line_ids) or 1)
    plan_map = {line["id"]: line for line in plan_lines}
    payments = await db.payments.find({"invoice_id": {"$in": invoice_ids}, "status": {"$ne": "anulado"}}, {"_id": 0, "invoice_id": 1, "amount": 1}).to_list(None if client_id else 5000) if invoice_ids else []
    received_by_invoice = {}
    for payment in payments:
        received_by_invoice[payment["invoice_id"]] = received_by_invoice.get(payment["invoice_id"], 0) + float(payment.get("amount") or 0)

    for invoice in invoices:
        order = order_map.get(invoice.get("order_id"), {})
        planned_lines = [plan_map[line["plan_line_id"]] for line in invoice.get("lines", []) if line.get("plan_line_id") in plan_map]
        planned_value = round(sum(float(line.get("value") or 0) for line in planned_lines), 2)
        order_net = float(order.get("total_net") or 0)
        order_vab = float(order.get("total_vab") or 0)
        invoice["order_description"] = order.get("description") or ""
        invoice["order_client_id"] = order.get("client_id")
        invoice["order_number"] = order.get("number") or invoice.get("order_id") or "-"
        invoice["client_name"] = client_names.get(order.get("client_id"), "-")
        invoice["planned_date"] = min((str(line.get("expected_date") or "") for line in planned_lines if line.get("expected_date")), default="")
        invoice["planned_value"] = planned_value
        invoice["planned_vab"] = round(order_vab * planned_value / order_net, 2) if order_net else 0.0
        invoice["billed_vab"] = round(sum(float(line.get("vab_amount") or 0) for line in invoice.get("lines", [])), 2)
        invoice["display_number"] = invoice.get("external_invoice_number") or ""
        received_amount = round(received_by_invoice.get(invoice["id"], 0), 2)
        invoice["received_amount"] = received_amount
        if invoice.get("status") != "anulada":
            gross = float(invoice.get("total_gross", invoice.get("total_net", 0)) or 0)
            invoice["status"] = "recebida" if abs(received_amount - gross) <= TOLERANCE else ("parcialmente_recebida" if received_amount > TOLERANCE else "emitida")
        gross = float(invoice.get("total_gross", invoice.get("total_net", 0)) or 0)
        outstanding = max(0, gross - received_amount)
        if invoice.get("status") == "anulada":
            invoice["collection_status"] = "anulada"
        elif outstanding <= TOLERANCE:
            invoice["collection_status"] = "recebida"
        else:
            try:
                issued_on = datetime.fromisoformat(str(invoice.get("issued_at") or "").replace("Z", "+00:00")).date()
                is_overdue = (datetime.now().date() - issued_on).days > 30
            except (TypeError, ValueError):
                is_overdue = False
            invoice["collection_status"] = "em_atraso" if is_overdue else "por_receber"
    return invoices


@router.post("/invoices")
async def create_invoice(payload: dict, user: dict = Depends(get_current_user)):
    order_id = payload["order_id"]

    async def create(session):
        order = await db.orders.find_one({"id": order_id}, {"_id": 0}, session=session)
        if not order:
            raise HTTPException(404, "Encomenda não encontrada")
        if order.get("status") == "cancelada":
            raise HTTPException(400, "Encomenda anulada: não é possível emitir faturas")
        await _advance_plan_version(order, payload, session)
        lines_in = payload.get("lines", [])
        if not lines_in:
            raise HTTPException(400, "Fatura deve ter pelo menos 1 linha")
        plan_lines_map = {ln["id"]: ln for ln in await db.plan_lines.find(
            {"order_id": order_id}, {"_id": 0}, session=session).to_list(1000)}
        total_cents = 0
        inv_lines = []
        amounts_by_line = {}
        for ln in lines_in:
            pl = plan_lines_map.get(ln["plan_line_id"])
            if not pl or pl.get("status") == "cancelada":
                raise HTTPException(400, "Linha de plano não encontrada ou cancelada")
            cents = _reschedule_cents(ln["amount"])
            if cents <= 0:
                raise HTTPException(400, "Valor da linha deve ser superior a zero")
            amounts_by_line[pl["id"]] = amounts_by_line.get(pl["id"], 0) + cents
            remaining = _reschedule_cents(pl.get("value") or 0) - _reschedule_cents(pl.get("invoiced_amount") or 0)
            if amounts_by_line[pl["id"]] > remaining:
                raise HTTPException(400, f"Excede saldo por faturar da linha (restante {remaining / 100:.2f}€)")
            amt = cents / 100
            order_net = float(order.get("total_net") or 0)
            order_vab = float(order.get("total_vab") or 0)
            inv_lines.append({
                "plan_line_id": pl["id"], "amount": amt,
                "description": ln.get("description") or pl.get("description", ""),
                "vab_amount": round(order_vab * amt / order_net, 2) if order_net else 0.0,
            })
            total_cents += cents
        total_net = total_cents / 100
        vat_pct = float(payload.get("vat_pct") or 23)
        invoice = {
            "id": new_id(),
            "number": payload.get("number") or f"FT-{datetime.now().year}-{(await db.invoices.count_documents({}, session=session)) + 1:04d}",
            "external_invoice_number": (payload.get("external_invoice_number") or "").strip(),
            "order_id": order_id, "client_id": order["client_id"],
            "issued_at": payload.get("issued_at") or now_iso(), "vat_pct": vat_pct,
            "lines": inv_lines, "total_net": total_net, "total_vat": round(total_net * (vat_pct / 100), 2),
            "received_amount": 0.0, "status": "emitida", "cancel_reason": "",
            "notes": payload.get("notes") or "", "created_at": now_iso(),
        }
        invoice["total_gross"] = round(invoice["total_net"] + invoice["total_vat"], 2)
        # Both invoicing and rescheduling write the plan lines inside transactions.
        # MongoDB retries a transaction if a concurrent writer changes those lines.
        for line_id in sorted(amounts_by_line):
            pl = plan_lines_map[line_id]
            new_cents = _reschedule_cents(pl.get("invoiced_amount") or 0) + amounts_by_line[line_id]
            status = "faturada" if new_cents == _reschedule_cents(pl.get("value") or 0) else "parcialmente_faturada"
            await db.plan_lines.update_one({"id": line_id, "order_id": order_id},
                {"$set": {"invoiced_amount": new_cents / 100, "status": status}}, session=session)
        await db.invoices.insert_one(invoice, session=session)
        invoice.pop("_id", None)
        return invoice

    try:
        async with mongo_client.start_session() as session:
            invoice = await session.with_transaction(create)
    except OperationFailure as exc:
        if exc.code in (20, 303):
            raise HTTPException(503, "A emissão de faturas requer um MongoDB configurado para transações") from exc
        raise
    await recalc_order_status(order_id)
    return invoice

@router.patch("/invoices/{iid}/vab")
async def correct_invoice_vab(iid: str, payload: dict, user: dict = Depends(require_roles("admin"))):
    """Correct line VAB with an admin-only, auditable reason."""
    reason = str((payload or {}).get("reason") or "").strip()
    if not reason:
        raise HTTPException(400, "Motivo da correção do VAB obrigatório")
    invoice = await db.invoices.find_one({"id": iid}, {"_id": 0})
    if not invoice:
        raise HTTPException(404, "Fatura não encontrada")
    if invoice.get("status") == "anulada":
        raise HTTPException(400, "Fatura anulada: o VAB não pode ser corrigido")
    lines = invoice.get("lines") or []
    corrections = (payload or {}).get("lines") or []
    if not lines or not corrections:
        raise HTTPException(400, "A fatura não possui linhas de VAB corrigíveis")
    by_plan_line = {str(item.get("plan_line_id")): item for item in corrections if item.get("plan_line_id")}
    by_index = {int(item["index"]): item for item in corrections if str(item.get("index", "")).isdigit()}
    before_lines = [{**line} for line in lines]
    updated_lines = []
    changed = False
    for index, line in enumerate(lines):
        correction = by_plan_line.get(str(line.get("plan_line_id"))) or by_index.get(index)
        if not correction:
            updated_lines.append(line)
            continue
        try:
            vab_amount = float(correction.get("vab_amount"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Valor de VAB inválido")
        if vab_amount != vab_amount or abs(vab_amount) == float("inf"):
            raise HTTPException(400, "Valor de VAB inválido")
        next_line = {**line, "vab_amount": round(vab_amount, 2)}
        updated_lines.append(next_line)
        changed = changed or next_line.get("vab_amount") != line.get("vab_amount")
    if not changed:
        raise HTTPException(400, "Nenhuma linha foi alterada")
    await db.invoices.update_one({"id": iid}, {"$set": {"lines": updated_lines}})
    await audit_log("vab_correction", "invoice", iid, {"lines": before_lines}, {"lines": updated_lines}, user, reason)
    return await db.invoices.find_one({"id": iid}, {"_id": 0})


@router.patch("/invoices/{iid}/external-reference")
async def update_external_invoice_number(iid: str, payload: dict, user: dict = Depends(require_roles("admin"))):
    invoice = await db.invoices.find_one({"id": iid}, {"_id": 0})
    if not invoice:
        raise HTTPException(404, "Fatura não encontrada")
    external_number = str((payload or {}).get("external_invoice_number") or "").strip()
    before = invoice.get("external_invoice_number", "")
    await db.invoices.update_one(
        {"id": iid},
        {"$set": {"external_invoice_number": external_number}},
    )
    updated = await db.invoices.find_one({"id": iid}, {"_id": 0})
    await audit_log(
        "update",
        "invoice",
        iid,
        {"external_invoice_number": before},
        {"external_invoice_number": external_number},
        user,
    )
    return updated


@router.post("/invoices/{iid}/cancel")
async def cancel_invoice(iid: str, payload: dict, user: dict = Depends(require_roles("admin"))):
    reason = (payload or {}).get("reason", "").strip()
    if not reason:
        raise HTTPException(400, "Motivo de anulação obrigatório")

    async def cancel(session):
        inv = await db.invoices.find_one({"id": iid}, {"_id": 0}, session=session)
        if not inv:
            raise HTTPException(404, "Fatura não encontrada")
        order = await db.orders.find_one({"id": inv["order_id"]}, {"_id": 0}, session=session)
        if not order:
            raise HTTPException(404, "Encomenda não encontrada")
        if order.get("status") == "cancelada":
            raise HTTPException(400, "Encomenda anulada: a fatura nao pode ser alterada")
        if inv["status"] == "anulada":
            raise HTTPException(400, "Fatura ja anulada")
        active_payment = await db.payments.find_one({"invoice_id": iid, "status": {"$ne": "anulado"}}, {"_id": 0, "id": 1}, session=session)
        if active_payment:
            raise HTTPException(400, "Anule primeiro os recebimentos associados a esta fatura")
        await _advance_plan_version(order, payload, session)
        for il in inv["lines"]:
            pl = await db.plan_lines.find_one({"id": il["plan_line_id"]}, session=session)
            if pl:
                new_amt = max(0, _reschedule_cents(pl.get("invoiced_amount") or 0) - _reschedule_cents(il["amount"]))
                status = "planeada" if new_amt == 0 else "parcialmente_faturada"
                await db.plan_lines.update_one({"id": pl["id"]}, {"$set": {"invoiced_amount": new_amt / 100, "status": status}}, session=session)
        await db.invoices.update_one({"id": iid}, {"$set": {"status": "anulada", "cancel_reason": reason}}, session=session)
        await audit_log("cancel", "invoice", iid, {"status": inv.get("status")}, {"status": "anulada"}, user, reason, session=session)
        return inv["order_id"]

    try:
        async with mongo_client.start_session() as session:
            order_id = await session.with_transaction(cancel)
    except OperationFailure as exc:
        if exc.code in (20, 303):
            raise HTTPException(503, "A anulação de faturas requer um MongoDB configurado para transações") from exc
        raise
    await recalc_order_status(order_id)
    return {"ok": True}

# ------------- Payments -------------
@router.get("/payments")
async def list_payments(order_id: Optional[str] = None, invoice_id: Optional[str] = None, user: dict = Depends(get_current_user)):
    q = {}
    if order_id:
        q["order_id"] = order_id
    if invoice_id:
        q["invoice_id"] = invoice_id
    return await db.payments.find(q, {"_id": 0}).sort("paid_at", -1).to_list(2000)


@router.post("/payments/import/preview")
async def preview_payment_import(file: UploadFile = File(...), user: dict = Depends(require_roles("admin"))):
    """Read a bank file and suggest matches without writing any data."""
    content = await file.read()
    if not content:
        raise HTTPException(400, "O ficheiro está vazio")
    raw_rows = _read_payment_import(content, file.filename or "import.csv")
    if not raw_rows:
        raise HTTPException(400, "O ficheiro não possui linhas")
    rows = [_canonical_import_row(raw, index) for index, raw in enumerate(raw_rows)]

    invoices = await db.invoices.find({"status": {"$ne": "anulada"}}, {"_id": 0}).to_list(10000)
    invoice_ids = [item.get("id") for item in invoices if item.get("id")]
    payments = await db.payments.find(
        {"invoice_id": {"$in": invoice_ids}, "status": {"$ne": "anulado"}},
        {"_id": 0, "invoice_id": 1, "amount": 1},
    ).to_list(30000) if invoice_ids else []
    received_by_invoice = {}
    for payment in payments:
        received_by_invoice[payment["invoice_id"]] = received_by_invoice.get(payment["invoice_id"], 0) + float(payment.get("amount") or 0)
    client_ids = {item.get("client_id") for item in invoices if item.get("client_id")}
    clients = await db.clients.find({"id": {"$in": list(client_ids)}}, {"_id": 0, "id": 1, "name": 1}).to_list(5000) if client_ids else []
    client_names = {item["id"]: item.get("name", "") for item in clients}
    invoice_data = []
    for invoice in invoices:
        gross = float(invoice.get("total_gross", invoice.get("total_net", 0)) or 0)
        received = round(received_by_invoice.get(invoice["id"], 0), 2)
        invoice_data.append({
            "invoice": invoice,
            "internal": _import_key(invoice.get("number")),
            "external": _import_key(invoice.get("external_invoice_number")),
            "client": _import_key(client_names.get(invoice.get("client_id"), "")),
            "gross": gross,
            "received": received,
            "open": round(gross - received, 2),
        })

    for row in rows:
        if row["status"] == "erro":
            continue
        external = _import_key(row.get("external_number"))
        internal = _import_key(row.get("internal_number"))
        client = _import_key(row.get("client"))
        candidates = []
        if external:
            candidates = [item for item in invoice_data if item["external"] == external]
        if not candidates and internal:
            candidates = [item for item in invoice_data if item["internal"] == internal]
        if not candidates:
            candidates = [item for item in invoice_data if abs(item["open"] - row["amount"]) <= TOLERANCE and (not client or item["client"] == client)]
        if len(candidates) == 1:
            match = candidates[0]
            row.update({
                "invoice_id": match["invoice"]["id"],
                "invoice_number": match["invoice"].get("number", ""),
                "invoice_external_number": match["invoice"].get("external_invoice_number", ""),
                "client_name": client_names.get(match["invoice"].get("client_id"), ""),
                "invoice_open": round(match["open"], 2),
                "difference": round(row["amount"] - match["open"], 2),
                "match_confidence": "exata" if external or internal or abs(row["amount"] - match["open"]) <= TOLERANCE else "possível",
                "status": "correspondencia_exata" if abs(row["amount"] - match["open"]) <= TOLERANCE else "divergencia_valor",
            })
        elif len(candidates) > 1:
            row.update({"status": "conflito", "error": "Foram encontradas várias faturas possíveis"})
        else:
            row.update({"status": "sem_correspondencia", "error": "Não foi encontrada uma fatura ativa"})
    return {"filename": file.filename or "import.csv", "rows": rows, "summary": {
        "total": len(rows),
        "matched": sum(1 for row in rows if row.get("status") == "correspondencia_exata"),
        "divergent": sum(1 for row in rows if row.get("status") == "divergencia_valor"),
        "unmatched": sum(1 for row in rows if row.get("status") in ("sem_correspondencia", "conflito", "erro")),
    }}


@router.post("/payments/import/confirm")
async def confirm_payment_import(payload: dict, user: dict = Depends(require_roles("admin"))):
    """Create confirmed imported payments after revalidating current balances."""
    rows = (payload or {}).get("rows") or []
    if not rows:
        raise HTTPException(400, "Selecione pelo menos um recebimento")
    prepared = []
    totals_by_invoice = {}
    for row in rows:
        invoice_id = str(row.get("invoice_id") or "")
        try:
            amount = round(float(row.get("amount")), 2)
        except (TypeError, ValueError):
            raise HTTPException(400, "Valor de recebimento inválido")
        if not invoice_id or amount <= 0 or not math.isfinite(amount):
            raise HTTPException(400, "Cada recebimento deve ter uma fatura e um valor válido")
        method = row.get("method") or "transferencia"
        if method not in ("transferencia", "cartao", "mbway", "cheque", "numerario", "outro"):
            method = "outro"
        try:
            paid_at = _parse_import_date(row.get("paid_at"))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        prepared.append({"invoice_id": invoice_id, "amount": amount, "method": method, "paid_at": paid_at, "reference": str(row.get("reference") or "")})
        totals_by_invoice[invoice_id] = totals_by_invoice.get(invoice_id, 0) + amount

    invoices = await db.invoices.find({"id": {"$in": list(totals_by_invoice)}, "status": {"$ne": "anulada"}}, {"_id": 0}).to_list(10000)
    invoice_map = {item["id"]: item for item in invoices}
    active_payments = await db.payments.find({"invoice_id": {"$in": list(totals_by_invoice)}, "status": {"$ne": "anulado"}}, {"_id": 0, "invoice_id": 1, "amount": 1}).to_list(30000)
    received = {}
    for payment in active_payments:
        received[payment["invoice_id"]] = received.get(payment["invoice_id"], 0) + float(payment.get("amount") or 0)
    for invoice_id, imported_total in totals_by_invoice.items():
        invoice = invoice_map.get(invoice_id)
        if not invoice:
            raise HTTPException(400, "Uma das faturas selecionadas já não está ativa")
        gross = float(invoice.get("total_gross", invoice.get("total_net", 0)) or 0)
        open_balance = gross - received.get(invoice_id, 0)
        if imported_total > open_balance + TOLERANCE:
            raise HTTPException(400, f"O recebimento excede o saldo atual da fatura {invoice.get('number')}")

    now = now_iso()
    payments_to_insert = [{"id": new_id(), "invoice_id": row["invoice_id"], "order_id": invoice_map[row["invoice_id"]]["order_id"], "client_id": invoice_map[row["invoice_id"]]["client_id"], "amount": row["amount"], "method": row["method"], "reference": row["reference"], "paid_at": row["paid_at"], "created_at": now, "imported": True} for row in prepared]
    await db.payments.insert_many(payments_to_insert)
    for invoice_id, imported_total in totals_by_invoice.items():
        invoice = invoice_map[invoice_id]
        gross = float(invoice.get("total_gross", invoice.get("total_net", 0)) or 0)
        new_received = round(received.get(invoice_id, 0) + imported_total, 2)
        status = "recebida" if abs(new_received - gross) <= TOLERANCE else "parcialmente_recebida"
        await db.invoices.update_one({"id": invoice_id}, {"$set": {"received_amount": new_received, "status": status}})
        await recalc_order_status(invoice["order_id"])
    await audit_log("import", "payment", payload.get("filename") or "import", {"rows": len(prepared)}, {"rows": len(prepared), "invoice_ids": list(totals_by_invoice)}, user, payload.get("reason", "Importação e conciliação de recebimentos"))
    return {"ok": True, "created": len(payments_to_insert), "invoices": len(totals_by_invoice)}


@router.post("/payments")
async def create_payment(payload: dict, user: dict = Depends(get_current_user)):
    invoice_id = payload["invoice_id"]
    inv = await db.invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Fatura não encontrada")
    order = await get_order_or_404(inv["order_id"])
    if order.get("status") == "cancelada":
        raise HTTPException(400, "Encomenda anulada: não é possível registar recebimentos")
    if inv["status"] == "anulada":
        raise HTTPException(400, "Fatura anulada")
    amount = float(payload["amount"])
    if amount <= 0:
        raise HTTPException(400, "Valor deve ser > 0")
    # Recebimento em valor BRUTO (com IVA) — valida contra total_gross
    inv_gross = inv.get("total_gross", inv["total_net"])
    payments = await db.payments.find({"invoice_id": invoice_id, "status": {"$ne": "anulado"}}, {"_id": 0, "amount": 1}).to_list(5000)
    received_amount = round(sum(float(payment.get("amount") or 0) for payment in payments), 2)
    open_balance = inv_gross - received_amount
    if amount > open_balance + TOLERANCE:
        raise HTTPException(400, f"Valor excede saldo em aberto ({open_balance:.2f}€ c/ IVA)")

    method = payload.get("method", "transferencia")
    if method not in ("transferencia", "cartao", "mbway", "cheque", "numerario", "outro"):
        raise HTTPException(400, "Método de pagamento inválido")

    pay = {
        "id": new_id(),
        "invoice_id": invoice_id,
        "order_id": inv["order_id"],
        "client_id": inv["client_id"],
        "amount": round(amount, 2),
        "method": method,
        "reference": payload.get("reference", ""),
        "paid_at": payload.get("paid_at") or now_iso(),
        "created_at": now_iso(),
    }
    await db.payments.insert_one(pay)
    new_received = received_amount + amount
    inv_status = "recebida" if abs(new_received - inv_gross) <= TOLERANCE else "parcialmente_recebida"
    await db.invoices.update_one({"id": invoice_id}, {"$set": {"received_amount": round(new_received, 2), "status": inv_status}})
    await recalc_order_status(inv["order_id"])
    pay.pop("_id", None)
    return pay


@router.post("/payments/{pid}/cancel")
async def cancel_payment(pid: str, payload: dict, user: dict = Depends(require_roles("admin"))):
    reason = (payload or {}).get("reason", "").strip()
    if not reason:
        raise HTTPException(400, "Motivo de anulação obrigatório")
    payment = await db.payments.find_one({"id": pid}, {"_id": 0})
    order = await get_order_or_404(payment["order_id"]) if payment else None
    if order and order.get("status") == "cancelada":
        raise HTTPException(400, "Encomenda anulada: o recebimento nao pode ser alterado")
    if not payment:
        raise HTTPException(404, "Recebimento não encontrado")
    if payment.get("status") == "anulado":
        raise HTTPException(400, "Recebimento já anulado")

    await db.payments.update_one({"id": pid}, {"$set": {"status": "anulado", "cancel_reason": reason}})
    invoice = await db.invoices.find_one({"id": payment["invoice_id"]}, {"_id": 0})
    if invoice and invoice.get("status") != "anulada":
        active_payments = await db.payments.find({"invoice_id": payment["invoice_id"], "status": {"$ne": "anulado"}}, {"_id": 0, "amount": 1}).to_list(5000)
        received_amount = round(sum(float(item.get("amount") or 0) for item in active_payments), 2)
        gross = float(invoice.get("total_gross", invoice.get("total_net", 0)) or 0)
        invoice_status = "recebida" if abs(received_amount - gross) <= TOLERANCE else ("parcialmente_recebida" if received_amount > TOLERANCE else "emitida")
        await db.invoices.update_one({"id": payment["invoice_id"]}, {"$set": {"received_amount": received_amount, "status": invoice_status}})
    await audit_log("cancel", "payment", pid, {"status": payment.get("status", "ativo"), "amount": payment.get("amount")}, {"status": "anulado"}, user, reason)
    await recalc_order_status(payment["order_id"])
    return {"ok": True}


# ------------- Alerts -------------
@router.get("/dashboard/alerts")
async def alerts(user: dict = Depends(get_current_user)):
    return {"alerts": await compute_alerts()}
