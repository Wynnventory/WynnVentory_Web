#!/usr/bin/env python3
"""
One-off cleanup after the trade-market leak of November/December 2026.

What happened: an upsert bug wrote a new MARKET_AVERAGES document on every save of a few
items (190,973 documents for 7,603 keys), the nightly job copied all of them into
MARKET_ARCHIVE each night, outgrew its dyno, and from 30 November died on 13 nights of
21 without deleting that day's MARKET_LISTINGS. Both bugs are fixed in the code; this
removes what they left behind.

Five steps, in this order (a later step relies on the earlier ones):

  listings   delete every listing from before today (UTC)
  averages   leave at most one document per key: the newest, or none where the key's
             documents are of two item types
  index      make the averages' key index unique, so a second document for a key is
             refused instead of stored
  rebuild    compute every average again from the listings that are left
  archive    per day since --archive-since, keep one document per (name, tier, shiny)

Without --apply nothing is changed: each step reports what it would do. Deleting is not
undone by anything here, and there is no backup step. Run it after the fixed code is
deployed, or the averages grow duplicates again before the index can be made unique.

Usage:
    python scripts/cleanup_market_leak.py                       # dry run
    python scripts/cleanup_market_leak.py --apply               # all five steps
    python scripts/cleanup_market_leak.py --apply --only listings
    python scripts/cleanup_market_leak.py --archive-since 2026-11-12
"""
import argparse
import logging
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from modules.config import Config
from modules.db import get_collection
from modules.models.collection_types import Collection
from modules.repositories.market_repo import update_moving_averages_complete

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

STEPS = ["listings", "averages", "index", "rebuild", "archive"]

# The day the duplicates took off (3,963 surplus documents in that snapshot, 175,126 by
# 17 December). The same bug had written a few dozen a day since June 2025 and a few
# thousand a day from August 2026: about 118,000 surplus documents before this date, of
# 1,965,133 in all (dry run of 20 December 2026). --archive-since 2025-06-01 takes those too.
ARCHIVE_SINCE = datetime(2026, 11, 12, tzinfo=timezone.utc)

# Ids per delete command when removing surplus archive documents.
DELETE_CHUNK = 5000

AVERAGES_KEY = [("name", 1), ("tier", 1), ("shiny", 1)]
AVERAGES_KEY_INDEX = "name_1_tier_1_shiny_1"


def _today() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _key(doc: Dict[str, Any]) -> tuple:
    return doc.get("name"), doc.get("tier"), doc.get("shiny")


# ──────────────────────────────────────────────────────────────────────────────
# Listings
# ──────────────────────────────────────────────────────────────────────────────


def clean_listings(apply: bool) -> Dict[str, Any]:
    """Delete every listing from before today, a day at a time, oldest first."""
    listings = get_collection(Collection.MARKET_LISTINGS)
    cutoff = _today()
    stale = {"timestamp": {"$lt": cutoff}}

    # Whether there is anything to do is read from the oldest listing, not from a count
    # taken beside it: the nightly job, or a second run of this script, may delete in between.
    oldest_doc = listings.find_one(stale, {"timestamp": 1}, sort=[("timestamp", 1)])
    if oldest_doc is None:
        logging.info("Listings: none from before %s.", cutoff.date())
        return {"stale": 0, "oldest": None, "deleted": 0}
    oldest = oldest_doc["timestamp"]
    count = listings.count_documents(stale)
    report = {"stale": count, "oldest": oldest, "deleted": 0}
    logging.info("Listings: %d from before %s, the oldest from %s.", count, cutoff.date(), oldest.isoformat())
    if not apply:
        return report

    day = oldest.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < cutoff:
        next_day = day + timedelta(days=1)
        deleted = listings.delete_many({"timestamp": {"$gte": day, "$lt": next_day}}).deleted_count
        if deleted:
            logging.info("Listings: deleted %d of %s.", deleted, day.date())
        report["deleted"] += deleted
        day = next_day
    logging.info("Listings: deleted %d in all.", report["deleted"])
    return report


# ──────────────────────────────────────────────────────────────────────────────
# Averages
# ──────────────────────────────────────────────────────────────────────────────


def _average_key_counts(averages) -> Counter:
    counts: Counter = Counter()
    for doc in averages.find({}, {"_id": 0, "name": 1, "tier": 1, "shiny": 1}):
        counts[_key(doc)] += 1
    return counts


