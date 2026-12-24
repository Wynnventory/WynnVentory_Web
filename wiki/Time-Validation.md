# Time Validation

**Source:** `modules/utils/time_validation.py`

## Overview

Time calculations support Wynncraft's strict UTC reset schedules. Pool reset times determine the current week for the pool read routes and the pool refresh job; timestamp validation is retained for gambit submissions only.

## Reset Schedules

| Event | Reset Day | Reset Time (UTC) | Period |
|-------|-----------|-------------------|--------|
| **Raid pool** | Friday | 18:00 | Weekly |
| **Loot pool** | Friday | 19:00 | Weekly |
| **Gambits** | Daily | 18:00 | Daily |

Note that raid and loot pools reset on the same day but at different hours. This difference is used when assigning pools to weeks and displaying the next reset on the website.

## Timestamp Parsing

### parse_utc_timestamp(value)

Strict ISO-8601 UTC timestamp parser. **All timestamps in the system must be timezone-aware.**

Accepted formats:
- `"2026-01-04T14:22:33Z"` -- Zulu suffix
- `"2026-01-04T14:22:33.179345200Z"` -- with fractional seconds
- `"2026-01-04T14:22:33+00:00"` -- explicit UTC offset
- Timezone-aware `datetime` objects

Rejected:
- Naive datetimes (no timezone info) -- raises `ValueError`
- Legacy format `"YYYY-MM-DD HH:MM:SS"` (no T separator) -- raises `ValueError`
- Non-UTC-format strings without timezone indicator

Processing:
1. Normalize `Z` suffix to `+00:00`
2. Strip fractional seconds (precision is seconds only)
3. Parse via `datetime.fromisoformat()`
4. Convert to UTC, truncate microseconds

## Week Calculation

### get_lootpool_week() / get_raidpool_week()

Returns `(year, week)` tuple for the current moment using ISO week numbering.

### get_lootpool_week_for_timestamp(timestamp, reset_day=4, reset_hour)

Computes which Wynncraft week a given timestamp falls into:

```
1. Parse timestamp to UTC datetime
2. Find the most recent reset day (Friday = weekday 4)
3. If today IS the reset day but BEFORE reset hour:
   --> Use the previous week's reset as the anchor
4. Compute last_reset = anchor at reset_hour
5. Compute next_reset = last_reset + 7 days
6. If timestamp >= next_reset: return next_reset's ISO week/year
7. Otherwise: return last_reset's ISO week/year
```

Example (with loot reset at 19:00 UTC):
- Friday 18:59 UTC -> belongs to the previous week (hasn't reset yet)
- Friday 19:01 UTC -> belongs to the new week

## Gambit Day Calculation

### get_current_gambit_day(now=None)

Returns `(previous_reset, next_reset)` as UTC datetimes:

```
reset_hour = 18:00 UTC

If now >= today's 18:00:
    previous = today 18:00
    next     = tomorrow 18:00
Else:
    previous = yesterday 18:00
    next     = today 18:00
```

Pool week helpers use these reset hours to assign timestamps to a week. `get_week_range()` remains in use by the loot and raid web pages to display the next reset; only the reset-window debug check was removed with the pool submission flow.

## Time Validation Functions

### is_time_valid(pool_type, time_value)

Validates that a timestamp falls within the current period for a given pool type:

| Pool Type | Valid Window |
|-----------|-------------|
| `GAMBIT` | `[previous_gambit_reset, next_gambit_reset)` |

Used to reject gambit entries with timestamps outside the current daily window. Pool submission timestamp validation and reset-window debug logging are no longer part of the application.

## Constants

```python
raid_reset_hour = 18   # 6 PM UTC
loot_reset_hour = 19   # 7 PM UTC
reset_day = 4          # Friday (Python weekday: Monday=0)
```
