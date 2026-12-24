import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests

from jobs import refresh_wynncraft_pools
from modules.repositories.wynncraft_pool_repo import SYNC_ID, WynncraftPoolRepository
from modules.routes.api import wynncraft_api
from modules.routes.api.wynncraft_api import UpstreamError
from modules.services.wynncraft_pool_service import (
    PREVIEW_LEVEL,
    WynncraftPoolService,
    fetch_item_index,
    normalize_pools,
)
from modules.services.wynncraft_pool_converter import ItemIndex
from modules.utils.time_validation import get_lootpool_week_for_timestamp
from tests.fake_mongo import FakeCollection

NOW = datetime(2026, 12, 18, 18, 30, tzinfo=timezone.utc)


def pool(pool_type="CAMP", internal_name="North", name="North Pool", rewards=None):
    return {
        "type": pool_type,
        "internalName": internal_name,
        "name": name,
        "rewards": rewards if rewards is not None else [{"name": "Reward", "type": "ITEM", "amount": 1}],
    }


class WynncraftPoolServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.pools = FakeCollection()
        self.sync = FakeCollection()
        self.lootpool = FakeCollection()
        self.raidpool = FakeCollection()
        self.repository = WynncraftPoolRepository(self.pools, self.sync, self.lootpool, self.raidpool)
        self.item_index_fetcher = Mock(return_value=ItemIndex([], []))
        self.fetcher = Mock(return_value=[pool(), pool("RAID", "Orphion", "Orphion's Nexus")])
        self.now = NOW
        self.service = WynncraftPoolService(self.repository, self.fetcher, lambda: self.now,
                                            self.item_index_fetcher)


class TestRefreshAndCaching(WynncraftPoolServiceTestCase):
    def test_refresh_stores_each_pool_in_its_own_reset_week(self):
        self.assertTrue(self.service.refresh())

        self.assertEqual(2, len(self.pools.docs))
        docs = {doc["type"]: doc for doc in self.pools.docs}
        self.assertEqual(get_lootpool_week_for_timestamp(NOW, reset_hour=19),
                         (docs["CAMP"]["year"], docs["CAMP"]["week"]))
        self.assertEqual(get_lootpool_week_for_timestamp(NOW, reset_hour=18),
                         (docs["RAID"]["year"], docs["RAID"]["week"]))
        self.assertNotEqual((docs["CAMP"]["year"], docs["CAMP"]["week"]),
                            (docs["RAID"]["year"], docs["RAID"]["week"]))
        camp_year, camp_week = get_lootpool_week_for_timestamp(NOW, reset_hour=19)
        self.assertEqual(f"CAMP:North:{camp_year}-W{camp_week:02d}", docs["CAMP"]["_id"])

    def test_refresh_is_shared_and_replaces_snapshots_after_interval_without_duplicates(self):
        self.assertTrue(self.service.refresh())
        self.now += timedelta(minutes=4)
        self.assertFalse(self.service.refresh())
        self.fetcher.return_value = [pool(name="Updated North"), pool("RAID", "Orphion", "Updated Nexus")]
        self.now += timedelta(minutes=1)
        self.assertTrue(self.service.refresh())

        self.assertEqual(2, self.fetcher.call_count)
        self.assertEqual(2, len(self.pools.docs))
        self.assertIn("Updated North", [doc["name"] for doc in self.pools.docs])
        self.fetcher.assert_called_with(level=PREVIEW_LEVEL)

    def test_a_new_week_keeps_previous_week_and_adds_new_documents(self):
        self.service.refresh()
        self.now += timedelta(days=7)

        self.assertTrue(self.service.refresh())

        self.assertEqual(4, len(self.pools.docs))
        self.assertEqual(4, len({doc["_id"] for doc in self.pools.docs}))

    def test_failure_is_recorded_and_retried_only_after_retry_interval(self):
        self.service.refresh()
        self.now += timedelta(minutes=5)
        self.fetcher.side_effect = RuntimeError("upstream unavailable")

        with self.assertRaisesRegex(RuntimeError, "upstream unavailable"):
            self.service.refresh()
        self.assertEqual("failed", self.sync.find_one({"_id": SYNC_ID})["status"])
        self.assertEqual(2, len(self.pools.docs))

        self.now += timedelta(seconds=59)
        self.assertFalse(self.service.refresh())
        self.now += timedelta(seconds=1)
        self.fetcher.side_effect = None
        self.fetcher.return_value = [pool(), pool("RAID", "Orphion", "Orphion's Nexus")]
        self.assertTrue(self.service.refresh())

    def test_existing_refresh_lease_prevents_an_upstream_call(self):
        self.assertTrue(self.repository.claim_refresh(NOW, NOW + timedelta(minutes=1)))

        self.assertFalse(self.service.refresh())
        self.fetcher.assert_not_called()

    def test_two_claims_at_same_instant_have_one_winner(self):
        claims = [self.repository.claim_refresh(NOW, NOW + timedelta(minutes=1)) for _ in range(2)]

        self.assertEqual([True, False], claims)