def clean_averages(apply: bool) -> Dict[str, Any]:
    """Leave at most one document per (name, tier, shiny).

    A key held more than once is one of two things, told apart by the item types of its
    documents (production, 20 December 2026: 23 keys and 183,593 documents of the first
    kind, 29 keys and 68 documents of the second):

    - Two item types (a wand and a mount called "Warp"): the upsert bug. Every document
      was written under one item's tier from both items' prices, so none of them is the
      key's own average and none is kept.
    - One item type: the same item saved twice at once before a document existed. Each
      is that item's average; the newest is kept.

    The rebuild step then writes the right average for every key that still has a listing.
    """
    averages = get_collection(Collection.MARKET_AVERAGES)
    held: Dict[tuple, Dict[str, Any]] = {}
    for doc in averages.find({}, {"name": 1, "tier": 1, "shiny": 1, "item_type": 1}):
        entry = held.setdefault(_key(doc), {"count": 0, "types": set(), "newest": doc["_id"]})
        entry["count"] += 1
        entry["types"].add(doc.get("item_type"))
        entry["newest"] = max(entry["newest"], doc["_id"])

    duplicated = {key: entry for key, entry in held.items() if entry["count"] > 1}
    mixed = {key for key, entry in duplicated.items() if len(entry["types"]) > 1}
    report = {
        "documents": sum(entry["count"] for entry in held.values()),
        "keys": len(held),
        "duplicated_keys": len(duplicated),
        "mixed_keys": len(mixed),
        "to_remove": sum(entry["count"] if key in mixed else entry["count"] - 1 for key, entry in duplicated.items()),
        "removed": 0,
    }
    logging.info("Averages: %d document(s) for %d key(s); %d key(s) held more than once (%d of them with two item "
                 "types), %d document(s) to remove.", report["documents"], report["keys"], report["duplicated_keys"],
                 report["mixed_keys"], report["to_remove"])
    for key, entry in sorted(duplicated.items(), key=lambda item: -item[1]["count"])[:10]:
        name, tier, shiny = key
        logging.info("Averages:   %d x %r (tier %r, shiny %r): %s", entry["count"], name, tier, shiny,
                     "two item types, none kept" if key in mixed else "one item type, the newest kept")
    if not apply:
        return report

    for key, entry in duplicated.items():
        name, tier, shiny = key
        surplus = {"name": name, "tier": tier, "shiny": shiny}
        if key not in mixed:
            surplus["_id"] = {"$ne": entry["newest"]}
        report["removed"] += averages.delete_many(surplus).deleted_count
    logging.info("Averages: removed %d document(s).", report["removed"])
    return report


# ──────────────────────────────────────────────────────────────────────────────
# Archive
# ──────────────────────────────────────────────────────────────────────────────


def clean_archive(apply: bool, since: datetime) -> Dict[str, Any]:
    """Per day from `since`, keep one archive document per (name, tier, shiny).

    The one kept has the highest total_count, as scripts/archive_duplicate_cleanup.py
    keeps it; of equal ones, the newest. A day's documents are found by when the nightly
    job wrote them (the day after, by their ids) as well as by their label: the archive
    has no index on timestamp, and a label alone would scan all of it once per day.
    A document labelled for a day but written at another time is therefore not seen.
    """
    archive = get_collection(Collection.MARKET_ARCHIVE)
    report: Dict[str, Any] = {"days": {}, "to_remove": 0, "removed": 0}
    today = _today()
    day = since

    while day < today:
        documents, keys, surplus = _surplus_of_day(archive, day)
        if documents:
            report["days"][day.date().isoformat()] = {"documents": documents, "keys": keys, "to_remove": len(surplus)}
            logging.info("Archive: %s holds %d document(s) for %d key(s); %d to remove.",
                         day.date(), documents, keys, len(surplus))
        report["to_remove"] += len(surplus)
        if apply:
            report["removed"] += _delete_by_id(archive, surplus)
        day += timedelta(days=1)

    logging.info("Archive: %d document(s) to remove since %s; removed %d.",
                 report["to_remove"], since.date(), report["removed"])
    return report


def _surplus_of_day(archive, day: datetime) -> Tuple[int, int, List[ObjectId]]:
    """How many documents the nightly job archived under `day`, for how many keys, and the ids beyond one per key."""
    written_from = ObjectId.from_datetime(day + timedelta(days=1))
    written_before = ObjectId.from_datetime(day + timedelta(days=2))
    kept: Dict[tuple, tuple] = {}  # key -> (total_count, _id) of the document that stays
    surplus: List[ObjectId] = []
    documents = 0
    cursor = archive.find(
        {"_id": {"$gte": written_from, "$lt": written_before}, "timestamp": day},
        {"name": 1, "tier": 1, "shiny": 1, "total_count": 1},
    )
    for doc in cursor:
        documents += 1
        rank = (doc.get("total_count") or 0, doc["_id"])
        held = kept.get(_key(doc))
        if held is not None:
            surplus.append(min(held, rank)[1])
        kept[_key(doc)] = rank if held is None else max(held, rank)
    return documents, len(kept), surplus


def _delete_by_id(collection, ids: List[ObjectId]) -> int:
    deleted = 0
    for start in range(0, len(ids), DELETE_CHUNK):
        deleted += collection.delete_many({"_id": {"$in": ids[start:start + DELETE_CHUNK]}}).deleted_count
    return deleted


# ──────────────────────────────────────────────────────────────────────────────
# Index
# ──────────────────────────────────────────────────────────────────────────────


