# Serve the official Wynncraft pools from the existing GET routes

Status: approved

## Intent

Wynncraft now publishes the lootrun and raid pools (`GET /v3/map/loot-pools`), so the
crowdsourced submissions are being removed. The GET routes and pages must show the official
data. Break clients only where the official API has no source for a field.

## Approaches

1. **Write official pools into the existing `lootpool` / `raidpool` collections (chosen).**
   Readers, paging, week counts and history stay as they are. Cost: official rewards must be
   converted to the old stored shape.
2. **Local item collection plus new readers over `wynncraft_pools`.** Gives a reusable item
   database, but needs a second refresh schedule, three re-implemented response shapes and a
   history fallback.

## Design

### Refresh (`WynncraftPoolService.refresh`)

1. Fetch and save the raw pools to `wynncraft_pools`, as today.
2. For each pool, compare the rewards with those last converted for that pool and week.
   - Unchanged: update only the `timestamp` of the `lootpool` / `raidpool` document.
   - Changed or not converted yet: fetch the item database and the five aspect lists once for
     the whole run, convert, and replace the document for that `region`, `year` and `week`.
3. If the item data cannot be fetched, leave the converted documents alone, record the failure
   and retry on the next run. Never store half-converted pools.

An official document always replaces a crowdsourced one for the same region and week. Older
weeks are not touched. Conversion is a pure function in its own module; the static reward table
sits next to it.

### Conversion

Regions are matched on `internalName`, ignoring case, because the docs and the live API differ
in casing. An unknown pool keeps its upstream `name` and logs a warning.

| `internalName` | `region` |
|---|---|
| `SCotlCamp1` | `Canyon of the Lost` |
| `NCotlCamp1` | `Canyon of the Lost (North)` (new) |
| `CorkusCamp1` | `Corkus` |
| `MHCamp1` | `Molten Heights` |
| `SKYCamp1` | `Sky Islands` |
| `SICamp1` | `Silent Expanse` |
| `WFrumaCamp1` | `Fruma Foray (West)` |
| `EFrumaCamp1` | `Fruma Foray (East)` |
| the five raids | upstream `name`, already identical |

Document `type` is `LOOTRUN` or `RAID`.

Rewards found in Wynncraft's item data:

- Items and tomes match by `displayName`, then `internalName`. With several matches, prefer the
  one whose rarity equals the reward `tier` (`Dark Matter` is both an ingredient and a helmet).
- Aspects match by `name`.
- `name` is the matched `displayName` (`Exhibition` becomes `Collection`).
- `rarity` is the reward `tier`, else the item's own tier, capitalised.
- `itemType`: weapon, armour, accessory `GearItem`; `CharmItem`; `TomeItem`; `AspectItem`.
- `type`: upper-case `subType` (`BOW`, `WEAPON_TOME`); `CHARM`; for aspects `ArcherAspect` etc.
- `icon`: `{format, value}` with `value` from `icon.value.name`; aspects use
  `aspect_attribute`.

Rewards with no item data (rarity `Common` unless noted):

| Upstream | `name` | `itemType` / `type` | `tier` | Icon |
|---|---|---|---|---|
| `AIR 4` | `Air Powder` | `PowderItem` / `AirPowder` | 4 | `powder.AirSmall` to tier 3, then `AirLarge` |
| `CORKIAN AMPLIFIER 3` | `Corkian Amplifier` (Legendary) | `AmplifierItem` / `CorkianAmplifier` | 3 | `augment.corkianAmplifier` |
| `CORKIAN INSULATOR`, `SIMULATOR` | `Corkian Insulator` (Mythic) | `InsulatorItem` / `Insulator` | - | `augment.corkianInsulator` |
| `Uth Rune` | same | `RuneItem` / `UthRune` | - | `rune.uth` |
| `Blue Ward` | same | `WardItem` / `BlueWard` | - | `ward.blue` |
| `§4Broken … Key` | without the colour code | `DungeonKeyItem` / camel-cased name | - | `dungeon.keyBroken` |
| `Emerald Block` | same | `EmeraldItem` / `EMERALD_BLOCK` | - | `emerald.emeraldBlock` |
| `Liquified Emerald` | `Liquid Emerald` | `EmeraldItem` / `LIQUID_EMERALD` | - | `emerald.liquidEmerald` |
| `Charm of the Corruption` | same (Fabled) | `CharmItem` / `CHARM` | - | `charm.corruption` |
| `Ability Shard` | same | `AbilityShardItem` / `AbilityShard` | - | `misc.abilityShard` |
| `MOUNT_FOOD heartyKibble2` | `Hearty Kibble` | `MountFoodItem` / `MountFood` | 2 | `mount.heartyKibble` |
| `GROOT IngredientBag1` | `Grootslang Ingredient Bag` | `IngredientBagItem` / `IngredientBag` | 1 | `pouch.crafterVaried` (2 `crafterPacked`, 3 `crafterStuffed`) |
| `FRUMA RiftModeTrinket` | `Rift Mode Trinket` | `TrinketItem` / `Trinket` | - | `misc.trinket` |

Anything else is kept with its upstream name and `itemType` `UnknownItem`, and logged.

### Shiny stat: the breaking change

The official API says whether a reward is shiny, but not which stat it tracks.

- `shinyStat` (v1) and `shiny_stat` (v2) are **removed from every pool response**, including
  older weeks. `shiny` stays.
- Market listings keep `shiny_stat`; it comes from the trade market.
- The lootrun "Shiny" group uses the `shiny` flag alone. The stat badge on `/lootrun` goes.

Released mods accept the missing field, but stop showing the ⬡ marker and sorting shinies first
until a mod release uses `shiny`.

### Readers

- Remove the shiny stat from the pool pipelines, the v2 pool serializer and the template.
- Raid page: put the new item types in "Misc"; keep an item without an icon readable.
- Remove the unused read path in `wynncraft_pool_service`. Web requests never call Wynncraft
  for pools.

## Testing and docs

- Unit tests for each conversion rule, using a trimmed copy of real API responses, and for the
  refresh rules: unchanged, changed, item data unavailable, crowdsourced document replaced.
- Route tests that pool responses have no shiny stat and market listings still do.
- Update `docs/API.md`, `docs/API_V2.md`, `docs/API_V2_MIGRATION.md`, `docs/openapi_v2.yaml`,
  and the wiki pages for loot pools, raid pools, the database layer and deployment.

## Rollout

1. Schedule `python -m jobs.refresh_wynncraft_pools` in each environment. With Heroku
   Scheduler's 10-minute interval, new pools appear up to about 10 minutes after a reset.
2. Deploy together with the submit-endpoint removal already in the working tree.
3. Run the job once right after deploying, so this week's crowdsourced documents are replaced.

## Not included

- The mod change (use `shiny`, add Canyon North, stop submitting pools).
- A local item database, and any change to gambits or older weeks.
