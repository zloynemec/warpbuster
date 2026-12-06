"""Validate and select prebuilt, content-addressed offline region packages."""

import gzip
import hashlib
import io
import json
import logging
import re
import stat
import struct
import zipfile
import zlib

from warpbuster_osm_manager.coverage import WEB_MERCATOR_MAX_LATITUDE, bounds_for_cell
from warpbuster_osm_manager.models import BoundingBox

LOG = logging.getLogger(__name__)
SHA256 = re.compile(r"[0-9a-f]{64}")
REGION_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
JSON_LIMIT = 2 * 1024 * 1024
PMTILES_BOUNDS_SCALE = 10_000_000


class PackageUnavailable(Exception):
    """The catalog or a published package cannot be used."""


def contains(outer, inner):
    return (
        outer.west <= inner.west <= inner.east <= outer.east
        and outer.south <= inner.south <= inner.north <= outer.north
    )


def _json(stream):
    raw = stream.read(JSON_LIMIT + 1)
    if len(raw) > JSON_LIMIT:
        raise ValueError("JSON exceeds the package metadata budget")
    return json.loads(raw)


def _local_path(name):
    if (
        not isinstance(name, str)
        or not name
        or re.search(r"[:%?#\\\x00-\x1f]", name)
        or any(part in {"", ".", ".."} for part in name.split("/"))
    ):
        raise ValueError("package paths must be relative")
    return name


def _pmtiles_layers(archive, name, bounds):
    # PMTiles v3 header and its vector layer inventory.
    info = archive.getinfo(name)
    with archive.open(info) as stream:
        header = stream.read(127)
        if len(header) != 127 or header[:8] != b"PMTiles\x03" or header[99] != 1:
            raise ValueError("a PMTiles v3 MVT archive is required")
        root, root_size, meta, meta_size, leaf, leaf_size, tile, tile_size = struct.unpack_from(
            "<8Q", header, 8
        )
        if (
            not root_size
            or root + root_size > 16_384
            or not meta_size
            or not tile_size
            or any(
                start < 127 or start + size > info.file_size
                for start, size in (
                    (root, root_size),
                    (meta, meta_size),
                    (leaf, leaf_size),
                    (tile, tile_size),
                )
                if size
            )
            or meta_size > JSON_LIMIT
            or header[97] not in {1, 2}
        ):
            raise ValueError("invalid PMTiles sections")
        west, south, east, north = struct.unpack_from("<4i", header, 102)
        if west > east or south > north:
            raise ValueError("invalid PMTiles bounds")
        # A writer can truncate a bounding coordinate when encoding degrees as integers.
        archive_bounds = BoundingBox(
            (west - 1) / PMTILES_BOUNDS_SCALE,
            (south - 1) / PMTILES_BOUNDS_SCALE,
            (east + 1) / PMTILES_BOUNDS_SCALE,
            (north + 1) / PMTILES_BOUNDS_SCALE,
        )
        if not contains(archive_bounds, bounds):
            raise ValueError("catalog bounds exceed the PMTiles extent")
        stream.seek(meta)
        metadata = io.BytesIO(stream.read(meta_size))
        if header[97] == 2:
            with gzip.GzipFile(fileobj=metadata) as decoded:
                data = _json(decoded)
        else:
            data = _json(metadata)
    return {layer["id"] for layer in data["vector_layers"]}


