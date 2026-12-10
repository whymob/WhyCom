"""Database indexes maintained by the application at startup.

The routine is deliberately idempotent: MongoDB reuses an index when its name
and definition already exist, so it is safe to run on every deployment.
"""
import asyncio

from deps import db, logger


# These fields are used by /api/search either directly or to resolve the
# related client name. They remain regular indexes because the current search
# supports partial matching; a text-search service is not required yet.
SEARCH_INDEXES = {
    "leads": ("id", "description", "client_name_raw", "status", "client_id", "updated_at"),
    "opportunities": ("id", "description", "status", "client_id", "updated_at"),
    "proposals": ("id", "number", "description", "status", "client_id", "updated_at"),
    "orders": ("id", "number", "po_number", "status", "client_id", "created_at"),
    "clients": ("id", "name", "nif", "contact_person"),
    "projects": ("id", "name", "status", "client_id", "created_at"),
    "products": ("id", "name", "category"),
}


async def ensure_search_indexes() -> None:
    """Ensure indexes for global search, commercial actions and notes are present."""
    operations = []
    for collection_name, fields in SEARCH_INDEXES.items():
        collection = db[collection_name]
        existing_keys = {
            tuple(index.get("key", []))
            for index in (await collection.index_information()).values()
        }
        for field in fields:
            key = ((field, 1),)
            if key not in existing_keys:
                operations.append(collection.create_index([(field, 1)], name=f"search_{collection_name}_{field}"))
    operations.append(db.commercial_notes.create_index(
        [("entity_kind", 1), ("entity_id", 1), ("created_at", -1), ("id", -1)],
        name="commercial_notes_timeline",
    ))
    for collection_name in ("leads", "opportunities", "proposals"):
        existing_keys = {
            tuple(index.get("key", []))
            for index in (await db[collection_name].index_information()).values()
        }
        for field in ("next_follow_up_date", "clarification_requested"):
            keys = [("owner_id", 1), ("status", 1), (field, 1)]
            if tuple(keys) in existing_keys:
                continue
            operations.append(db[collection_name].create_index(
                keys,
                name=f"commercial_{field}",
            ))
    await asyncio.gather(*operations)
    logger.info("Global search indexes ready")
