"""Conservative public pedestrian access rules for the offline OSM graph."""

import re

WALKABLE = {
    "footway", "pedestrian", "living_street", "residential", "unclassified", "service",
    "tertiary", "tertiary_link", "secondary", "secondary_link", "primary", "primary_link",
    "path", "track", "steps", "cycleway", "road", "bridleway", "trunk", "trunk_link",
}
MAJOR = {"primary", "primary_link", "secondary", "secondary_link", "trunk", "trunk_link"}
NONPUBLIC_BY_DEFAULT = {"trunk", "trunk_link", "bridleway"}
ALLOWED = {"yes", "designated", "permissive", "official"}
BLOCKED = {
    "no", "private", "use_sidepath", "customers", "delivery", "permit", "agricultural", "forestry", "destination",
}
INDOOR = {"yes", "room", "area", "corridor"}
INACCESSIBLE_BARRIER = {"wall", "fence", "hedge", "retaining_wall"}
FORWARD_VALUES = {"yes", "1", "true"}
FIXED_DIRECTIONS = FORWARD_VALUES | {"-1"}
CONDITION_VALUES = re.compile(r"(?:^|;)\s*([a-z0-9_-]+)\s*@")


def condition_values(tags, key):
    return set(CONDITION_VALUES.findall(tags.get(key + ":conditional", "")))


def direction_mask(value):
    if value in FORWARD_VALUES:
        return 1
    if value == "-1":
        return 2
    return 0 if value in {"alternating", "reversible"} else 3


def carriageway_access(tags, road):
    sidewalk = tags.get("sidewalk")
    both = tags.get("sidewalk:both", sidewalk)
    sides = (tags.get("sidewalk:left", both), tags.get("sidewalk:right", both))
    if sides in (("separate", "separate"), ("separate", "no"), ("no", "separate")):
        return False
    return road not in MAJOR or sides != ("no", "no")


def directional_access(tags, direction, default):
    for root in ("foot", "access"):
        for key in (f"{root}:{direction}", root):
            if condition_values(tags, key) & BLOCKED or tags.get(key) in BLOCKED:
                return False
            if tags.get(key) in ALLOWED:
                # A generic permission cannot supply a sidewalk or open a way reserved for another mode.
                return root == "foot" or default
    return default


def allows_walking(tags):
    road = tags.get("highway")
    if (road not in WALKABLE or tags.get("area") == "yes"
            or tags.get("motorroad") == "yes" or tags.get("construction") or tags.get("proposed")
            or tags.get("indoor") in INDOOR or tags.get("toll:foot") == "yes"
            or tags.get("footway") == "crossing" and tags.get("crossing") == "no"):
        return 0
    default = road not in NONPUBLIC_BY_DEFAULT and carriageway_access(tags, road)
    key = "oneway" if road == "steps" and tags.get("oneway:foot") is None else "oneway:foot"
    direction = tags.get(key)
    mask = direction_mask(direction)
    for restriction in condition_values(tags, key) | condition_values(tags, "oneway:foot"):
        mask &= direction_mask(restriction)
    conveying = tags.get("conveying")
    if conveying == "forward":
        mask &= 1
    elif conveying == "backward":
        mask &= 2
    elif conveying in {"yes", "reversible"} and direction not in FIXED_DIRECTIONS:
        return 0
    return ((mask & 1) if directional_access(tags, "forward", default) else 0) | (
        (mask & 2) if directional_access(tags, "backward", default) else 0)


def blocks_walk(tags):
    barrier = tags.get("barrier")
    if barrier in INACCESSIBLE_BARRIER or barrier and (
            tags.get("locked") == "yes" or "yes" in condition_values(tags, "locked")):
        return True
    for key in ("foot", "access"):
        if tags.get(key) in BLOCKED or condition_values(tags, key) & BLOCKED:
            return True
        if tags.get(key) in ALLOWED:
            return False
    return False