def verify_inventory(path, bounds, contour_layer, glyph_ranges):
    with zipfile.ZipFile(path) as archive:
        files = set()
        inventory = set()
        for member in archive.infolist():
            name = _local_path(member.filename.rstrip("/"))
            if (
                name in inventory
                or stat.S_ISLNK(member.external_attr >> 16)
                or member.flag_bits & 1
            ):
                raise ValueError("unsafe ZIP entry")
            inventory.add(name)
            if not member.is_dir() and member.file_size:
                files.add(name)
        with archive.open("style.json") as stream:
            style = _json(stream)
        if type(style["version"]) is not int or style["version"] != 8 or style.get("imports"):
            raise ValueError("a self-contained MapLibre style v8 is required")
        sources = {}
        datasets = {}
        for source_id, source in style["sources"].items():
            url = source.get("url", "")
            if source["type"] != "vector" or not url.startswith("pmtiles://") or "tiles" in source:
                raise ValueError("map sources must be local vector PMTiles")
            name = _local_path(url.removeprefix("pmtiles://"))
            if name not in files:
                raise ValueError("missing PMTiles resource")
            if name not in datasets:
                datasets[name] = _pmtiles_layers(archive, name, bounds)
            sources[source_id] = datasets[name]
        if "map.pmtiles" not in datasets:
            raise ValueError("style must reference map.pmtiles")

        contours = False
        fonts = set()
        uses_sprites = False
        for layer in style["layers"]:
            if "source" in layer and layer.get("source-layer") not in sources[layer["source"]]:
                raise ValueError("style references an unknown vector layer")
            if layer["type"] == "line" and layer.get("source-layer") == contour_layer:
                contours = True
            layout = layer.get("layout", {})
            uses_sprites |= "icon-image" in layout or any(
                key.endswith("-pattern") for key in layer.get("paint", {})
            )
            if "text-field" in layout:
                stack = layout.get("text-font")
                if (
                    not isinstance(stack, list)
                    or not stack
                    or any(not isinstance(font, str) or not font or "/" in font for font in stack)
                ):
                    raise ValueError("labels need an explicit font stack")
                fonts.add(",".join(stack))
        if not contours:
            raise ValueError("style must draw the declared contour layer")

        if fonts or "glyphs" in style:
            template = _local_path(style["glyphs"])
            if (
                "{fontstack}" not in template
                or "{range}" not in template
                or not isinstance(glyph_ranges, list)
                or "0-255" not in glyph_ranges
            ):
                raise ValueError("invalid glyph inventory")
            for block in glyph_ranges:
                left, right = map(int, block.split("-"))
                if left < 0 or left % 256 or right != left + 255:
                    raise ValueError("invalid glyph range")
                for font in fonts:
                    glyph = template.replace("{fontstack}", font).replace("{range}", block)
                    if glyph not in files:
                        raise ValueError("missing offline glyph")
        sprites = style.get("sprite", [])
        if isinstance(sprites, str):
            sprites = [{"url": sprites}]
        if uses_sprites and not sprites:
            raise ValueError("style requires an offline sprite")
        for sprite in sprites:
            base = _local_path(sprite["url"])
            if any(
                base + suffix not in files for suffix in (".json", ".png", "@2x.json", "@2x.png")
            ):
                raise ValueError("missing offline sprite")
        if archive.testzip() is not None:
            raise ValueError("ZIP checksum validation failed")


class MapCatalog:
    def __init__(self, directory):
        self.directory = directory
        self.verified = {}
        try:
            self.entries = self._load()
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            EOFError,
            RuntimeError,
            zipfile.BadZipFile,
            zlib.error,
            PackageUnavailable,
        ):
            LOG.warning("Maps state=catalog_unavailable code=SERVICE_UNAVAILABLE")
            self.entries = None

    def _load(self):
        manifest = self.directory / "catalog.json"
        if not manifest.exists():
            return []
        with manifest.open("rb") as stream:
            entries = _json(stream)["regions"]
        regions = []
        ids = set()
        for entry in entries:
            uid = entry["id"]
            digest = entry["sha256"]
            names = ("name", "styleVersion", "dataVersion", "attribution", "contourLayer")
            if (
                not REGION_ID.fullmatch(uid)
                or uid in ids
                or not SHA256.fullmatch(digest)
                or type(entry["packageVersion"]) is not int
                or entry["packageVersion"] != 1
                or any(
                    not isinstance(entry[name], str) or not entry[name].strip() for name in names
                )
            ):
                raise ValueError("invalid region manifest")
            values = entry["bbox"]
            if not isinstance(values, list) or any(
                type(value) not in {int, float} for value in values
            ):
                raise ValueError("invalid region bounds")
            west, south, east, north = values
            if not (
                -180 <= west < east <= 180
                and -WEB_MERCATOR_MAX_LATITUDE <= south < north <= WEB_MERCATOR_MAX_LATITUDE
            ):
                raise ValueError("invalid region bounds")
            bounds = BoundingBox(west, south, east, north)
            path, info = self.archive(digest)
            verify_inventory(path, bounds, entry["contourLayer"], entry.get("glyphRanges"))
            ids.add(uid)
            regions.append(
                (
                    bounds,
                    {
                        "id": uid,
                        "name": entry["name"],
                        "contentType": "application/zip",
                        "sizeBytes": info.st_size,
                        "sha256": digest,
                        **{
                            name: entry[name]
                            for name in (
                                "packageVersion",
                                "styleVersion",
                                "dataVersion",
                                "attribution",
                            )
                        },
                        "coverage": {"kind": "REGION", "bbox": [west, south, east, north]},
                    },
                )
            )
        return regions

    def archive(self, digest, *, size=None):
        path = self.directory / f"{digest}.zip"
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or (size is not None and size != info.st_size):
                raise PackageUnavailable
            signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if self.verified.get(digest) != signature:
                with path.open("rb") as file:
                    if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                        raise PackageUnavailable
                self.verified[digest] = signature
        except OSError:
            raise PackageUnavailable from None
        return path, info

    def select(self, cells):
        if self.entries is None:
            raise PackageUnavailable
        bounds = tuple(map(bounds_for_cell, cells))
        missing_package = False
        for region, entry in self.entries:
            if all(contains(region, cell) for cell in bounds):
                try:
                    self.archive(entry["sha256"], size=entry["sizeBytes"])
                except PackageUnavailable:
                    missing_package = True
                    continue
                return {key: value for key, value in entry.items() if key not in {"id", "name"}}
        if missing_package:
            raise PackageUnavailable
        return None
