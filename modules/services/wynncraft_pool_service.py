import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from modules.models.collection_types import Collection
from modules.repositories.wynncraft_pool_repo import WynncraftPoolRepository
from modules.routes.api.wynncraft_api import get_loot_pools
from modules.utils.time_validation import get_lootpool_week_for_timestamp

logger = logging.getLogger(__name__)

PREVIEW_LEVEL = 120
REFRESH_INTERVAL = timedelta(minutes=5)
RETRY_INTERVAL = timedelta(minutes=1)
RESET_HOURS = {"CAMP": 19, "RAID": 18}
COLLECTION_TYPES = {Collection.LOOT: "CAMP", Collection.RAID: "RAID", "CAMP": "CAMP", "RAID": "RAID"}


class WynncraftPoolService:
    def __init__(self, repository=None, fetcher: Optional[Callable] = None,
                 clock: Optional[Callable[[], datetime]] = None):
        self.repository = repository or WynncraftPoolRepository()
        self.fetcher = fetcher or get_loot_pools
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def refresh(self, now: Optional[datetime] = None) -> bool:
        """Refresh official pools once per interval across all application workers.

        Returns False if another process has the lease or the refresh is not due.
        A failed due refresh is recorded and re-raised so callers can report it.
        """
        now = _utc(now or self.clock())
        if not self.repository.claim_refresh(now, now + RETRY_INTERVAL):
            return False

        try:
            payload = self.fetcher(level=PREVIEW_LEVEL)
            pools = normalize_pools(payload, now)
            if not pools:
                raise ValueError("Wynncraft returned no usable loot pools")
            self.repository.save_pools(pools)
            self.repository.record_refresh({
                "status": "done",
                "last_attempt_at": now,
                "last_success_at": now,
                "next_refresh_at": now + REFRESH_INTERVAL,
                "pool_count": len(pools),
                "error": None,
            })
            return True
        except Exception as exc:
            logger.exception("Refreshing Wynncraft loot pools failed.")
            try:
                self.repository.record_refresh({
                    "status": "failed",
                    "last_attempt_at": now,
                    "next_refresh_at": now + RETRY_INTERVAL,
                    "error": str(exc)[:1000],
                })
            except Exception:
                logger.exception("Could not record the Wynncraft pool refresh failure.")
            raise

    def get_current_pools(self, pool_type: Any) -> list[dict]:
        normalized_type = COLLECTION_TYPES.get(pool_type)
        if normalized_type is None:
            return []
        try:
            self.refresh()
        except Exception:
            # Continue to serve the last cached snapshot during an upstream outage.
            logger.warning("Serving cached Wynncraft pools after a refresh failure.")
        now = _utc(self.clock())
        year, week = get_lootpool_week_for_timestamp(now, reset_hour=RESET_HOURS[normalized_type])
        return self.repository.fetch_pools(normalized_type, year, week)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Pool service timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def normalize_pools(payload: Any, now: datetime) -> list[dict]:
    """Validate the upstream response and attach the corresponding Wynn week."""
    if not isinstance(payload, list):
        raise ValueError("Wynncraft loot pool response must be a list")

    docs = []
    for index, pool in enumerate(payload):
        if not isinstance(pool, dict):
            logger.warning("Skipping malformed Wynncraft pool at index %d", index)
            continue
        pool_type = pool.get("type")
        if pool_type not in RESET_HOURS:
            logger.warning("Skipping Wynncraft pool with unknown type at index %d: %r", index, pool_type)
            continue
        internal_name = pool.get("internalName")
        rewards = pool.get("rewards")
        if not isinstance(internal_name, str) or not internal_name.strip():
            logger.warning("Skipping Wynncraft pool without internalName at index %d", index)
            continue
        if not isinstance(rewards, list) or not rewards:
            logger.warning("Skipping Wynncraft pool with no rewards at index %d", index)
            continue

        year, week = get_lootpool_week_for_timestamp(now, reset_hour=RESET_HOURS[pool_type])
        docs.append({
            "_id": f"{pool_type}:{internal_name}:{year}-W{week:02d}",
            "type": pool_type,
            "internalName": internal_name,
            "name": pool.get("name") or internal_name,
            "year": year,
            "week": week,
            "rewards": rewards,
            "timestamp": now,
        })
    return docs


_default_service = None


def _service() -> WynncraftPoolService:
    global _default_service
    if _default_service is None:
        _default_service = WynncraftPoolService()
    return _default_service


def refresh() -> bool:
    return _service().refresh()


def get_current_pools(pool_type: Any) -> list[dict]:
    return _service().get_current_pools(pool_type)