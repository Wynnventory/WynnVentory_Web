import unittest
from datetime import datetime, timezone
from pathlib import Path

from modules.services.wynncraft_pool_converter import (
    ItemIndex,
    convert_pool,
    rewards_fingerprint,
)

ICONS_DIR = Path(__file__).parent.parent / "modules/routes/web/static/icons/wynn_icons"
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def icon(name, item_id="minecraft:potion"):
    return {"format": "attribute", "value": {"id": item_id, "name": name, "customModelData": {}}}


# Trimmed entries of GET /v3/item/database?fullResult and GET /v3/aspects/{class}.
ITEMS = [
    {"displayName": "Weathered", "internalName": "Weathered", "type": "weapon", "subType": "dagger",
     "tier": "mythic", "icon": icon("dagger.air3")},
    {"displayName": "Dark Matter", "internalName": "Dark Matter", "type": "ingredient",
     "tier": "TIER_2", "icon": icon("ingredient.darkMatter")},
    {"displayName": "Dark Matter֎", "internalName": "Dark Matter֎", "type": "armour", "subType": "helmet",
     "tier": "fabled", "icon": {"format": "skin", "value": "159ea9"}},
    {"displayName": "Collection", "internalName": "Exhibition", "type": "accessory", "subType": "necklace",
     "tier": "fabled", "icon": icon("necklace.fire2")},
    {"displayName": "Charm of the Void", "internalName": "Charm of the Void", "type": "charm",
     "tier": "fabled", "icon": icon("charm.void")},
    {"displayName": "Abyssal Tome of Combat Mastery III֎", "internalName": "Abyssal3b", "type": "tome",
     "subType": "weapon_tome", "tier": "fabled", "icon": icon("tome.weapon")},
    {"displayName": "Plain Stick", "internalName": "Plain Stick", "type": "weapon", "subType": "wand",
     "tier": "normal"},
]
ASPECTS = [
    {"name": "Aspect of Bullet Hell", "rarity": "legendary", "requiredClass": "archer",
     "icon": icon("abilityTree.aspectArcher")},
]
INDEX = ItemIndex(ITEMS, ASPECTS)


def reward(name, kind="ITEM", tier=None, amount=1, **extra):
    out = {"name": name, "type": kind, "amount": amount, "always": False, **extra}
    if tier:
        out["tier"] = tier
    return out


def official_pool(*rewards, internal_name="CorkusCamp1", name="The Corkus Traversal", pool_type="CAMP"):
    return {"_id": "x", "type": pool_type, "internalName": internal_name, "name": name,
            "year": 2026, "week": 51, "timestamp": NOW, "rewards": list(rewards)}


def convert(*args, **kwargs):
    return convert_pool(official_pool(reward(*args, **kwargs)), INDEX)["items"][0]


class TestPoolDocument(unittest.TestCase):
    def test_document_has_the_stored_pool_shape(self):
        pool = official_pool(reward("Weathered", tier="MYTHIC"))
        doc = convert_pool(pool, INDEX)

        self.assertEqual({"region", "type", "year", "week", "timestamp", "items", "source_hash"}, set(doc))
        self.assertEqual(("Corkus", "LOOTRUN", 2026, 51, NOW),
                         (doc["region"], doc["type"], doc["year"], doc["week"], doc["timestamp"]))
        self.assertEqual(rewards_fingerprint(pool), doc["source_hash"])

    def test_every_official_camp_maps_to_the_region_name_the_mod_matches_on(self):
        expected = {
            "SCotlCamp1": "Canyon of the Lost",
            "NCotlCamp1": "Canyon of the Lost (North)",
            "CorkusCamp1": "Corkus",
            "MHCamp1": "Molten Heights",
            "SKYCamp1": "Sky Islands",
            "SICamp1": "Silent Expanse",
            "WFrumaCamp1": "Fruma Foray (West)",
            "EFrumaCamp1": "Fruma Foray (East)",
            "corkusCamp1": "Corkus",  # casing used in Wynncraft's docs
        }
        for internal_name, region in expected.items():
            with self.subTest(internal_name=internal_name):
                doc = convert_pool(official_pool(reward("Uth Rune"), internal_name=internal_name), INDEX)
                self.assertEqual(region, doc["region"])

    def test_raids_and_unknown_camps_keep_the_official_name(self):
        raid = convert_pool(official_pool(reward("Uth Rune"), internal_name="orphion",
                                          name="Orphion's Nexus of Light", pool_type="RAID"), INDEX)
        self.assertEqual(("Orphion's Nexus of Light", "RAID"), (raid["region"], raid["type"]))

        with self.assertLogs("modules.services.wynncraft_pool_converter", "WARNING"):
            camp = convert_pool(official_pool(reward("Uth Rune"), internal_name="NewCamp1", name="New Camp"), INDEX)
        self.assertEqual("New Camp", camp["region"])

    def test_fingerprint_changes_only_with_the_rewards(self):
        first = official_pool(reward("Uth Rune", amount=2))
        same = dict(first, timestamp=None, week=52)
        self.assertEqual(rewards_fingerprint(first), rewards_fingerprint(same))
        self.assertNotEqual(rewards_fingerprint(first),
                            rewards_fingerprint(official_pool(reward("Uth Rune", amount=3))))