class TestPublishing(WynncraftPoolServiceTestCase):
    """What a refresh leaves in the collections the API and website read."""

    def refresh_later(self, minutes=5):
        self.now += timedelta(minutes=minutes)
        return self.service.refresh()

    def test_pools_are_published_to_the_collection_of_their_type(self):
        self.service.refresh()

        self.assertEqual([("North Pool", "LOOTRUN")], [(d["region"], d["type"]) for d in self.lootpool.docs])
        self.assertEqual([("Orphion's Nexus", "RAID")], [(d["region"], d["type"]) for d in self.raidpool.docs])
        self.assertEqual(["Reward"], [item["name"] for item in self.lootpool.docs[0]["items"]])

    def test_unchanged_rewards_only_move_the_timestamp(self):
        self.service.refresh()
        self.refresh_later()

        self.item_index_fetcher.assert_called_once_with()
        self.assertEqual([self.now], [doc["timestamp"] for doc in self.lootpool.docs])

    def test_changed_rewards_replace_the_document(self):
        self.service.refresh()
        self.fetcher.return_value = [pool(rewards=[{"name": "Uth Rune", "type": "ITEM", "amount": 2}])]
        self.refresh_later()

        self.assertEqual(2, self.item_index_fetcher.call_count)
        self.assertEqual([["Uth Rune"]], [[i["name"] for i in d["items"]] for d in self.lootpool.docs])

    def test_a_crowdsourced_pool_of_the_same_week_is_replaced_and_older_weeks_are_kept(self):
        year, week = get_lootpool_week_for_timestamp(NOW, reset_hour=19)
        crowdsourced = {"region": "North Pool", "year": year, "week": week, "timestamp": NOW,
                        "modVersion": "2.2.5", "items": [{"name": "Old"}]}
        self.lootpool.insert_one(crowdsourced)
        self.lootpool.insert_one({**crowdsourced, "week": week - 1})

        self.service.refresh()

        docs = {doc["week"]: doc for doc in self.lootpool.docs}
        self.assertEqual({week - 1, week}, set(docs))
        self.assertEqual("Reward", docs[week]["items"][0]["name"])
        self.assertNotIn("modVersion", docs[week])
        self.assertEqual("Old", docs[week - 1]["items"][0]["name"])

    def test_without_item_data_nothing_is_published_until_a_retry_succeeds(self):
        self.item_index_fetcher.side_effect = RuntimeError("items unavailable")
        with self.assertRaisesRegex(RuntimeError, "items unavailable"):
            self.service.refresh()

        self.assertEqual([], self.lootpool.docs + self.raidpool.docs)
        self.assertEqual("failed", self.sync.find_one({"_id": SYNC_ID})["status"])

        self.item_index_fetcher.side_effect = None
        self.assertTrue(self.refresh_later(minutes=1))
        self.assertEqual(1, len(self.lootpool.docs))


