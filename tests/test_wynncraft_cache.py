import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from modules.routes.api.wynncraft_api import Cache


class TestWynncraftCache(unittest.TestCase):
    def test_returns_value_until_it_expires(self):
        with patch('modules.routes.api.wynncraft_api.time.time') as clock:
            clock.return_value = 1000.0
            cache = Cache()
            cache.set('a', 1, ttl=10)
            self.assertEqual(cache.get('a'), 1)
            clock.return_value = 1010.0
            self.assertIsNone(cache.get('a'))

    def test_expired_entries_are_dropped_without_being_asked_for_again(self):
        with patch('modules.routes.api.wynncraft_api.time.time') as clock:
            clock.return_value = 1000.0
            cache = Cache()
            for i in range(20):
                cache.set(f'old{i}', i, ttl=10)
            clock.return_value = 1011.0
            cache.set('new', 1, ttl=10)
            self.assertEqual(list(cache.cache), ['new'])

    def test_oldest_entry_is_dropped_when_full(self):
        cache = Cache(max_entries=2)
        for key in ('a', 'b', 'c'):
            cache.set(key, key)
        self.assertEqual(list(cache.cache), ['b', 'c'])

    def test_rewriting_a_key_does_not_evict_another(self):
        cache = Cache(max_entries=2)
        cache.set('a', 1)
        cache.set('b', 1)
        cache.set('a', 2)
        self.assertEqual((cache.get('a'), cache.get('b')), (2, 1))

    def test_threads_can_share_a_cache_with_expiring_entries(self):
        cache = Cache(max_entries=5)

        def hammer(n):
            for i in range(500):
                cache.set(str(i % 10), n, ttl=0)
                cache.get(str(i % 10))

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(hammer, range(8)))
        self.assertLessEqual(len(cache.cache), 5)


if __name__ == '__main__':
    unittest.main()
