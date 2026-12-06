"""Build and cache private offline map packages from bounded public data requests."""

import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from warpbuster_osm_manager.coverage import bounds_for_cell, cell_area_km2
from warpbuster_osm_manager.errors import OsmManagerError
from warpbuster_osm_manager.models import BoundingBox, CellId
from warpbuster_osm_manager.overpass import MAP_POINT_KINDS, OverpassClient

from .maps_catalog import MapCatalog, PackageUnavailable, read_pmtiles_metadata, verify_inventory

LOG = logging.getLogger(__name__)
CACHE_SECONDS = 25 * 60 * 60  # Covers a preparation's 24 hours plus allowed clock skew.
CACHE_BYTES = 512 * 1024 * 1024
PACKAGE_BYTES = 64 * 1024 * 1024
DEM_TILE_BYTES = 80 * 1024 * 1024  # Allow a full Float32 tile and its GeoTIFF overviews.
MAX_DEM_TILES = 8
BUILD_SECONDS = 120
MIN_ZOOM = 9
MAX_ZOOM = 15
CONTOUR_INTERVAL_M = 20
STYLE_VERSION = "topographic-5"
PROTOMAPS_INDEX = "https://build-metadata.protomaps.dev/builds.json"
PROTOMAPS_BUILDS = "https://build.protomaps.com"
MAPS_USER_AGENT = "warpbuster-maps/0.1 (+https://github.com/zloynemec/warpbuster)"
BUILD_INDEX_AGE_SECONDS = 10 * 60
BUILD_INDEX_TIMEOUT_SECONDS = 8
BUILD_INDEX_BYTES = 256 * 1024
BUILD_FILENAME = re.compile(r"[0-9]{8}\.pmtiles")
BUILD_VERSION = re.compile(r"4\.[0-9]+\.[0-9]+")
BUILD_HASH = re.compile(r"[0-9a-f]{64}")
OSM_REPLICATION_TIME = "planetiler:osm:osmosisreplicationtime"
MAP_POINTS_ORIGIN = "https://overpass.private.coffee/api/interpreter"
MAP_POINTS_TIMEOUT_SECONDS = 60
MAP_POINTS_RESPONSE_BYTES = 2 * 1024 * 1024
ELEVATION_METRES = re.compile(r"[+-]?[0-9]{1,6}(?:\.[0-9]{1,6})?")
GLYPH_RANGES = ("0-255", "256-511", "1024-1279", "8192-8447")
DEM_ORIGIN = "https://copernicus-dem-30m.s3.amazonaws.com"
ATTRIBUTION = (
    "© OpenStreetMap contributors (ODbL), Protomaps. "
    "Produced using Copernicus WorldDEM-30 © DLR e.V. 2010-2014 and "
    "© Airbus Defence and Space GmbH 2014-2018 provided under COPERNICUS "
    "by the European Union and ESA; all rights reserved."
)
ATTRIBUTION_NOTICE = (
    ATTRIBUTION
    + "\nhttps://www.openstreetmap.org/copyright\n"
    + "https://dataspace.copernicus.eu/explore-data/data-collections/"
    "copernicus-contributing-missions/collections-description/COP-DEM\n"
    "The organisations in charge of the Copernicus programme by law or by delegation "
    "do not incur any liability for any use of the Copernicus WorldDEM-30.\n"
)


class BuildError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BasemapBuild:
    url: str
    version: str | None = None
    checksum: str | None = None


@contextmanager
def _stage(name, *, timeout_seconds=None):
    started = time.monotonic()
    LOG.info("Maps stage=%s status=STARTED timeout_seconds=%s", name, timeout_seconds)
    try:
        yield
    except Exception as error:
        upstream = error.__cause__ or error
        upstream_code = upstream.code if isinstance(upstream, OsmManagerError) else None
        cause = upstream.__cause__ or upstream
        http_status = cause.code if isinstance(cause, urllib.error.HTTPError) else None
        exit_code = cause.returncode if isinstance(cause, subprocess.CalledProcessError) else None
        if isinstance(cause, urllib.error.URLError) and isinstance(cause.reason, Exception):
            cause = cause.reason
        LOG.warning(
            "Maps stage=%s status=FAILED duration_ms=%d code=%s upstream_code=%s "
            "reason=%s http_status=%s exit_code=%s",
            name,
            round((time.monotonic() - started) * 1000),
            error.code if isinstance(error, BuildError) else "MAP_PREPARATION_FAILED",
            upstream_code,
            type(cause).__name__,
            http_status,
            exit_code,
        )
        raise
    else:
        LOG.info(
            "Maps stage=%s status=OK duration_ms=%d",
            name,
            round((time.monotonic() - started) * 1000),
        )