class TestRewardsWithItemData(unittest.TestCase):
    def test_gear_keeps_the_shiny_flag_and_never_carries_a_shiny_stat(self):
        item = convert("Weathered", tier="MYTHIC", shiny=True)
        self.assertEqual({
            "name": "Weathered", "amount": 1, "rarity": "Mythic", "shiny": True,
            "itemType": "GearItem", "type": "DAGGER", "tier": None,
            "icon": {"format": "attribute", "value": "dagger.air3"},
        }, item)
        self.assertIs(False, convert("Weathered", tier="MYTHIC")["shiny"])

    def test_a_shared_name_resolves_to_the_entry_with_the_rewards_tier(self):
        item = convert("Dark Matter", tier="FABLED")
        self.assertEqual(("Dark Matter", "GearItem", "HELMET", "Fabled"),
                         (item["name"], item["itemType"], item["type"], item["rarity"]))
        self.assertEqual({"format": "skin", "value": "159ea9"}, item["icon"])

    def test_internal_names_resolve_to_the_display_name_and_item_tier(self):
        item = convert("Exhibition")
        self.assertEqual(("Collection", "NECKLACE", "Fabled"), (item["name"], item["type"], item["rarity"]))

    def test_charm_tome_and_aspect(self):
        charm = convert("Charm of the Void", tier="FABLED")
        self.assertEqual(("CharmItem", "CHARM"), (charm["itemType"], charm["type"]))
        tome = convert("Abyssal Tome of Combat Mastery III", "TOME", "FABLED")
        self.assertEqual(("Abyssal Tome of Combat Mastery III", "TomeItem", "WEAPON_TOME"),
                         (tome["name"], tome["itemType"], tome["type"]))
        aspect = convert("Aspect of Bullet Hell", "ASPECT", "LEGENDARY")
        self.assertEqual(("AspectItem", "ArcherAspect", "Legendary"),
                         (aspect["itemType"], aspect["type"], aspect["rarity"]))
        self.assertEqual({"format": "aspect_attribute", "value": "abilityTree.aspectArcher"}, aspect["icon"])

    def test_normal_rarity_is_stored_as_common_and_a_missing_icon_is_none(self):
        item = convert("Plain Stick")
        self.assertEqual(("Common", None), (item["rarity"], item["icon"]))

    def test_an_ingredient_tier_is_a_number_not_a_rarity(self):
        item = convert("Dark Matter", "INGREDIENT")
        self.assertEqual(("IngredientItem", "Common", 2), (item["itemType"], item["rarity"], item["tier"]))


