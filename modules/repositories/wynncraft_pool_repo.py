from datetime import datetime

from pymongo.errors import DuplicateKeyError

from modules.db import get_collection
from modules.models.collection_types import Collection

SYNC_ID = "official_loot_pools"


class WynncraftPoolRepository:
    """Persistence for official pool snapshots and their shared refresh lease."""

    def __init__(self, pools=None, sync=None):
        self.pools = pools if pools is not None else get_collection(Collection.WYNNCRAFT_POOLS)
        self.sync = sync if sync is not None else get_collection(Collection.WYNNCRAFT_POOLS_SYNC)

    def claim_refresh(self, now: datetime, retry_at: datetime) -> bool:
        """Atomically reserve a refresh when no other worker holds the lease."""
        try:
            result = self.sync.update_one(
                {"_id": SYNC_ID, "next_refresh_at": {"$lte": now}},
                {"$set": {"next_refresh_at": retry_at}},
                upsert=True,
            )
            return result.matched_count == 1 or result.upserted_id is not None
        except DuplicateKeyError:
            # The singleton document already exists but its lease is not due, or
            # another process acquired it between our query and upsert.
            return False

    def record_refresh(self, fields: dict) -> None:
        self.sync.update_one({"_id": SYNC_ID}, {"$set": fields}, upsert=True)

    def save_pools(self, docs: list[dict]) -> None:
        for doc in docs:
            self.pools.update_one({"_id": doc["_id"]}, {"$set": doc}, upsert=True)

    def fetch_pools(self, pool_type: str, year: int, week: int) -> list[dict]:
        return list(self.pools.find({"type": pool_type, "year": year, "week": week}).sort("name", 1))