def _bounds(cells, config):
    west_x, east_x = min(cell.x for cell in cells), max(cell.x for cell in cells)
    north_y, south_y = min(cell.y for cell in cells), max(cell.y for cell in cells)
    columns = east_x - west_x + 1
    if columns * (south_y - north_y + 1) > config.maximum_ensure_cells:
        raise BuildError("MAP_LIMIT_EXCEEDED")
    # Count the actual rectangle on the planner's grid before rounding its geographic edges.
    area = columns * sum(
        cell_area_km2(CellId(zoom=cells[0].zoom, x=west_x, y=y))
        for y in range(north_y, south_y + 1)
    )
    if area > config.maximum_requested_area_km2:
        raise BuildError("MAP_LIMIT_EXCEEDED")
    boxes = tuple(map(bounds_for_cell, cells))
    precision = 100_000
    return BoundingBox(
        math.floor(min(box.west for box in boxes) * precision) / precision,
        math.floor(min(box.south for box in boxes) * precision) / precision,
        math.ceil(max(box.east for box in boxes) * precision) / precision,
        math.ceil(max(box.north for box in boxes) * precision) / precision,
    )


def _dem_tiles(bounds):
    tiles = [
        f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}_00_{'E' if lon >= 0 else 'W'}{abs(lon):03d}_00"
        for lon in range(math.floor(bounds.west), math.ceil(bounds.east))
        for lat in range(math.floor(bounds.south), math.ceil(bounds.north))
    ]
    if len(tiles) > MAX_DEM_TILES:
        raise BuildError("MAP_LIMIT_EXCEEDED")
    return tiles


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BuildError("MAP_SOURCE_UNAVAILABLE")
    return remaining


def _latest_basemap(deadline):
    request = urllib.request.Request(
        PROTOMAPS_INDEX, headers={"Accept": "application/json", "User-Agent": MAPS_USER_AGENT}
    )
    try:
        with urllib.request.urlopen(
            request, timeout=min(BUILD_INDEX_TIMEOUT_SECONDS, _remaining(deadline))
        ) as response:
            raw = response.read(BUILD_INDEX_BYTES + 1)
        if len(raw) > BUILD_INDEX_BYTES:
            raise ValueError("Protomaps build index exceeds byte limit")
        entries = json.loads(raw)
        if not isinstance(entries, list):
            raise ValueError("Protomaps build index must be a list")
        latest = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            key, version, checksum = (entry.get(field) for field in ("key", "version", "b3sum"))
            if not all(isinstance(value, str) for value in (key, version, checksum)) or not (
                BUILD_FILENAME.fullmatch(key)
                and BUILD_VERSION.fullmatch(version)
                and BUILD_HASH.fullmatch(checksum)
            ):
                continue
            try:
                date.fromisoformat(key[:8])
            except ValueError:
                continue
            if latest is None or key > latest[0]:
                latest = (key, version, checksum)
        if latest is None:
            raise ValueError("No compatible global Protomaps build in the index")
    except (OSError, ValueError) as error:
        raise BuildError("MAP_SOURCE_UNAVAILABLE") from error
    key, version, checksum = latest
    return BasemapBuild(f"{PROTOMAPS_BUILDS}/{key}", version, checksum)


def _osm_timestamp(metadata):
    value = metadata.get(OSM_REPLICATION_TIME)
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    return timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _download_dem(tile, path, deadline):
    name = f"Copernicus_DSM_COG_10_{tile}_DEM"
    url = f"{DEM_ORIGIN}/{name}/{name}.tif"
    try:
        with (
            urllib.request.urlopen(url, timeout=min(15, _remaining(deadline))) as response,
            path.open("wb") as file,
        ):
            size = 0
            while chunk := response.read(64 * 1024):
                _remaining(deadline)
                size += len(chunk)
                if size > DEM_TILE_BYTES:
                    LOG.warning(
                        "Maps stage=copernicus_download status=LIMIT_EXCEEDED "
                        "size_bytes=%d limit_bytes=%d",
                        size,
                        DEM_TILE_BYTES,
                    )
                    raise BuildError("MAP_LIMIT_EXCEEDED")
                file.write(chunk)
    except urllib.error.HTTPError as error:
        raise BuildError(
            "MAP_NO_COVERAGE" if error.code == 404 else "MAP_SOURCE_UNAVAILABLE"
        ) from error
    except OSError as error:
        raise BuildError("MAP_SOURCE_UNAVAILABLE") from error


