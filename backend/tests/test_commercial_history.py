"""Offline regression tests for the daily queue and commercial history."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from models import Lead, NewProposalFromOpportunity
from routers import pipeline
from routers import commercial_history as history

OWNER = {"id": "u1", "role": "comercial", "name": "Ana"}
OTHER = {"id": "u2", "role": "comercial", "name": "João"}
ADMIN = {"id": "admin", "role": "admin", "name": "Admin"}


def matches(row, query):
    for key, condition in query.items():
        if key == "$or":
            if not any(matches(row, alternative) for alternative in condition):
                return False
            continue
        if isinstance(condition, dict):
            value = row.get(key)
            for operator, operand in condition.items():
                if operator == "$exists" and (key in row) != operand:
                    return False
                if operator == "$in" and value not in operand:
                    return False
                if operator == "$nin" and value in operand:
                    return False
                if operator == "$ne" and value == operand:
                    return False
                if operator == "$lte" and (value is None or value > operand):
                    return False
                if operator == "$lt" and (value is None or value >= operand):
                    return False
        elif row.get(key) != condition:
            return False
    return True


class Cursor:
    def __init__(self, rows):
        self.rows = deepcopy(rows)

    def sort(self, key, direction=None):
        fields = key if isinstance(key, list) else [(key, direction)]
        for field, order in reversed(fields):
            self.rows.sort(key=lambda row: row.get(field) or "", reverse=order < 0)
        return self

    def limit(self, length):
        self.rows = self.rows[:length]
        return self

    async def to_list(self, length):
        return deepcopy(self.rows if length is None else self.rows[:length])


class Collection:
    def __init__(self, rows=()):
        self.rows = deepcopy(list(rows))
        self.conflict = False

    def find(self, query, projection=None):
        return Cursor([row for row in self.rows if matches(row, query)])

    async def find_one(self, query, projection=None):
        return next((deepcopy(row) for row in self.rows if matches(row, query)), None)

    async def count_documents(self, query):
        return sum(matches(row, query) for row in self.rows)

    async def insert_one(self, row):
        self.rows.append(deepcopy(row))

    async def update_one(self, query, update):
        if self.conflict:
            return SimpleNamespace(matched_count=0)
        for row in self.rows:
            if matches(row, query):
                row.update(deepcopy(update.get("$set", {})))
                for field, entry in update.get("$push", {}).items():
                    row.setdefault(field, []).append(deepcopy(entry))
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    async def aggregate(self, stages):
        rows = await self.find(stages[0]["$match"]).sort(list(stages[1]["$sort"].items())).to_list(None)
        groups = {}
        for row in rows:
            key = (row["entity_kind"], row["entity_id"])
            group = groups.setdefault(key, {"_id": {"kind": key[0], "id": key[1]}, "latest": row, "count": 0})
            group["count"] += 1
        return Cursor(list(groups.values()))


class Database:
    def __init__(self):
        for name in ("leads", "opportunities", "proposals", "commercial_notes", "clients", "users"):
            setattr(self, name, Collection())

    def __getitem__(self, key):
        return getattr(self, key)


@pytest.fixture
def database(monkeypatch):
    database = Database()
    monkeypatch.setattr(pipeline, "db", database)
    monkeypatch.setattr(history, "db", database)
    async def audit(*args, **kwargs):
        pass
    monkeypatch.setattr(pipeline, "audit_log", audit)
    monkeypatch.setattr(history, "audit_log", audit)
    return database


def run(coroutine):
    return asyncio.run(coroutine)


def lead(record_id="l1", **changes):
    return {"id": record_id, "description": "Renovação", "owner_id": "u1", "status": "nova", **changes}


def feed(kind="lead", record_id="l1", page=1, page_size=20, user=OWNER):
    return history.list_notes(kind, record_id, page=page, page_size=page_size, user=user)


def test_workday_leads_dates_scope_terminal_and_undated_requests(database):
    today = datetime.now(ZoneInfo("Europe/Lisbon")).date()
    day = lambda offset: (today + timedelta(days=offset)).isoformat()
    database.leads.rows = [
        lead("late", next_follow_up_date=day(-1), client_name_raw="Potencial cliente", notes="Contactar compras"),
        lead("today", status="em_qualificacao", next_follow_up_date=day(0)),
        lead("week", next_follow_up_date=day(7) + "T10:00:00+00:00"), lead("future", next_follow_up_date=day(8)),
        lead("no-date"), lead("request", clarification_requested=True),
        lead("converted", status="convertida", next_follow_up_date=day(0), clarification_requested=True),
        lead("discarded", status="descartada", next_follow_up_date=day(0)),
        lead("other", owner_id="u2", next_follow_up_date=day(0)),
    ]
    result = run(pipeline.workday(owner_id=None, user=OWNER))
    assert result["summary"] == {"overdue": 1, "today": 1, "upcoming": 1, "clarifications": 1}
    late = result["sections"][0]["items"][0]
    assert late["client"] == "Potencial cliente" and late["notes_preview"] == "Contactar compras"
    assert late["href"] == "/leads/late"
    assert result["sections"][3]["items"][0]["due_date"] == ""
    assert run(pipeline.workday(owner_id="u2", user=OWNER))["summary"]["today"] == 1
    assert run(pipeline.workday(owner_id=None, user=ADMIN))["summary"]["today"] == 2
    assert run(pipeline.workday(owner_id="u2", user=ADMIN))["summary"]["today"] == 1


def test_completed_opportunity_does_not_reappear_using_closing_date(database):
    today = datetime.now(ZoneInfo("Europe/Lisbon")).date().isoformat()
    database.opportunities.rows = [lead("legacy", status="aberta", expected_close_date=today), lead("completed", status="aberta", expected_close_date=today, next_follow_up_date=None)]
    items = run(pipeline.workday(owner_id=None, user=OWNER))["sections"][1]["items"]
    assert [row["id"] for row in items] == ["legacy"]


def test_add_notes_preserves_deadline_and_other_notes(database):
    database.leads.rows = [lead(next_follow_up_date="2026-12-01", notes="Contexto inicial")]
    async def add_two():
        await asyncio.gather(*[history.add_note("lead", "l1", history.NoteCreate(text=text), OWNER) for text in ("Primeiro contacto", "Resposta do cliente")])
    run(add_two())
    assert database.leads.rows[0]["next_follow_up_date"] == "2026-12-01"
    assert database.leads.rows[0]["notes"] == "Contexto inicial"
    result = run(feed())
    assert {row["text"] for row in result["items"]} == {"Primeiro contacto", "Resposta do cliente"}
    assert all(row["author_name"] == "Ana" and row["created_at"] for row in result["items"])
    assert result["contexts"][0]["text"] == "Contexto inicial"


@pytest.mark.parametrize("operation", ["read", "note", "flag", "patch"])
def test_owner_permissions_cannot_be_bypassed(database, operation):
    database.leads.rows = [lead()]
    calls = {
        "read": lambda: feed(user=OTHER),
        "note": lambda: history.add_note("lead", "l1", history.NoteCreate(text="Nota"), OTHER),
        "flag": lambda: history.update_clarification("lead", "l1", history.ClarificationUpdate(clarification_requested=True), OTHER),
        "patch": lambda: pipeline.update_lead("l1", {"clarification_requested": True}, OTHER),
    }
    with pytest.raises(HTTPException) as error:
        run(calls[operation]())
    assert error.value.status_code == 403


@pytest.mark.parametrize("value", ["S", "N", "false", 1, None])
def test_clarification_is_strict_boolean(value):
    with pytest.raises(ValidationError):
        history.ClarificationUpdate(clarification_requested=value)


@pytest.mark.parametrize("value", ["", "  ", "x" * 10001])
def test_note_validation(value):
    with pytest.raises(ValidationError):
        history.NoteCreate(text=value)


def test_terminal_history_read_only_and_legacy_defaults(database):
    database.leads.rows = [lead(status="convertida", notes="Nota antiga")]
    assert run(feed())["can_write"] is False
    assert run(feed())["clarification_requested"] is False
    with pytest.raises(HTTPException) as error:
        run(history.add_note("lead", "l1", history.NoteCreate(text="Nota"), OWNER))
    assert error.value.status_code == 400
    model = Lead.model_validate(lead())
    assert model.notes == "" and model.clarification_requested is False and model.next_follow_up_date is None


def test_lead_follow_up_schedule_reschedule_complete_and_bulk(database):
    database.leads.rows = [lead(), lead("l2", next_follow_up_date="2026-12-01"), lead("l3", owner_id="u2", next_follow_up_date="2026-12-01")]
    run(pipeline._apply_workday_follow_up("lead", "l1", {"action": "reschedule", "next_follow_up_date": "2026-12-02", "note": "Agendado"}, OWNER))
    bulk = run(pipeline.reschedule_workday_items({"items": [{"kind": "lead", "id": "l1"}, {"kind": "lead", "id": "l2"}, {"kind": "lead", "id": "l3"}], "next_follow_up_date": "2026-12-03", "note": "Reagendado"}, OWNER))
    assert bulk["succeeded"] == 2 and bulk["failed"] == 1
    run(pipeline._apply_workday_follow_up("lead", "l1", {"action": "complete", "note": "Cliente contactado"}, OWNER))
    assert database.leads.rows[0]["next_follow_up_date"] is None
    assert len(database.leads.rows[0]["follow_up_history"]) == 3
    result = run(feed())
    assert len(result["items"]) == 3 and result["items"][0]["action"] == "completed"
    with pytest.raises(HTTPException) as error:
        run(pipeline._apply_workday_follow_up("lead", "l1", {"action": "complete"}, OWNER))
    assert error.value.status_code == 422


def test_conflicting_action_does_not_replace_or_append_history(database):
    database.leads.rows = [lead(next_follow_up_date="2026-12-01")]
    database.leads.conflict = True
    with pytest.raises(HTTPException) as error:
        run(pipeline._apply_workday_follow_up("lead", "l1", {"action": "complete"}, OWNER))
    assert error.value.status_code == 409
    assert not database.leads.rows[0].get("follow_up_history")


def test_conversion_revision_preserves_notes_flags_and_linked_history(database):
    database.leads.rows = [lead(status="em_qualificacao", client_id="c1", notes="Contexto da lead", next_follow_up_date="2026-12-01", clarification_requested=True)]
    run(history.add_note("lead", "l1", history.NoteCreate(text="Contacto inicial"), OWNER))
    opportunity = run(pipeline.convert_lead("l1", OWNER))
    assert opportunity["notes"] == "Contexto da lead" and opportunity["clarification_requested"] is True
    assert opportunity["next_follow_up_date"] == "2026-12-01"
    database.opportunities.rows[0]["status"] = "em_analise"
    run(history.add_note("opportunity", opportunity["id"], history.NoteCreate(text="Análise técnica"), OWNER))
    proposal = run(pipeline.convert_opp(opportunity["id"], OWNER))
    assert proposal["notes"] == "Contexto da lead" and proposal["clarification_requested"] is True
    run(history.add_note("proposal", proposal["id"], history.NoteCreate(text="Esclarecimento sobre prazo"), OWNER))
    run(history.update_clarification("proposal", proposal["id"], history.ClarificationUpdate(clarification_requested=False), OWNER))
    revision = run(pipeline.create_new_proposal_from_opportunity(opportunity["id"], NewProposalFromOpportunity(replacement_reason="Revisão de âmbito"), OWNER))
    assert revision["clarification_requested"] is False
    assert revision["previous_proposal_id"] == proposal["id"]
    result = run(feed("proposal", revision["id"]))
    assert {entry["text"] for entry in result["items"]} == {"Contacto inicial", "Análise técnica", "Esclarecimento sobre prazo", "Pedido de esclarecimento desmarcado (Sim → Não)."}
    assert len(database.commercial_notes.rows) == 4


def test_history_pagination_merges_and_deduplicates_legacy_actions(database):
    action = {"id": "action-1", "action": "completed", "note": "Resultado", "performed_at": "2026-11-25T10:00:00+00:00"}
    database.leads.rows = [lead(follow_up_history=[action])]
    database.opportunities.rows = [lead("o1", status="aberta", lead_id="l1", follow_up_history=[action])]
    database.commercial_notes.rows = [{"id": f"n{i:02}", "entity_kind": "lead", "entity_id": "l1", "text": str(i), "created_at": f"2026-11-26T10:{i:02}:00+00:00"} for i in range(23)]
    first = run(feed("opportunity", "o1", page_size=10))
    second = run(feed("opportunity", "o1", page=2, page_size=10))
    third = run(feed("opportunity", "o1", page=3, page_size=10))
    entries = first["items"] + second["items"] + third["items"]
    assert first["total"] == 24 and len(entries) == 24
    assert len({entry["id"] for entry in entries}) == 24
    assert entries[-1]["source"].startswith("Lead")


@pytest.mark.parametrize("payload", [{"follow_up_history": []}, {"clarification_requested": "N"}, {"next_follow_up_date": "2026-02-30"}])
def test_free_form_lead_patch_cannot_corrupt_new_fields(database, payload):
    database.leads.rows = [lead()]
    with pytest.raises(HTTPException) as error:
        run(pipeline.update_lead("l1", payload, OWNER))
    assert error.value.status_code == 422


@pytest.mark.parametrize("kind,collection,status", [("lead", "leads", "nova"), ("opportunity", "opportunities", "aberta"), ("proposal", "proposals", "enviada")])
def test_document_patch_and_dedicated_flag_endpoint_share_permissions(database, kind, collection, status):
    record = lead(status=status)
    getattr(database, collection).rows = [record]
    update = {"lead": pipeline.update_lead, "opportunity": pipeline.update_opp, "proposal": pipeline.update_proposal}[kind]
    with pytest.raises(HTTPException) as error:
        run(update("l1", {"notes": "Nota fora da carteira"}, OTHER))
    assert error.value.status_code == 403
    run(history.update_clarification(kind, "l1", history.ClarificationUpdate(clarification_requested=True), ADMIN))
    assert getattr(database, collection).rows[0]["clarification_requested"] is True
    run(update("l1", {"clarification_requested": False}, OWNER))
    assert getattr(database, collection).rows[0]["clarification_requested"] is False
    entries = run(feed(kind, "l1"))["items"]
    assert len(entries) == 2
    marked = next(entry for entry in entries if entry["new_value"] is True)
    unmarked = next(entry for entry in entries if entry["new_value"] is False)
    assert marked["previous_value"] is False and marked["author_name"] == "Admin"
    assert marked["text"] == "Pedido de esclarecimento marcado (Não → Sim)."
    assert unmarked["previous_value"] is True and unmarked["author_name"] == "Ana"
    assert unmarked["text"] == "Pedido de esclarecimento desmarcado (Sim → Não)."
    assert all(entry["action"] == "clarification_changed" and entry["created_at"] for entry in entries)
    # Saving an unchanged value through either endpoint must not create duplicates.
    run(update("l1", {"clarification_requested": False}, OWNER))
    run(history.update_clarification(kind, "l1", history.ClarificationUpdate(clarification_requested=False), OWNER))
    assert run(feed(kind, "l1"))["total"] == 2


def test_http_contract_rejects_invalid_bodies_before_writing(database):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from deps import get_current_user
    app = FastAPI()
    app.include_router(pipeline.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: OWNER
    database.leads.rows = [lead()]
    async def exercise_api():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/api/commercial/lead/l1/notes", json={"text": " "})).status_code == 422
            assert (await client.patch("/api/commercial/lead/l1/clarification", json={"clarification_requested": "N"})).status_code == 422
            assert (await client.get("/api/commercial/lead/l1/notes?page=0")).status_code == 422
            created = await client.post("/api/commercial/lead/l1/notes", json={"text": "  Informação nova  "})
            assert created.status_code == 201 and created.json()["text"] == "Informação nova"
            result = await client.get("/api/commercial/lead/l1/notes")
            assert result.status_code == 200 and result.json()["total"] == 1
    run(exercise_api())
