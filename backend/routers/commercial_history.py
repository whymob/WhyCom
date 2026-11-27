"""Shared commercial notes, clarification requests and linked history."""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from deps import db, get_current_user, new_id, now_iso
from helpers import audit_log

router = APIRouter()
COLLECTIONS = {"lead": "leads", "opportunity": "opportunities", "proposal": "proposals"}
ACTIVE_STATUSES = {
    "lead": {"nova", "em_qualificacao"},
    "opportunity": {"aberta", "em_analise"},
    "proposal": {"em_elaboracao", "enviada", "em_negociacao"},
}
LABELS = {"lead": "Lead", "opportunity": "Oportunidade", "proposal": "Proposta"}


class NoteCreate(BaseModel):
    text: str = Field(min_length=1, max_length=10000)

    @field_validator("text")
    @classmethod
    def nonblank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Escreva uma nota")
        return value


class ClarificationUpdate(BaseModel):
    clarification_requested: bool = Field(strict=True)


def commercial_collection(kind):
    if kind not in COLLECTIONS:
        raise HTTPException(404, "Tipo de registo inválido")
    return db[COLLECTIONS[kind]]


def check_access(record, user):
    if user.get("role") not in {"admin", "ceo"} and record.get("owner_id") != user.get("id"):
        raise HTTPException(403, "Só pode atualizar notas e ações da sua carteira")


async def commercial_record(kind, record_id, user, *, write=False):
    collection = commercial_collection(kind)
    record = await collection.find_one({"id": record_id}, {"_id": 0})
    if not record:
        raise HTTPException(404, "Registo não encontrado")
    check_access(record, user)
    if write and record.get("status") not in ACTIVE_STATUSES[kind]:
        raise HTTPException(400, "Só pode atualizar notas e pedidos de esclarecimento em registos ativos")
    return collection, record


async def validate_commercial_patch(kind, before, payload, user):
    """Protect history from free-form PATCH and enforce the same scope everywhere."""
    if "follow_up_history" in payload:
        raise HTTPException(422, "O histórico só pode ser atualizado através das ações de follow-up")
    if "clarification_requested" in payload and type(payload["clarification_requested"]) is not bool:
        raise HTTPException(422, "Pedido de esclarecimento deve ser Sim ou Não")
    if "notes" in payload and (not isinstance(payload["notes"], str) or len(payload["notes"]) > 10000):
        raise HTTPException(422, "As notas devem ser texto com até 10000 caracteres")
    watched = {"notes", "clarification_requested", "next_follow_up_date", "next_follow_up_type"}
    defaults = {"notes": "", "clarification_requested": False, "next_follow_up_date": None, "next_follow_up_type": "follow_up"}
    changed = any(key in payload and payload[key] != before.get(key, defaults[key]) for key in watched)
    if changed:
        check_access(before, user)
        if before.get("status") not in ACTIVE_STATUSES[kind]:
            raise HTTPException(400, "Notas e ações só podem ser atualizadas em registos ativos")


async def audit_clarification(kind, before, after, user):
    old, new = bool(before.get("clarification_requested")), bool(after.get("clarification_requested"))
    if old != new:
        await db.commercial_notes.insert_one({
            "id": new_id(), "entity_kind": kind, "entity_id": before["id"],
            "action": "clarification_changed",
            "text": "Pedido de esclarecimento marcado (Não → Sim)." if new else "Pedido de esclarecimento desmarcado (Sim → Não).",
            "previous_value": old, "new_value": new,
            "created_at": after.get("updated_at") or now_iso(),
            "author_id": user["id"],
            "author_name": user.get("name") or user.get("email") or "Utilizador",
        })
        await audit_log("clarification_changed", kind, before["id"],
                        {"clarification_requested": old}, {"clarification_requested": new}, user)


