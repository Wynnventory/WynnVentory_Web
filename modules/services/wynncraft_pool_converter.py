"""Turn official Wynncraft pools into the documents the pool readers use.

The ``lootpool`` and ``raidpool`` collections hold the vocabulary the game mod
used to submit ("GearItem", "WEAPON_TOME", ...). Released mods, the API and the
website all rely on it, so official rewards are translated to it here.
"""
import hashlib
import json
import logging
import re
from collections import defaultdict
from typing import Optional

logger = logging.getLogger(__name__)

# Part of every fingerprint: raise it when the conversion changes, so pools that
# are already stored get converted again.
CONVERTER_VERSION = 2

POOL_TYPES = {"CAMP": "LOOTRUN", "RAID": "RAID"}

# Lowercase internalName -> region. The mod matches these names exactly.
CAMP_REGIONS = {
    "scotlcamp1": "Canyon of the Lost",
    "ncotlcamp1": "Canyon of the Lost (North)",
    "corkuscamp1": "Corkus",
    "mhcamp1": "Molten Heights",
    "skycamp1": "Sky Islands",
    "sicamp1": "Silent Expanse",
    "wfrumacamp1": "Fruma Foray (West)",
    "efrumacamp1": "Fruma Foray (East)",
}

ITEM_TYPES = {
    "weapon": "GearItem",
    "armour": "GearItem",
    "accessory": "GearItem",
    "charm": "CharmItem",
    "tome": "TomeItem",
    "ingredient": "IngredientItem",
    "material": "MaterialItem",
}

INGREDIENT_BAG_RAIDS = {
    "GROOT": "Grootslang",
    "ORPH": "Orphion",
    "COLOSSUS": "Colossus",
    "NAMELESS": "Nameless",
    "FRUMA": "Fruma",
}

# The game calls these bags Varied (Unique), Packed (Rare) and Stuffed (Legendary).
INGREDIENT_BAG_ICONS = {1: "pouch.crafterVaried", 2: "pouch.crafterPacked", 3: "pouch.crafterStuffed"}

# Rewards without item data that have one fixed name:
# upstream name -> (name, itemType, type, rarity, icon)
FIXED_REWARDS = {
    "CORKIAN INSULATOR": ("Corkian Insulator", "InsulatorItem", "Insulator", "Mythic", "augment.corkianInsulator"),
    "CORKIAN SIMULATOR": ("Corkian Simulator", "SimulatorItem", "Simulator", "Mythic", "augment.corkianSimulator"),
    "Emerald": ("Emerald", "EmeraldItem", "EMERALD", "Common", "emerald.emerald"),
    "Emerald Block": ("Emerald Block", "EmeraldItem", "EMERALD_BLOCK", "Common", "emerald.emeraldBlock"),
    "Liquified Emerald": ("Liquid Emerald", "EmeraldItem", "LIQUID_EMERALD", "Common", "emerald.liquidEmerald"),
    "Charm of the Corruption": ("Charm of the Corruption", "CharmItem", "CHARM", "Fabled", "charm.corruption"),
    "Ability Shard": ("Ability Shard", "AbilityShardItem", "AbilityShard", "Common", "misc.abilityShard"),
}

_POWDER = re.compile(r"(AIR|EARTH|FIRE|THUNDER|WATER) (\d+)")
_AMPLIFIER = re.compile(r"CORKIAN AMPLIFIER (\d+)")
_RUNE_OR_WARD = re.compile(r"(\w+) (Rune|Ward)")
_DUNGEON_KEY = re.compile(r".+ Key")
_MOUNT_FOOD = re.compile(r"MOUNT_FOOD ([A-Za-z]+)(\d*)")
_INGREDIENT_BAG = re.compile(r"(\w+) IngredientBag(\d*)")
_TRINKET = re.compile(r"\w+ (\w*Trinket)")
_COLOUR_CODE = re.compile(r"§.")


def _clean(name: str) -> str:
    """Drop colour codes and the marker Wynncraft appends to duplicate names."""
    return _COLOUR_CODE.sub("", name).replace("֎", "").strip()


def _split_camel_case(value: str) -> str:
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value)
    return words[:1].upper() + words[1:]


def _rarity(value) -> Optional[str]:
    """Stored rarity, or None for values that are not one (ingredient tiers)."""
    if not isinstance(value, str) or not value or value.upper().startswith("TIER_"):
        return None
    return "Common" if value.upper() == "NORMAL" else value.capitalize()


def _icon(icon, icon_format=None) -> Optional[dict]:
    if not isinstance(icon, dict):
        return None
    value = icon.get("value")
    if isinstance(value, dict):
        value = value.get("name")
    if not value:
        return None
    return {"format": icon_format or icon.get("format"), "value": value.replace(":", "_")}


def _tier(digits: str) -> Optional[int]:
    return int(digits) if digits else None


class ItemIndex:
    """Lookup over Wynncraft's item database and aspect lists."""

    def __init__(self, items: list[dict], aspects: list[dict]):
        self._by_display_name = defaultdict(list)
        self._by_internal_name = defaultdict(list)
        for item in items:
            for field, index in (("displayName", self._by_display_name),
                                 ("internalName", self._by_internal_name)):
                if item.get(field):
                    index[_clean(item[field])].append(item)
        self._aspects = {_clean(aspect["name"]): aspect for aspect in aspects if aspect.get("name")}

    def find_item(self, name: str, tier: Optional[str]) -> Optional[dict]:
        matches = self._by_display_name.get(name) or self._by_internal_name.get(name)
        if not matches:
            return None
        # Some names are shared, e.g. "Dark Matter" is an ingredient and a helmet.
        wanted = _rarity(tier)
        return next((item for item in matches if _rarity(item.get("tier")) == wanted), matches[0])

    def find_aspect(self, name: str) -> Optional[dict]:
        return self._aspects.get(name)


