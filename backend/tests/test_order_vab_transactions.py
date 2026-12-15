"""Order VAB integration tests against an isolated replica set."""
import os
import unittest
import uuid

from fastapi import HTTPException
from pymongo import AsyncMongoClient

import helpers
from models import ProposalLine
from routers import pipeline


@unittest.skipUnless(os.environ.get("RUN_MONGO_TRANSACTION_TESTS") == "1", "requires an isolated replica set")
class OrderVabTransactions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.name = "whycom_vab_test_" + uuid.uuid4().hex
        self.client = AsyncMongoClient(os.environ["MONGO_URL"])
        self.db = self.client[self.name]
        self.old_db, self.old_helpers_db, self.old_client = pipeline.db, helpers.db, pipeline.mongo_client
        pipeline.db = helpers.db = self.db
        pipeline.mongo_client = self.client
        await self.db.orders.insert_one({"id": "o", "status": "aberta", "proposal_id": "p", "opportunity_id": "op", "total_vab": 30})
        await self.db.proposals.insert_one({"id": "p", "opportunity_id": "op", "total_vab": 30, "lines": [
            {"description": "A", "quantity": 2, "unit_price": 50, "unit_cost": 40},
            {"description": "B", "quantity": 1, "unit_price": 30, "unit_cost": 20},
        ]})
        await self.db.opportunities.insert_one({"id": "op", "estimated_vab": 25})
        self.user = {"id": "u", "role": "comercial"}

    async def asyncTearDown(self):
        pipeline.db, helpers.db, pipeline.mongo_client = self.old_db, self.old_helpers_db, self.old_client
        await self.client.drop_database(self.name)
        await self.client.close()

    async def test_updates_all_records_and_audit(self):
        await pipeline.update_order_vab("o", {"lines": [35, 5], "reason": "Correção"}, self.user)
        proposal = await self.db.proposals.find_one({"id": "p"})
        self.assertEqual([ProposalLine(**line).vab for line in proposal["lines"]], [35, 5])
        self.assertEqual(proposal["total_vab"], 40)
        self.assertEqual((await self.db.orders.find_one({"id": "o"}))["total_vab"], 40)
        self.assertEqual((await self.db.opportunities.find_one({"id": "op"}))["estimated_vab"], 40)
        audit = await self.db.audit_log.find_one({"entity_id": "o"})
        self.assertEqual((audit["reason"], audit["user_id"], audit["before"]["order_vab"]), ("Correção", "u", 30))

    async def test_invoice_and_reason_block_changes(self):
        await self.db.invoices.insert_one({"id": "i", "order_id": "o", "status": "emitida"})
        for reason in ("", "Correção"):
            with self.assertRaises(HTTPException):
                await pipeline.update_order_vab("o", {"lines": [35, 5], "reason": reason}, self.user)
        self.assertEqual((await self.db.orders.find_one({"id": "o"}))["total_vab"], 30)
        self.assertEqual(await self.db.audit_log.count_documents({}), 0)
        await self.db.invoices.update_one({"id": "i"}, {"$set": {"status": "anulada"}})
        await pipeline.update_order_vab("o", {"lines": [35, 5], "reason": "Correção"}, self.user)

    async def test_audit_failure_rolls_back(self):
        await self.db.create_collection("audit_log", validator={"action": {"$eq": "impossible"}})
        with self.assertRaises(Exception):
            await pipeline.update_order_vab("o", {"lines": [35, 5], "reason": "Correção"}, self.user)
        self.assertEqual((await self.db.orders.find_one({"id": "o"}))["total_vab"], 30)
        self.assertEqual((await self.db.proposals.find_one({"id": "p"}))["total_vab"], 30)
        self.assertEqual((await self.db.opportunities.find_one({"id": "op"}))["estimated_vab"], 25)


if __name__ == "__main__":
    unittest.main()