async def linked_records(kind, record):
    """Follow parents, never descendants; copied legacy actions are deduplicated later."""
    pending = [(kind, record)]
    records, seen = [], set()
    while pending:
        current_kind, current = pending.pop()
        key = (current_kind, current["id"])
        if key in seen:
            continue
        seen.add(key)
        records.append((current_kind, current))
        parents = []
        if current_kind == "opportunity" and current.get("lead_id"):
            parents.append(("lead", current["lead_id"]))
        if current_kind == "proposal":
            if current.get("opportunity_id"):
                parents.append(("opportunity", current["opportunity_id"]))
            if current.get("previous_proposal_id"):
                parents.append(("proposal", current["previous_proposal_id"]))
        for parent_kind, parent_id in parents:
            if (parent_kind, parent_id) not in seen:
                parent = await commercial_collection(parent_kind).find_one({"id": parent_id}, {"_id": 0})
                if parent:
                    pending.append((parent_kind, parent))
    return records


def source_label(kind, record):
    return f"{LABELS[kind]} · {record.get('number') or record.get('description') or record['id']}"


@router.get("/commercial/{kind}/{record_id}/notes")
async def list_notes(kind: str, record_id: str, page: int = Query(1, ge=1),
                     page_size: int = Query(20, ge=1, le=100), user: dict = Depends(get_current_user)):
    _, record = await commercial_record(kind, record_id, user)
    records = await linked_records(kind, record)
    sources = {(k, r["id"]): source_label(k, r) for k, r in records}
    query = {"$or": [{"entity_kind": k, "entity_id": r["id"]} for k, r in records]}
    # Fetch only the prefix needed for this page, then merge legacy actions in memory.
    total_notes = await db.commercial_notes.count_documents(query)
    notes = await db.commercial_notes.find(query, {"_id": 0}).sort([("created_at", -1), ("id", -1)]).limit(page * page_size).to_list(page * page_size)
    entries = [{**note, "source": sources[(note["entity_kind"], note["entity_id"])], "action": note.get("action", "note")} for note in notes]
    legacy = {}
    # Ancestors first so a copied action retains its original source.
    for parent_kind, parent in reversed(records):
        for index, action in enumerate(parent.get("follow_up_history") or []):
            action_id = action.get("id") or f"{parent_kind}-{parent['id']}-{index}"
            if action_id in legacy:
                continue
            legacy[action_id] = {
                "id": action_id, "text": action.get("note") or "",
                "action": action.get("action"), "created_at": action.get("performed_at") or "",
                "author_name": action.get("performed_by") or "Utilizador",
                "source": source_label(parent_kind, parent),
                "due_date": action.get("due_date"), "next_due_date": action.get("next_due_date"),
            }
    entries.extend(legacy.values())
    entries.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True)
    return {
        "items": entries[(page - 1) * page_size:page * page_size],
        "total": total_notes + len(legacy), "page": page, "page_size": page_size,
        "contexts": [{"source": source_label(k, r), "text": r["notes"]} for k, r in records if r.get("notes")],
        "can_write": record.get("status") in ACTIVE_STATUSES[kind],
        "clarification_requested": bool(record.get("clarification_requested")),
    }


@router.post("/commercial/{kind}/{record_id}/notes", status_code=201)
async def add_note(kind: str, record_id: str, payload: NoteCreate, user: dict = Depends(get_current_user)):
    _, record = await commercial_record(kind, record_id, user, write=True)
    note = {
        "id": new_id(), "entity_kind": kind, "entity_id": record_id,
        "text": payload.text, "created_at": now_iso(), "author_id": user["id"],
        "author_name": user.get("name") or user.get("email") or "Utilizador",
    }
    await db.commercial_notes.insert_one(note)
    await audit_log("note_added", kind, record_id, {}, {"note_id": note["id"]}, user)
    note.pop("_id", None)
    return note


@router.patch("/commercial/{kind}/{record_id}/clarification")
async def update_clarification(kind: str, record_id: str, payload: ClarificationUpdate, user: dict = Depends(get_current_user)):
    collection, before = await commercial_record(kind, record_id, user, write=True)
    changes = {"clarification_requested": payload.clarification_requested, "updated_at": now_iso()}
    await collection.update_one({"id": record_id}, {"$set": changes})
    await audit_clarification(kind, before, {**before, **changes}, user)
    return changes
