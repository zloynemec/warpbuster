"""Extract searchable names from pinned OpenStreetMap features."""

import unicodedata
from collections import defaultdict

import osmium
from shapely import from_wkb
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point
from warpbuster_osm_manager.overpass import MAP_POINT_KINDS

FEATURE_VALUES = {
    "place": (
        "city",
        "town",
        "village",
        "hamlet",
        "isolated_dwelling",
        "locality",
        "farm",
        "suburb",
        "quarter",
        "neighbourhood",
        "square",
    ),
    "natural": ("water", "wetland", "bay", "strait"),
    "landuse": ("reservoir", "basin"),
    "waterway": ("river", "stream", "canal", "ditch", "drain", "riverbank"),
    "highway": ("path", "footway", "track", "bridleway", "steps", "pedestrian"),
    "tourism": ("alpine_hut", "wilderness_hut"),
}
FEATURE_TAGS = (
    *MAP_POINT_KINDS,
    *((key, value) for key, values in FEATURE_VALUES.items() for value in values),
)
TRAIL_ROUTES = {"hiking", "foot", "walking", "horse"}
VARIANT_KEYS = {"alt_name", "loc_name", "official_name"}


def _names(tags):
    russian = tags.get("name:ru", "").strip()
    if russian:
        yield russian
    name = tags.get("name", "").strip()
    if name and any(unicodedata.name(char, "").startswith("CYRILLIC ") for char in name):
        yield name
    for key in ("alt_name", "loc_name", "official_name"):
        for selected in (f"{key}:ru", key):
            yield from _variants(tags.get(selected, ""))
    for tag in tags:
        root, separator, language = tag.k.partition(":")
        if root in VARIANT_KEYS and separator and language != "ru":
            yield from _variants(tag.v)


def _variants(value):
    for variant in value.split(";"):
        if variant := variant.strip():
            yield variant


def _area_way(tags):
    explicit = tags.get("area")
    if explicit in {"yes", "no"}:
        return explicit == "yes"
    return (
        tags.get("natural") in FEATURE_VALUES["natural"]
        or tags.get("landuse") in FEATURE_VALUES["landuse"]
        or tags.get("waterway") == "riverbank"
        or tags.get("place") in FEATURE_VALUES["place"]
        or tags.get("tourism") in {"alpine_hut", "wilderness_hut", "camp_site"}
        or tags.get("amenity") == "shelter"
    )


def _way_geometry(way):
    if len(way.nodes) >= 2 and all(node.location.valid() for node in way.nodes):
        return LineString([(node.lon, node.lat) for node in way.nodes])
    return None


def _features(path, coverage):
    factory = osmium.geom.WKBFactory()
    candidates = osmium.filter.TagFilter(*FEATURE_TAGS)
    for obj in osmium.FileProcessor(path).with_areas(candidates).with_filter(candidates):
        names = tuple(_names(obj.tags))
        if not names:
            continue
        if obj.is_node():
            if obj.location.valid() and coverage.covers(Point(obj.lon, obj.lat)):
                yield from names
            continue
        if obj.is_way():
            if obj.nodes.is_closed() and _area_way(obj.tags):
                continue
            geometry = _way_geometry(obj)
        elif obj.is_area() and (not obj.from_way() or _area_way(obj.tags)):
            try:
                geometry = from_wkb(factory.create_multipolygon(obj))
            except osmium.InvalidLocationError, RuntimeError, GEOSException:
                continue
        else:
            continue
        if (
            geometry is not None
            and geometry.is_valid
            and coverage.relate_pattern(geometry, "T********")
        ):
            yield from names


def _named_routes(path, coverage):
    # Route and waterway relations inherit their geometry from member ways.
    by_way = defaultdict(list)
    parents = defaultdict(list)
    labels = {}
    types = osmium.filter.TagFilter(("type", "route"), ("type", "waterway"))
    relations = osmium.FileProcessor(path, osmium.osm.RELATION).with_filter(types)
    for relation in relations:
        if relation.tags.get("type") == "route" and relation.tags.get("route") not in TRAIL_ROUTES:
            continue
        names = tuple(_names(relation.tags))
        if names:
            labels[relation.id] = names
        for member in relation.members:
            if member.type == "w":
                by_way[member.ref].append(relation.id)
            elif member.type == "r":
                parents[member.ref].append(relation.id)
    if by_way and labels:
        ways = (
            osmium.FileProcessor(path)
            .with_locations()
            .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
            .with_filter(osmium.filter.IdFilter(by_way))
        )
        found = set()
        for way in ways:
            geometry = _way_geometry(way)
            if (
                geometry is not None
                and geometry.is_valid
                and coverage.relate_pattern(geometry, "T********")
            ):
                found.update(by_way[way.id])
        pending = list(found)
        while pending:
            for parent_id in parents.get(pending.pop(), ()):
                if parent_id not in found:
                    found.add(parent_id)
                    pending.append(parent_id)
        for relation_id in sorted(found):
            yield from labels.get(relation_id, ())


def extract_region_names(path, coverage):
    """Yield original names for points covered or shapes meeting the region interior."""
    yield from _features(path, coverage)
    yield from _named_routes(path, coverage)