class TestItemIndexDownload(unittest.TestCase):
    @patch("modules.services.wynncraft_pool_service.get_aspects")
    @patch("modules.services.wynncraft_pool_service.get_item_database")
    def test_all_classes_are_loaded_and_unusable_answers_are_rejected(self, get_items, get_aspects):
        get_items.return_value = [{"displayName": "Warp", "type": "weapon"}]
        get_aspects.side_effect = lambda name: [{"name": f"Aspect of {name}"}]

        index = fetch_item_index()

        self.assertIsNotNone(index.find_item("Warp", None))
        for class_name in ("archer", "assassin", "mage", "shaman", "warrior"):
            self.assertIsNotNone(index.find_aspect(f"Aspect of {class_name}"))

        for bad in ([], {"error": "x"}, None):
            with self.subTest(items=bad), self.assertRaisesRegex(ValueError, "unusable item data"):
                get_items.return_value = bad
                fetch_item_index()


class TestPayloadValidation(unittest.TestCase):
    def test_unknown_type_missing_internal_name_and_empty_rewards_are_skipped(self):
        docs = normalize_pools([
            pool("UNKNOWN", "Unknown"),
            pool("CAMP", ""),
            pool("RAID", "Empty", rewards=[]),
            pool("CAMP", "Valid"),
        ], NOW)

        year, week = get_lootpool_week_for_timestamp(NOW, reset_hour=19)
        self.assertEqual([f"CAMP:Valid:{year}-W{week:02d}"], [doc["_id"] for doc in docs])

    def test_non_list_payload_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "must be a list"):
            normalize_pools({"pool": pool()}, NOW)

    def test_empty_or_entirely_invalid_payload_fails_refresh_without_replacing_cache(self):
        pools = FakeCollection()
        sync = FakeCollection()
        repository = WynncraftPoolRepository(pools, sync, FakeCollection(), FakeCollection())
        repository.save_pools(normalize_pools([pool()], NOW))
        service = WynncraftPoolService(repository, lambda **_kwargs: [pool("UNKNOWN", "Bad")], lambda: NOW)

        with self.assertRaisesRegex(ValueError, "no usable loot pools"):
            service.refresh()

        self.assertEqual(1, len(pools.docs))
        self.assertEqual("failed", sync.find_one({"_id": SYNC_ID})["status"])


class TestWynncraftApiClient(unittest.TestCase):
    @patch.object(wynncraft_api.requests, "get")
    def test_client_uses_map_endpoint_level_and_timeout(self, get):
        get.return_value.json.return_value = [pool()]

        result = wynncraft_api.get_loot_pools(level=PREVIEW_LEVEL)

        self.assertEqual([pool()], result)
        get.assert_called_once_with(
            "https://api.wynncraft.com/v3/map/loot-pools", params={"level": PREVIEW_LEVEL}, timeout=10
        )
        get.return_value.raise_for_status.assert_called_once_with()

    @patch.object(wynncraft_api.requests, "get")
    def test_client_omits_level_parameter_when_not_requested(self, get):
        get.return_value.json.return_value = []

        wynncraft_api.get_loot_pools()

        get.assert_called_once_with("https://api.wynncraft.com/v3/map/loot-pools", params=None, timeout=10)

    @patch.object(wynncraft_api.requests, "get")
    def test_client_requests_the_full_item_database_and_one_class_of_aspects(self, get):
        wynncraft_api.get_item_database()
        get.assert_called_with("https://api.wynncraft.com/v3/item/database?fullResult", timeout=60)

        wynncraft_api.get_aspects("mage")
        get.assert_called_with("https://api.wynncraft.com/v3/aspects/mage", timeout=10)

    @patch.object(wynncraft_api.requests, "get")
    def test_429_and_server_errors_raise_upstream_error(self, get):
        for status in (429, 503):
            with self.subTest(status=status):
                response = get.return_value
                response.raise_for_status.side_effect = requests.HTTPError(f"{status} error")
                with self.assertRaises(UpstreamError):
                    wynncraft_api.get_loot_pools()
                response.raise_for_status.side_effect = None


class TestRefreshJob(unittest.TestCase):
    @patch("jobs.refresh_wynncraft_pools.refresh")
    def test_successful_refresh_returns_zero(self, refresh):
        self.assertEqual(0, refresh_wynncraft_pools.main())
        refresh.assert_called_once_with()

    @patch("jobs.refresh_wynncraft_pools.refresh", side_effect=RuntimeError("offline"))
    def test_failed_refresh_returns_one(self, _refresh):
        self.assertEqual(1, refresh_wynncraft_pools.main())


if __name__ == "__main__":
    unittest.main()