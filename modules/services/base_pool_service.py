from typing import Any, Dict, List, Optional

from modules.models.collection_types import Collection
from modules.repositories import lootpool_repo, raidpool_repo


def get_current_pools(collection_type: Collection) -> List[Dict[str, Any]]:
    if collection_type == Collection.LOOT:
        return lootpool_repo.fetch_lootpool()
    elif collection_type == Collection.RAID:
        return raidpool_repo.fetch_raidpool()

    return []


def get_pools(
        collection_type: Collection,
        page: Optional[int] = 1,
        page_size: Optional[int] = 50,
        skip: Optional[int] = 0
) -> dict[str, Any] | list[dict[str, Any]]:
    if collection_type == Collection.LOOT:
        return lootpool_repo.fetch_lootpools(page=page, page_size=page_size, skip=skip)
    elif collection_type == Collection.RAID:
        return raidpool_repo.fetch_raidpools(page=page, page_size=page_size, skip=skip)

    return []


def get_specific_pool(collection_type: Collection, year: int, week: int) -> Dict:
    if collection_type == Collection.LOOT:
        return lootpool_repo.fetch_lootpools(year, week)
    elif collection_type == Collection.RAID:
        return raidpool_repo.fetch_raidpools(year, week)

    return {}
