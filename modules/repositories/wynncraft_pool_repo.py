from datetime import datetime

from pymongo.errors import DuplicateKeyError

from modules.db import get_collection
from modules.models.collection_types import Collection

SYNC_ID = "official_loot_pools"


class WynncraftPoolRepository:
    """Persistence for official pool snapshots and their shared refresh lease."""

    def __init__(self, pools=None, sync=None, lootpool=None, raidpool=None):
        self.pools = pools if pools is not None else get_collection(Collection.WYNNCRAFT_POOLS)
        self.sync = sync if sync is not None else get_collection(Collection.WYNNCRAFT_POOLS_SYNC)
        # What the API and website read, by converted pool type.
        self.readable = {
            "LOOTRUN": lootpool if lootpool is not None else get_collection(Collection.LOOT),
            "RAID": raidpool if raidpool is not None else get_collection(Collection.RAID),
        }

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

    def touch_readable(self, key: dict, source_hash: str, timestamp: datetime) -> bool:
        """Mark a readable pool as still up to date.

        Returns False when no document converted from these exact rewards is
        stored, which includes a pool that players submitted.
        """
        result = self.readable[key["type"]].update_one(
            {**_readable_filter(key), "source_hash": source_hash},
            {"$set": {"timestamp": timestamp}},
        )
        return result.matched_count == 1

    def replace_readable(self, doc: dict) -> None:
        self.readable[doc["type"]].replace_one(_readable_filter(doc), doc, upsert=True)


def _readable_filter(doc: dict) -> dict:
    return {field: doc[field] for field in ("region", "year", "week")}