class TestRewardsWithoutItemData(unittest.TestCase):
    def test_known_families(self):
        cases = {
            # upstream: name, itemType, type, tier, rarity, icon
            "AIR 3": ("Air Powder", "PowderItem", "AirPowder", 3, "Common", "powder.AirSmall"),
            "THUNDER 4": ("Thunder Powder", "PowderItem", "ThunderPowder", 4, "Common", "powder.ThunderLarge"),
            "CORKIAN AMPLIFIER 3": ("Corkian Amplifier", "AmplifierItem", "CorkianAmplifier", 3, "Legendary",
                                    "augment.corkianAmplifier"),
            "CORKIAN INSULATOR": ("Corkian Insulator", "InsulatorItem", "Insulator", None, "Mythic",
                                  "augment.corkianInsulator"),
            "CORKIAN SIMULATOR": ("Corkian Simulator", "SimulatorItem", "Simulator", None, "Mythic",
                                  "augment.corkianSimulator"),
            "Uth Rune": ("Uth Rune", "RuneItem", "UthRune", None, "Common", "rune.uth"),
            "Blue Ward": ("Blue Ward", "WardItem", "BlueWard", None, "Common", "ward.blue"),
            "§4Broken Sand-Swept Tomb Key": ("Broken Sand-Swept Tomb Key", "DungeonKeyItem",
                                             "BrokenSand-sweptTombKey", None, "Common", "dungeon.keyBroken"),
            "Emerald Block": ("Emerald Block", "EmeraldItem", "EMERALD_BLOCK", None, "Common",
                              "emerald.emeraldBlock"),
            "Liquified Emerald": ("Liquid Emerald", "EmeraldItem", "LIQUID_EMERALD", None, "Common",
                                  "emerald.liquidEmerald"),
            "Charm of the Corruption": ("Charm of the Corruption", "CharmItem", "CHARM", None, "Fabled",
                                        "charm.corruption"),
            "Ability Shard": ("Ability Shard", "AbilityShardItem", "AbilityShard", None, "Common",
                              "misc.abilityShard"),
            "MOUNT_FOOD heartyKibble2": ("Hearty Kibble", "MountFoodItem", "MountFood", 2, "Common",
                                         "mount.heartyKibble"),
            "MOUNT_FOOD goldenBlend": ("Golden Blend", "MountFoodItem", "MountFood", None, "Common",
                                       "mount.goldenBlend"),
            "GROOT IngredientBag1": ("Grootslang Ingredient Bag", "IngredientBagItem", "IngredientBag", 1,
                                     "Common", "pouch.crafterVaried"),
            "ORPH IngredientBag2": ("Orphion Ingredient Bag", "IngredientBagItem", "IngredientBag", 2,
                                    "Common", "pouch.crafterPacked"),
            "FRUMA IngredientBag3": ("Fruma Ingredient Bag", "IngredientBagItem", "IngredientBag", 3,
                                     "Common", "pouch.crafterStuffed"),
            "FRUMA RiftModeTrinket": ("Rift Mode Trinket", "TrinketItem", "Trinket", None, "Common",
                                      "misc.trinket"),
        }
        for upstream, (name, item_type, subtype, tier, rarity, icon_value) in cases.items():
            with self.subTest(upstream=upstream):
                self.assertEqual({
                    "name": name, "amount": 7, "rarity": rarity, "shiny": False,
                    "itemType": item_type, "type": subtype, "tier": tier,
                    "icon": {"format": "attribute", "value": icon_value} if icon_value else None,
                }, convert(upstream, amount=7))
                self.assertTrue((ICONS_DIR / f"{icon_value}.webp").is_file(), f"no icon file for {icon_value}")

    def test_an_ingredient_bag_of_an_unknown_tier_has_no_icon(self):
        self.assertIsNone(convert("GROOT IngredientBag9")["icon"])

    def test_an_unknown_reward_is_kept_and_logged(self):
        with self.assertLogs("modules.services.wynncraft_pool_converter", "WARNING") as logs:
            item = convert("Mystery Thing", tier="RARE")
        self.assertEqual(("Mystery Thing", "UnknownItem", None, "Rare"),
                         (item["name"], item["itemType"], item["type"], item["rarity"]))
        self.assertIn("Mystery Thing", logs.output[0])

    def test_a_malformed_reward_is_skipped(self):
        doc = convert_pool(official_pool("nonsense", {"amount": 1}, reward("Uth Rune")), INDEX)
        self.assertEqual(["Uth Rune"], [item["name"] for item in doc["items"]])


if __name__ == "__main__":
    unittest.main()