def rewards_fingerprint(pool: dict) -> str:
    """Identifies the rewards a stored document was converted from."""
    content = json.dumps([CONVERTER_VERSION, pool["rewards"]], sort_keys=True, default=str)
    return hashlib.sha256(content.encode()).hexdigest()


def region_name(pool: dict) -> str:
    if pool["type"] == "RAID":
        return pool["name"]
    region = CAMP_REGIONS.get(pool["internalName"].lower())
    if region is None:
        logger.warning("No region name for Wynncraft camp %r, using %r", pool["internalName"], pool["name"])
        return pool["name"]
    return region


def convert_pool(pool: dict, index: ItemIndex) -> dict:
    """Convert one normalized official pool into a lootpool/raidpool document."""
    return {
        "region": region_name(pool),
        "type": POOL_TYPES[pool["type"]],
        "year": pool["year"],
        "week": pool["week"],
        "timestamp": pool["timestamp"],
        "source_hash": rewards_fingerprint(pool),
        "items": [_convert_reward(reward, index) for reward in pool["rewards"]
                  if isinstance(reward, dict) and isinstance(reward.get("name"), str)],
    }


def _convert_reward(reward: dict, index: ItemIndex) -> dict:
    name = _clean(reward["name"])
    fields = (_from_item_data(name, reward, index)
              or _from_name(name)
              or _unknown(name))
    return {
        "name": fields["name"],
        "amount": reward.get("amount", 1),
        "rarity": _rarity(reward.get("tier")) or fields.get("rarity") or "Common",
        "shiny": reward.get("shiny") is True,
        "itemType": fields["itemType"],
        "type": fields["type"],
        "tier": fields.get("tier"),
        "icon": fields.get("icon"),
    }


def _from_item_data(name: str, reward: dict, index: ItemIndex) -> Optional[dict]:
    if reward.get("type") == "ASPECT":
        aspect = index.find_aspect(name)
        if aspect is None:
            return None
        return {
            "name": name,
            "itemType": "AspectItem",
            "type": f"{(aspect.get('requiredClass') or '').capitalize()}Aspect",
            "rarity": _rarity(aspect.get("rarity")),
            "icon": _icon(aspect.get("icon"), "aspect_attribute"),
        }

    item = index.find_item(name, reward.get("tier"))
    item_type = ITEM_TYPES.get(item.get("type")) if item else None
    if item_type is None:
        return None
    subtype = item.get("subType") or ("charm" if item_type == "CharmItem" else None)
    ingredient_tier = re.fullmatch(r"TIER_(\d+)", str(item.get("tier")))
    return {
        "name": _clean(item.get("displayName") or name),
        "itemType": item_type,
        "type": subtype.upper() if subtype else None,
        "rarity": _rarity(item.get("tier")),
        "tier": int(ingredient_tier.group(1)) if ingredient_tier else None,
        "icon": _icon(item.get("icon")),
    }


def _from_name(name: str) -> Optional[dict]:
    """Rewards Wynncraft's item database does not list, recognised by name."""
    if name in FIXED_REWARDS:
        fixed_name, item_type, subtype, rarity, icon = FIXED_REWARDS[name]
        return _named(fixed_name, item_type, subtype, icon, rarity=rarity)
    if match := _POWDER.fullmatch(name):
        element, tier = match[1].capitalize(), int(match[2])
        size = "Small" if tier <= 3 else "Large"
        return _named(f"{element} Powder", "PowderItem", f"{element}Powder", f"powder.{element}{size}", tier)
    if match := _AMPLIFIER.fullmatch(name):
        return _named("Corkian Amplifier", "AmplifierItem", "CorkianAmplifier", "augment.corkianAmplifier",
                      int(match[1]), rarity="Legendary")
    if match := _RUNE_OR_WARD.fullmatch(name):
        kind = match[2]
        return _named(name, f"{kind}Item", f"{match[1].capitalize()}{kind}", f"{kind.lower()}.{match[1].lower()}")
    if _DUNGEON_KEY.fullmatch(name):
        subtype = "".join(word.capitalize() for word in name.split())
        icon = "dungeon.keyBroken" if name.startswith("Broken") else "dungeon.key"
        return _named(name, "DungeonKeyItem", subtype, icon)
    if match := _MOUNT_FOOD.fullmatch(name):
        return _named(_split_camel_case(match[1]), "MountFoodItem", "MountFood", f"mount.{match[1]}",
                      _tier(match[2]))
    if match := _INGREDIENT_BAG.fullmatch(name):
        raid = INGREDIENT_BAG_RAIDS.get(match[1], match[1].capitalize())
        tier = _tier(match[2])
        return _named(f"{raid} Ingredient Bag", "IngredientBagItem", "IngredientBag",
                      INGREDIENT_BAG_ICONS.get(tier), tier)
    if match := _TRINKET.fullmatch(name):
        return _named(_split_camel_case(match[1]), "TrinketItem", "Trinket", "misc.trinket")
    return None


def _named(name, item_type, subtype, icon=None, tier=None, rarity="Common") -> dict:
    return {
        "name": name,
        "itemType": item_type,
        "type": subtype,
        "tier": tier,
        "rarity": rarity,
        "icon": {"format": "attribute", "value": icon} if icon else None,
    }


def _unknown(name: str) -> dict:
    logger.warning("Wynncraft pool reward %r is not known, storing it as is", name)
    return {"name": name, "itemType": "UnknownItem", "type": None}
