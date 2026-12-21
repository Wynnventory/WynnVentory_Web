"""Refresh official Wynncraft lootrun and raid pools into MongoDB."""
import logging
import sys

from modules.services.wynncraft_pool_service import refresh

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


def main() -> int:
    try:
        refresh()
        return 0
    except Exception:
        logging.exception("Wynncraft loot pool refresh job failed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())