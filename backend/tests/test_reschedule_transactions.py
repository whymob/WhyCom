"""Integration checks against a transaction-capable MongoDB (isolated temporary DB)."""
import asyncio
import unittest
import uuid
import os

from fastapi import HTTPException
from pymongo import AsyncMongoClient
import helpers
from routers import finance


@unittest.skipUnless(os.environ.get("RUN_MONGO_TRANSACTION_TESTS") == "1", "requires an isolated replica set")
class RescheduleTransactions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.name = "whycom_reschedule_test_" + uuid.uuid4().hex
        self.client = AsyncMongoClient(os.environ["MONGO_URL"])
        self.db = self.client[self.name]
        self.old_finance_db, self.old_helpers_db = finance.db, helpers.db
        self.old_client = finance.mongo_client
        finance.mongo_client = self.client
        finance.db = helpers.db = self.db
        await self.db.orders.insert_one({"id": "o", "status": "aberta", "total_net": 200, "client_id": "c"})
        await self.db.plan_lines.insert_many([
            {"id": "a", "order_id": "o", "value": 100.0, "invoiced_amount": 0.0, "status": "planeada", "expected_date": "2026-12-01", "description": "A"},
            {"id": "b", "order_id": "o", "value": 100.0, "invoiced_amount": 0.0, "status": "planeada", "expected_date": "2026-11-01", "description": "B"},
        ])
        self.user = {"id": "u", "role": "admin"}

    async def asyncTearDown(self):
        finance.db, helpers.db = self.old_finance_db, self.old_helpers_db
        finance.mongo_client = self.old_client
        await self.client.drop_database(self.name)
        await self.client.close()

    async def transfer(self, value, source="a", target="b"):
        version = (await self.db.orders.find_one({"id": "o"})).get("plan_version", 0)
        return await finance.reschedule_plan_balance("o", {"allocations": [{
            "source_line_id": source, "target_line_id": target, "value": value,
        }], "reason": "Ajuste", "plan_version": version}, self.user)

    async def test_partial_transfer_both_directions_and_cent(self):
        await self.transfer(30.01)
        await self.transfer(0.01, "b", "a")
        a = await self.db.plan_lines.find_one({"id": "a"})
        b = await self.db.plan_lines.find_one({"id": "b"})
        self.assertEqual((a["value"], b["value"]), (70.0, 130.0))
        self.assertEqual(await self.db.audit_log.count_documents({"action": "reschedule"}), 2)

    async def test_invalid_operation_preserves_all_lines(self):
        payload = {"plan_version": 0, "allocations": [
            {"source_line_id": "a", "target_line_id": "b", "value": 5},
            {"source_line_id": "a", "target_line_id": "b", "value": 100},
        ]}
        with self.assertRaises(HTTPException):
            await finance.reschedule_plan_balance("o", payload, self.user)
        self.assertEqual((await self.db.plan_lines.find_one({"id": "a"}))["value"], 100)
        self.assertEqual((await self.db.plan_lines.find_one({"id": "b"}))["value"], 100)
        self.assertEqual(await self.db.audit_log.count_documents({}), 0)

    async def test_audit_failure_rolls_back_both_updates(self):
        await self.db.create_collection("audit_log", validator={"action": {"$eq": "impossible"}})
        with self.assertRaises(Exception):
            await self.transfer(10)
        self.assertEqual((await self.db.plan_lines.find_one({"id": "a"}))["value"], 100)
        self.assertEqual((await self.db.plan_lines.find_one({"id": "b"}))["value"], 100)
        self.assertEqual((await self.db.orders.find_one({"id": "o"})).get("plan_version", 0), 0)

    async def test_stale_plan_cannot_overwrite_transfer(self):
        stale = await finance.get_plan("o", self.user)
        await self.transfer(30)
        with self.assertRaises(HTTPException) as error:
            await finance.replace_plan("o", {"lines": stale["lines"], "plan_version": stale["plan_version"]}, self.user)
        self.assertEqual(error.exception.status_code, 409)
        current = await finance.get_plan("o", self.user)
        self.assertEqual(current["plan_version"], 1)
        self.assertEqual({row["id"]: row["value"] for row in current["lines"]}, {"a": 70, "b": 130})

    async def test_missing_and_stale_version_are_rejected(self):
        with self.assertRaises(HTTPException) as error:
            await finance.create_invoice({"order_id": "o", "lines": [{"plan_line_id": "a", "amount": 10}]}, self.user)
        self.assertEqual(error.exception.status_code, 400)
        invoice = await finance.create_invoice({"order_id": "o", "plan_version": 0, "lines": [{"plan_line_id": "a", "amount": 10}]}, self.user)
        with self.assertRaises(HTTPException) as error:
            await finance.cancel_invoice(invoice["id"], {"reason": "Correção", "plan_version": 0}, self.user)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual((await self.db.invoices.find_one({"id": invoice["id"]}))["status"], "emitida")

    async def test_two_transfers_with_same_version_cannot_both_commit(self):
        payload = {"plan_version": 0, "allocations": [{"source_line_id": "a", "target_line_id": "b", "value": 10}]}
        results = await asyncio.gather(*(finance.reschedule_plan_balance("o", payload, self.user) for _ in range(2)), return_exceptions=True)
        conflicts = [item for item in results if isinstance(item, HTTPException)]
        self.assertEqual(len(conflicts), 1, results)
        self.assertEqual(conflicts[0].status_code, 409)
        self.assertEqual((await finance.get_plan("o", self.user))["plan_version"], 1)

    async def test_invoice_and_transfer_cannot_overdraw_same_line(self):
        async def invoice():
            return await finance.create_invoice({"order_id": "o", "plan_version": 0, "lines": [{"plan_line_id": "a", "amount": 80}]}, self.user)
        results = await asyncio.gather(self.transfer(60), invoice(), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, HTTPException) for x in results), 1, results)
        a = await self.db.plan_lines.find_one({"id": "a"})
        b = await self.db.plan_lines.find_one({"id": "b"})
        self.assertEqual(a["value"] + b["value"], 200)
        self.assertLessEqual(a["invoiced_amount"], a["value"])

    async def test_invoiced_destination_and_partial_source(self):
        await finance.create_invoice({"order_id": "o", "plan_version": 0, "lines": [{"plan_line_id": "a", "amount": 40}]}, self.user)
        with self.assertRaises(HTTPException):
            await self.transfer(1, "b", "a")
        await self.transfer(20)
        line = await self.db.plan_lines.find_one({"id": "a"})
        self.assertEqual((line["value"], line["invoiced_amount"], line["status"]), (80, 40, "parcialmente_faturada"))

    async def test_cancel_invoice_then_transfer(self):
        invoice = await finance.create_invoice({"order_id": "o", "plan_version": 0, "lines": [{"plan_line_id": "a", "amount": 40}]}, self.user)
        await finance.cancel_invoice(invoice["id"], {"reason": "Correção", "plan_version": 1}, self.user)
        await self.transfer(10, "b", "a")
        line = await self.db.plan_lines.find_one({"id": "a"})
        self.assertEqual((line["value"], line["invoiced_amount"], line["status"]), (110, 0, "planeada"))

    async def test_plan_edit_with_active_invoice_is_audited(self):
        await finance.create_invoice({"order_id": "o", "plan_version": 0, "lines": [{"plan_line_id": "a", "amount": 0.01}]}, self.user)
        lines = await self.db.plan_lines.find({}, {"_id": 0}).to_list(10)
        await finance.replace_plan("o", {"lines": lines, "change_reason": "Correção", "plan_version": 1}, self.user)
        self.assertEqual(await self.db.audit_log.count_documents({"action": "update", "entity": "billing_plan"}), 1)
        self.assertEqual((await self.db.plan_lines.find_one({"id": "a"}))["invoiced_amount"], 0.01)


if __name__ == "__main__":
    unittest.main()