def _write_feature(stream, kind, coordinates, properties):
    stream.write(
        json.dumps(
            {
                "type": "Feature",
                "geometry": {"type": kind, "coordinates": coordinates},
                "properties": properties,
            },
            separators=(",", ":"),
            allow_nan=False,
        )
        + "\n"
    )


def _write_map_points(source, bounds, summits, trail_points):
    for element in ElementTree.parse(source).getroot():
        if element.tag not in {"node", "way", "relation"}:
            continue
        tags = {
            tag.attrib["k"]: tag.attrib["v"]
            for tag in element.findall("tag")
            if "k" in tag.attrib and "v" in tag.attrib
        }
        kind = next(
            (kind for (key, value), kind in MAP_POINT_KINDS.items() if tags.get(key) == value),
            None,
        )
        if kind is None or (kind == "peak" and element.tag != "node"):
            continue
        point = element if element.tag == "node" else element.find("center")
        if point is None:
            continue
        try:
            lon, lat = float(point.attrib["lon"]), float(point.attrib["lat"])
        except (KeyError, ValueError):
            continue
        if not (bounds.west <= lon <= bounds.east and bounds.south <= lat <= bounds.north):
            continue
        props = {key: tags[key] for key in ("name", "name:ru") if tags.get(key)}
        ele = tags.get("ele", "").strip()
        if kind in {"peak", "pass"} and ELEVATION_METRES.fullmatch(ele):
            props["ele"] = ele
        if kind == "peak":
            _write_feature(summits, "Point", [lon, lat], props)
        else:
            _write_feature(trail_points, "Point", [lon, lat], {"kind": kind, **props})


def _contour_lines(source_path, bounds, stream, deadline):
    import contourpy
    import numpy as np
    import rasterio
    from rasterio.windows import Window

    with rasterio.open(source_path) as source:
        if source.crs is None or source.crs.to_epsg() != 4326:
            raise BuildError("MAP_PREPARATION_FAILED")
        margin = 0.001
        window = (
            source.window(
                max(source.bounds.left, bounds.west - margin),
                max(source.bounds.bottom, bounds.south - margin),
                min(source.bounds.right, bounds.east + margin),
                min(source.bounds.top, bounds.north + margin),
            )
            .round_offsets()
            .round_lengths()
        )
        window = window.intersection(Window(0, 0, source.width, source.height))
        # Two-pixel spacing reduces short, visually noisy contours.
        heights = source.read(1, window=window, masked=True)[::2, ::2]
        if min(heights.shape) < 2 or not heights.count():
            return
        transform = source.window_transform(window)
        x = transform.c + (np.arange(heights.shape[1]) * 2 + 0.5) * transform.a
        y = transform.f + (np.arange(heights.shape[0]) * 2 + 0.5) * transform.e
        contours = contourpy.contour_generator(x=x, y=y, z=heights)
        first = math.ceil(float(heights.min()) / CONTOUR_INTERVAL_M) * CONTOUR_INTERVAL_M
        for height in range(first, math.ceil(float(heights.max())), CONTOUR_INTERVAL_M):
            _remaining(deadline)
            for line in contours.lines(height):
                if len(line) >= 2:
                    _write_feature(stream, "LineString", line.tolist(), {"ele": height})