def _key_indexes(averages) -> Dict[str, Dict[str, Any]]:
    """The averages' indexes on exactly (name, tier, shiny), by name."""
    return {
        name: spec for name, spec in averages.index_information().items()
        if [(field, int(way) if isinstance(way, (int, float)) else way) for field, way in spec["key"]] == AVERAGES_KEY
    }


def _key_index_is_unique(averages) -> bool:
    return any(spec.get("unique") for spec in _key_indexes(averages).values())


def ensure_unique_averages_index(apply: bool) -> Dict[str, Any]:
    """Make the averages' (name, tier, shiny) index unique.

    The upsert's filter is exactly this key, so with a unique index a second document
    for a key is refused by the database whatever the code does. MongoDB will not build
    a unique index next to a plain one on the same fields, so the plain one is dropped
    first; if the build then fails, it is put back.
    """
    averages = get_collection(Collection.MARKET_AVERAGES)
    on_key = list(_key_indexes(averages))
    if _key_index_is_unique(averages):
        logging.info("Index: the averages' key index is unique already.")
        return {"state": "unique"}

    duplicated = sum(1 for held in _average_key_counts(averages).values() if held > 1)
    if duplicated:
        # In a dry run this is the expected state: the averages step, which comes first, removes them.
        logging.log(logging.WARNING if apply else logging.INFO,
                    "Index: %d key(s) are held more than once; the index can be made unique once the "
                    "averages step has removed them.", duplicated)
        return {"state": "blocked", "duplicated_keys": duplicated}
    if not apply:
        logging.info("Index: would replace %s with a unique index on (name, tier, shiny).", on_key or "nothing")
        return {"state": "would_create"}

    for name in on_key:
        averages.drop_index(name)
    try:
        averages.create_index(AVERAGES_KEY, unique=True, name=AVERAGES_KEY_INDEX)
    except Exception as exc:
        # Every save and every price request looks an average up by this key.
        averages.create_index(AVERAGES_KEY, name=AVERAGES_KEY_INDEX)
        if not isinstance(exc, DuplicateKeyError):
            raise
        logging.warning("Index: a key was written twice while the index was being built; the plain index is back. "
                        "Run the averages step and this one again.")
        return {"state": "blocked", "duplicated_keys": 1}
    logging.info("Index: the averages' key index is now unique.")
    return {"state": "created"}


# ──────────────────────────────────────────────────────────────────────────────
# Rebuild
# ──────────────────────────────────────────────────────────────────────────────


def rebuild_averages(apply: bool) -> Dict[str, Any]:
    """Compute every average again from the listings that are left.

    For the keys that were never duplicated too: each average was computed over all
    listings in the collection, the stale ones included. An item with no listing left
    keeps its last average, as it does on any day it is not listed.

    Refused while the key index is not unique. The rebuild upserts many keys at once,
    and without that index two upserts for one key can each insert a document, which is
    the duplication this script removes.
    """
    if not apply:
        logging.info("Rebuild: would compute every average again from the listings that are left.")
        return {"state": "would_rebuild"}
    if not _key_index_is_unique(get_collection(Collection.MARKET_AVERAGES)):
        logging.warning("Rebuild: the averages' key index is not unique yet; run the index step first.")
        return {"state": "blocked"}
    logging.info("Rebuild: computing every average again from the listings that are left ...")
    update_moving_averages_complete(force_update=True)
    logging.info("Rebuild: done.")
    return {"state": "rebuilt"}


# ──────────────────────────────────────────────────────────────────────────────
# Command line
# ──────────────────────────────────────────────────────────────────────────────


def _day(value: str) -> datetime:
    parsed = date.fromisoformat(value)
    return datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Clean up after the trade-market leak of November/December 2026.")
    parser.add_argument("--apply", action="store_true", help="change the database (default: report only)")
    parser.add_argument("--only", action="append", choices=STEPS, help="run only this step (repeatable)")
    parser.add_argument("--archive-since", type=_day, default=ARCHIVE_SINCE, metavar="YYYY-MM-DD",
                        help="first archived day to clean (default: %(default)s)")
    args = parser.parse_args(argv)
    steps = args.only or STEPS

    logging.info("Environment: %s. %s", Config.ENVIRONMENT,
                 "APPLYING changes." if args.apply else "Dry run: nothing is changed (pass --apply to change it).")

    # A dry run only reports. Applied, a step that was refused is work left undone.
    refused = []
    if "listings" in steps:
        clean_listings(args.apply)
    if "averages" in steps:
        clean_averages(args.apply)
    if "index" in steps and ensure_unique_averages_index(args.apply)["state"] == "blocked":
        refused.append("index")
    if "rebuild" in steps and rebuild_averages(args.apply)["state"] == "blocked":
        refused.append("rebuild")
    if "archive" in steps:
        clean_archive(args.apply, args.archive_since)

    if args.apply and refused:
        logging.error("Not done: %s. See the warnings above.", ", ".join(refused))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
