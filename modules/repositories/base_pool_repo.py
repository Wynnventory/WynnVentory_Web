from typing import List, Dict, Optional

from modules.db import get_collection
from modules.models.collection_types import Collection

def build_pool_pipeline(
        year: Optional[int] = None,
        week: Optional[int] = None
) -> List[Dict]:
    pipeline: List[Dict] = []

    # 1) optionally match this week/year
    if year is not None and week is not None:
        pipeline.append({"$match": {"year": year, "week": week}})
    elif (year is None) ^ (week is None):
        raise ValueError("Both year and week must be provided, or neither.")

    # 2) unwind the items array
    pipeline.append({"$unwind": "$items"})

    # 3) copy type → subtype
    pipeline.append({
        "$set": {"items.subtype": "$items.type"}
    })

    # 4) group by region only, collecting all items in one list
    pipeline.append({
        "$group": {
            "_id": {
                "year": "$year",
                "week": "$week",
                "region": "$region",
                "timestamp": "$timestamp"
            },
            "items": {"$push": {
                "name": "$items.name",
                "amount": "$items.amount",
                "rarity": "$items.rarity",
                "shiny": "$items.shiny",
                "icon": "$items.icon",
                "itemType": "$items.itemType",
                "subtype": "$items.subtype",
                "tier": "$items.tier"
            }},
            "type": {"$first": "$type"}
        }
    })

    # 5) project region-level docs
    pipeline.append({
        "$project": {
            "year": "$_id.year",
            "week": "$_id.week",
            "region": "$_id.region",
            "timestamp": "$_id.timestamp",
            "items": 1,
            "type": 1
        }
    })

    # 7) **THIS IS THE CRUCIAL SORT** before we push into the 'regions' array:
    pipeline.append({
        "$sort": {
            "year": 1,
            "week": 1,
            "region": 1
        }
    })

    # 6) gather all regions under each year/week into "regions" list
    pipeline.append({
        "$group": {
            "_id": {"year": "$year", "week": "$week"},
            "regions": {"$push": {
                "region": "$region",
                "timestamp": "$timestamp",
                "items": "$items",
                "type": "$type"
            }}
        }
    })

    # 7) replace root with { year, week, regions }
    pipeline.append({
        "$replaceWith": {
            "year": "$_id.year",
            "week": "$_id.week",
            "regions": "$regions"
        }
    })

    # 8) sort descending by year then week (newest first)
    pipeline.append({
        "$sort": {"year": -1, "week": -1}
    })

    return pipeline


def count_pool_weeks(collection_type: Collection) -> int:
    """Count the distinct (year, week) pools stored for a collection."""
    coll = get_collection(collection_type)
    result = list(coll.aggregate([
        {"$group": {"_id": {"year": "$year", "week": "$week"}}},
        {"$count": "total"},
    ]))
    return result[0]["total"] if result else 0