def _run(command, deadline, *, source=False):
    try:
        subprocess.run(
            command,
            check=True,
            timeout=_remaining(deadline),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError as error:
        raise BuildError("MAP_PACKAGE_UNAVAILABLE") from error
    except subprocess.TimeoutExpired as error:
        raise BuildError("MAP_SOURCE_UNAVAILABLE") from error
    except subprocess.CalledProcessError as error:
        raise BuildError("MAP_SOURCE_UNAVAILABLE" if source else "MAP_PREPARATION_FAILED") from error


class MapGenerator:
    def __init__(self, config, private_directory):
        self.config = config
        self.private_directory = private_directory
        self.cache = MapCatalog(private_directory / "generated")
        self.last_pruned = 0.0
        self.basemap_build = None
        self.basemap_checked_at = 0.0

    def _basemap(self, deadline):
        if self.config.maps_basemap_url is not None:
            return BasemapBuild(self.config.maps_basemap_url)
        if (
            self.basemap_build is None
            or time.monotonic() - self.basemap_checked_at >= BUILD_INDEX_AGE_SECONDS
        ):
            with _stage("protomaps_index", timeout_seconds=BUILD_INDEX_TIMEOUT_SECONDS):
                self.basemap_build = _latest_basemap(deadline)
                self.basemap_checked_at = time.monotonic()
        return self.basemap_build

    def prune(self, *, force=False):
        now = time.time()
        if not force and now - self.last_pruned < 60:
            return
        self.last_pruned = now
        kept = set()
        for manifest in self.cache.directory.glob("*.json"):
            if manifest.stat().st_mtime < now - CACHE_SECONDS:
                manifest.unlink()
                continue
            try:
                kept.add(json.loads(manifest.read_text())["sha256"])
            except ValueError, KeyError, TypeError:
                LOG.warning("Maps state=cache_invalid code=MAP_PACKAGE_UNAVAILABLE")
                manifest.unlink()
        for archive in self.cache.directory.glob("*.zip"):
            if archive.stem not in kept:
                archive.unlink()
                self.cache.verified.pop(archive.stem, None)

    def prepare(self, cells, coverage_config):
        deadline = time.monotonic() + BUILD_SECONDS
        bounds = _bounds(cells, coverage_config)
        tiles = _dem_tiles(bounds)
        source = self._basemap(deadline)
        points_origin = (
            self.config.maps_overpass_url or self.config.osm_overpass_url or MAP_POINTS_ORIGIN
        )
        bbox = [bounds.west, bounds.south, bounds.east, bounds.north]
        style_path = self.config.static_dir / "assets" / "maps" / "topographic.style.json"
        style = style_path.read_bytes()
        sprites = {
            name: style_path.with_name(name).read_bytes()
            for name in ("summit.json", "summit.png", "summit@2x.json", "summit@2x.png")
        }
        key = hashlib.sha256(
            json.dumps(
                [
                    source.url,
                    source.version,
                    source.checksum,
                    bbox,
                    STYLE_VERSION,
                    hashlib.sha256(style).hexdigest(),
                    [hashlib.sha256(sprite).hexdigest() for sprite in sprites.values()],
                    DEM_ORIGIN,
                    points_origin,
                    MIN_ZOOM,
                    MAX_ZOOM,
                    CONTOUR_INTERVAL_M,
                ]
            ).encode()
        ).hexdigest()
        self.cache.directory.mkdir(mode=0o700, exist_ok=True)
        self.prune(force=True)
        manifest = self.cache.directory / f"{key}.json"
        if manifest.is_file():
            info = json.loads(manifest.read_text())
            try:
                self.cache.archive(info["sha256"], size=info["sizeBytes"])
            except PackageUnavailable:
                manifest.unlink()
            else:
                manifest.touch()
                LOG.info("Maps stage=cache status=HIT size_bytes=%d", info["sizeBytes"])
                return info
        LOG.info("Maps stage=cache status=MISS")
        if not shutil.which("pmtiles") or not shutil.which("tippecanoe"):
            LOG.warning("Maps stage=toolchain status=FAILED code=MAP_PACKAGE_UNAVAILABLE")
            raise BuildError("MAP_PACKAGE_UNAVAILABLE")
        with TemporaryDirectory(prefix="map-build-", dir=self.private_directory) as work:
            directory = Path(work)
            basemap = directory / "map.pmtiles"
            contours = directory / "contours.pmtiles"
            with _stage("protomaps_extract"):
                _run(
                    [
                        "pmtiles",
                        "extract",
                        source.url,
                        str(basemap),
                        "--bbox=" + ",".join(map(str, bbox)),
                        f"--minzoom={MIN_ZOOM}",
                        f"--maxzoom={MAX_ZOOM}",
                    ],
                    deadline,
                    source=True,
                )
                basemap_size = basemap.stat().st_size
                if basemap_size > PACKAGE_BYTES:
                    raise BuildError("MAP_LIMIT_EXCEEDED")
                with basemap.open("rb") as stream:
                    basemap_metadata = read_pmtiles_metadata(stream, basemap_size, bounds)
                version = basemap_metadata.get("version")
                if not isinstance(version, str):
                    version = None
                osm_timestamp = _osm_timestamp(basemap_metadata)
                if source.version is not None and (source.version != version or not osm_timestamp):
                    raise BuildError("MAP_SOURCE_UNAVAILABLE")
            point_config = replace(
                coverage_config,
                overpass_url=points_origin,
                maximum_download_bytes=MAP_POINTS_RESPONSE_BYTES,
                maximum_retry_count=0,
                network_timeout_seconds=min(MAP_POINTS_TIMEOUT_SECONDS, _remaining(deadline)),
            )
            points_xml = directory / "map-points.osm"
            with _stage(
                "overpass_map_points", timeout_seconds=point_config.network_timeout_seconds
            ):
                try:
                    OverpassClient(point_config).fetch_map_points(bounds, points_xml)
                except OsmManagerError as error:
                    raise BuildError("MAP_SOURCE_UNAVAILABLE") from error
            peaks = directory / "peaks.geojsonl"
            trail_points = directory / "trail-points.geojsonl"
            with (
                _stage("encode_map_points"),
                peaks.open("w") as summits,
                trail_points.open("w") as points,
            ):
                _write_map_points(points_xml, bounds, summits, points)

            features = directory / "contours.geojsonl"
            with features.open("w") as stream:
                # A non-rendered point feature also records the extent on flat terrain.
                _write_feature(
                    stream,
                    "MultiPoint",
                    [
                        [bounds.west - 0.00001, bounds.south - 0.00001],
                        [bounds.east + 0.00001, bounds.north + 0.00001],
                    ],
                    {},
                )
                for tile in tiles:
                    terrain = directory / "terrain.tif"
                    with _stage("copernicus_download"):
                        _download_dem(tile, terrain, deadline)
                    with _stage("generate_contours"):
                        _contour_lines(terrain, bounds, stream, deadline)
            layers = ["-L", f"contours:{features}"]
            empty_layers = set()
            for source_layer, layer_id, path in (
                ("peaks", "summits", peaks),
                ("trail_points", "trail-points", trail_points),
            ):
                if path.stat().st_size:
                    layers.extend(("-L", f"{source_layer}:{path}"))
                else:
                    empty_layers.add(layer_id)
            if empty_layers:
                empty_style = json.loads(style)
                empty_style["layers"] = [
                    layer for layer in empty_style["layers"] if layer["id"] not in empty_layers
                ]
                style = json.dumps(empty_style).encode()
            with _stage("tippecanoe_encode"):
                _run(
                    [
                        "tippecanoe",
                        "-o",
                        str(contours),
                        "-Z",
                        str(MIN_ZOOM),
                        "-z",
                        str(MAX_ZOOM),
                        "--drop-rate=1",
                        "--drop-densest-as-needed",
                        *layers,
                    ],
                    deadline,
                )
            with _stage("verify_basemap"):
                _run(["pmtiles", "verify", str(basemap)], deadline)
            with _stage("verify_terrain"):
                _run(["pmtiles", "verify", str(contours)], deadline)
            bundle = directory / "map.zip"
            with _stage("package_zip"), zipfile.ZipFile(bundle, "w") as archive:
                archive.write(basemap, "map.pmtiles")
                archive.write(contours, "contours.pmtiles")
                archive.writestr("style.json", style)
                archive.writestr(
                    "metadata.json",
                    json.dumps(
                        {"basemapVersion": version, "osmDataTimestamp": osm_timestamp},
                        indent=2,
                    ) + "\n",
                )
                archive.writestr("ATTRIBUTION.txt", ATTRIBUTION_NOTICE)
                for name, sprite in sprites.items():
                    archive.writestr(name, sprite)
                for name in (*[f"{block}.pbf" for block in GLYPH_RANGES], "OFL.txt"):
                    glyph = f"glyphs/Noto Sans Regular/{name}"
                    archive.write(style_path.parent / glyph, glyph)
            with _stage("validate_zip"):
                size = bundle.stat().st_size
                used = sum(path.stat().st_size for path in self.cache.directory.glob("*.zip"))
                if size > PACKAGE_BYTES or used + size > CACHE_BYTES:
                    raise BuildError("MAP_LIMIT_EXCEEDED")
                verify_inventory(bundle, bounds, "contours", list(GLYPH_RANGES))
                with bundle.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
            info = {
                "_generated": True,
                "contentType": "application/zip",
                "sizeBytes": size,
                "sha256": digest,
                "packageVersion": 1,
                "styleVersion": STYLE_VERSION,
                "dataVersion": "protomaps-v4+osm-map-points+copernicus-glo30-" + digest[:12],
                "attribution": ATTRIBUTION,
                "coverage": {
                    "kind": "CORRIDOR",
                    "bbox": bbox,
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [bounds.west, bounds.south],
                                [bounds.east, bounds.south],
                                [bounds.east, bounds.north],
                                [bounds.west, bounds.north],
                                [bounds.west, bounds.south],
                            ]
                        ],
                    },
                },
            }
            with _stage("publish_zip"):
                bundle.replace(self.cache.directory / f"{digest}.zip")
                staged_manifest = directory / "cache.json"
                staged_manifest.write_text(json.dumps(info))
                staged_manifest.replace(manifest)
            return info
