"""Build regional and private offline map packages with the same renderer."""

import fcntl
import hashlib
import json
import logging
import math
import os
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
from threading import Event, Thread
from xml.etree import ElementTree

from shapely.errors import GEOSException
from shapely.geometry import shape
from warpbuster_osm_manager.coverage import (
    ParsedGeometry,
    bounds_for_cell,
    cell_area_km2,
    cell_for_point,
    plan_from_geometry,
)
from warpbuster_osm_manager.errors import OsmManagerError, RequestLimitError
from warpbuster_osm_manager.models import BoundingBox, CellId, GeoPoint
from warpbuster_osm_manager.overpass import MAP_POINT_KINDS, OverpassClient

from .maps_catalog import (
    SHA256,
    MapArchives,
    PackageUnavailable,
    _json,
    contains,
    read_pmtiles_metadata,
    verify_inventory,
)
from .maps_store import active_archive_hashes

LOG = logging.getLogger(__name__)
CACHE_SECONDS = 25 * 60 * 60  # Covers a preparation's 24 hours plus allowed clock skew.
CACHE_BYTES = 512 * 1024 * 1024
DEM_TILE_BYTES = 80 * 1024 * 1024  # Allow a full Float32 tile and its GeoTIFF overviews.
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
    etag: str | None = None


@dataclass(frozen=True)
class BuildProfile:
    zip_bytes: int
    unpacked_bytes: int
    dem_tiles: int
    seconds: int


CORRIDOR_PROFILE = BuildProfile(64 << 20, 128 << 20, 8, 120)
REGION_PROFILE = BuildProfile(512 << 20, 1 << 30, 64, 30 * 60)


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


def _dem_tiles(bounds, limit, region=None):
    if region is not None:
        from shapely.geometry import box

    tiles = [
        f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}_00_{'E' if lon >= 0 else 'W'}{abs(lon):03d}_00"
        for lon in range(math.floor(bounds.west), math.ceil(bounds.east))
        for lat in range(math.floor(bounds.south), math.ceil(bounds.north))
        if region is None or region.intersection(box(lon, lat, lon + 1, lat + 1)).area > 0
    ]
    if len(tiles) > limit:
        raise BuildError("MAP_LIMIT_EXCEEDED")
    return tiles


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BuildError("MAP_LIMIT_EXCEEDED")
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


def _download_dem(tile, path, deadline, *, etag=None):
    name = f"Copernicus_DSM_COG_10_{tile}_DEM"
    url = f"{DEM_ORIGIN}/{name}/{name}.tif"
    request = (
        urllib.request.Request(url, headers={"If-Match": etag, "User-Agent": MAPS_USER_AGENT})
        if etag
        else url
    )
    try:
        with (
            urllib.request.urlopen(request, timeout=min(15, _remaining(deadline))) as response,
            path.open("wb") as file,
        ):
            size = 0
            if etag is not None and response.headers.get("ETag") != etag:
                raise BuildError("MAP_SOURCE_UNAVAILABLE")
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


def _emit_map_point(tags, kind, lon, lat, summits, trail_points):
    props = {key: tags[key] for key in ("name", "name:ru") if tags.get(key)}
    ele = tags.get("ele", "").strip()
    if kind in {"peak", "pass"} and ELEVATION_METRES.fullmatch(ele):
        props["ele"] = ele
    if kind == "peak":
        _write_feature(summits, "Point", [lon, lat], props)
    else:
        _write_feature(trail_points, "Point", [lon, lat], {"kind": kind, **props})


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
        except KeyError, ValueError:
            continue
        if not (bounds.west <= lon <= bounds.east and bounds.south <= lat <= bounds.north):
            continue
        _emit_map_point(tags, kind, lon, lat, summits, trail_points)


def _fetch_map_points(config, bounds, directory, deadline):
    point_config = replace(
        config,
        maximum_download_bytes=MAP_POINTS_RESPONSE_BYTES,
        maximum_retry_count=0,
        network_timeout_seconds=min(MAP_POINTS_TIMEOUT_SECONDS, _remaining(deadline)),
    )
    points_xml = directory / "map-points.osm"
    with _stage("overpass_map_points", timeout_seconds=point_config.network_timeout_seconds):
        try:
            OverpassClient(point_config).fetch_map_points(bounds, points_xml)
        except OsmManagerError as error:
            raise BuildError("MAP_SOURCE_UNAVAILABLE") from error
    return points_xml


def _write_pinned_map_points(path, region, summits, trail_points, deadline):
    import osmium
    from shapely import from_wkb
    from shapely.geometry import LineString, Point

    factory = osmium.geom.WKBFactory()
    features = (
        osmium.FileProcessor(path)
        .with_locations()
        .with_areas()
        .with_filter(osmium.filter.TagFilter(*MAP_POINT_KINDS))
    )
    for obj in features:
        _remaining(deadline)
        kind = next(
            kind for (key, value), kind in MAP_POINT_KINDS.items() if obj.tags.get(key) == value
        )
        if obj.is_node():
            geometry = Point(obj.lon, obj.lat)
        elif kind == "peak":
            continue
        elif obj.is_way():
            if len(obj.nodes) < 2 or any(not node.location.valid() for node in obj.nodes):
                continue
            geometry = LineString([(node.lon, node.lat) for node in obj.nodes])
        elif obj.is_area() and not obj.from_way():
            geometry = from_wkb(factory.create_multipolygon(obj))
            if not geometry.is_valid:
                continue
        else:
            continue
        if not region.intersects(geometry):
            continue
        point = region.intersection(geometry).representative_point()
        _emit_map_point(obj.tags, kind, point.x, point.y, summits, trail_points)


@contextmanager
def _measure_work(directory):
    """Sample allocated disk blocks while the isolated regional build runs."""
    stopped = Event()
    peak = [0]

    def sample():
        allocated = 0
        for path in directory.rglob("*"):
            try:
                allocated += path.stat().st_blocks * 512
            except FileNotFoundError:
                continue
        peak[0] = max(allocated, peak[0])

    def monitor():
        while not stopped.wait(0.25):
            sample()

    thread = Thread(target=monitor)
    thread.start()
    try:
        yield peak
    finally:
        stopped.set()
        thread.join()
        sample()


def _contour_lines(source_path, bounds, stream, deadline, *, region=None):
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
        if region is not None:
            from shapely import get_parts
            from shapely.geometry import LineString, box

            clip = region.intersection(box(*source.bounds))
            if clip.is_empty:
                return
        first = math.ceil(float(heights.min()) / CONTOUR_INTERVAL_M) * CONTOUR_INTERVAL_M
        for height in range(first, math.ceil(float(heights.max())), CONTOUR_INTERVAL_M):
            _remaining(deadline)
            for line in contours.lines(height):
                if len(line) < 2:
                    continue
                if region is None:
                    _write_feature(stream, "LineString", line.tolist(), {"ele": height})
                else:
                    for part in get_parts(clip.intersection(LineString(line))):
                        if part.geom_type == "LineString" and not part.is_empty:
                            _write_feature(stream, "LineString", list(part.coords), {"ele": height})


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
        raise BuildError("MAP_LIMIT_EXCEEDED") from error
    except subprocess.CalledProcessError as error:
        raise BuildError(
            "MAP_SOURCE_UNAVAILABLE" if source else "MAP_PREPARATION_FAILED"
        ) from error


class MapGenerator:
    def __init__(self, config, private_directory):
        self.config = config
        self.private_directory = private_directory
        self.cache = MapArchives(private_directory / "generated")
        self.last_pruned = 0.0
        self.basemap_build = None
        self.basemap_checked_at = 0.0

    def _style(self):
        path = self.config.static_dir / "assets" / "maps" / "topographic.style.json"
        sprites = {
            name: path.with_name(name).read_bytes()
            for name in ("summit.json", "summit.png", "summit@2x.json", "summit@2x.png")
        }
        return path, path.read_bytes(), sprites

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
        kept = active_archive_hashes(self.private_directory, now, generated=True)
        for manifest in self.cache.directory.glob("*.json"):
            try:
                if manifest.stat().st_mtime >= now - CACHE_SECONDS:
                    with manifest.open("rb") as stream:
                        digest = _json(stream)["sha256"]
                    if not SHA256.fullmatch(digest):
                        raise ValueError("invalid digest")
                    kept.add(digest)
                    continue
            except FileNotFoundError:
                continue
            except ValueError, KeyError, TypeError:
                LOG.warning("Maps state=cache_invalid code=MAP_PACKAGE_UNAVAILABLE")
            manifest.unlink(missing_ok=True)
        for archive in self.cache.directory.glob("*.zip"):
            if archive.stem not in kept:
                try:
                    with self.cache._lock_archive(archive.stem, fcntl.LOCK_EX | fcntl.LOCK_NB):
                        archive.unlink(missing_ok=True)
                except BlockingIOError, FileNotFoundError, PackageUnavailable:
                    continue
                self.cache.verified.pop(archive.stem, None)
        self.last_pruned = now

    def _cached_corridor(self, required, key_for_bounds, exact_key):
        bounds = BoundingBox(*required.bounds)
        cutoff = time.time() - CACHE_SECONDS
        candidates = []
        for manifest in self.cache.directory.glob("*.json"):
            try:
                if manifest.stat().st_mtime < cutoff:
                    continue
                with manifest.open("rb") as stream:
                    info = _json(stream)
                coverage = info["coverage"]
                bbox = coverage["bbox"]
                if (
                    info["packageVersion"] != 1
                    or not info.get("_generated")
                    or coverage["kind"] != "CORRIDOR"
                    or manifest.stem != key_for_bounds(bbox)
                    or not SHA256.fullmatch(info["sha256"])
                    or type(info["sizeBytes"]) is not int
                    or not 0 < info["sizeBytes"] <= CORRIDOR_PROFILE.zip_bytes
                    or not contains(BoundingBox(*bbox), bounds)
                    or ("geometry" in coverage and not shape(coverage["geometry"]).covers(required))
                ):
                    continue
                candidates.append(
                    (manifest.stem != exact_key, info["sizeBytes"], info["sha256"], manifest, info)
                )
            except OSError, ValueError, KeyError, TypeError, GEOSException:
                continue
        for _, size, digest, manifest, info in sorted(candidates, key=lambda row: row[:4]):
            try:
                self.cache.archive(digest, size=size)
                os.utime(manifest)
            except OSError, PackageUnavailable:
                continue
            return info
        return None

    def prepare(self, line, coverage_config, required, *, buffer_m):
        deadline = time.monotonic() + CORRIDOR_PROFILE.seconds
        west, south, east, north = required.bounds
        bounds = None
        limit = None
        try:
            plan = plan_from_geometry(
                ParsedGeometry((line,)),
                coverage_config,
                source_kind="gpx",
                buffer_m=max(coverage_config.gpx_corridor_buffer_m, buffer_m),
            )
            zoom = coverage_config.cache_grid_zoom
            # The renderer uses the cell rectangle, which has to contain the metric buffer too.
            corners = tuple(
                cell_for_point(point, zoom)
                for point in (GeoPoint(west, north), GeoPoint(east, south))
            )
            bounds = _bounds((*plan.cells, *corners), coverage_config)
        except (RequestLimitError, BuildError) as error:
            limit = error
        self.cache.directory.mkdir(mode=0o700, exist_ok=True)
        self.prune(force=True)
        if limit is not None and not any(self.cache.directory.glob("*.json")):
            raise limit
        source = self._basemap(deadline)
        points_origin = (
            self.config.maps_overpass_url or self.config.osm_overpass_url or MAP_POINTS_ORIGIN
        )
        style_path, style, sprites = self._style()
        profile = [
            STYLE_VERSION,
            hashlib.sha256(style).hexdigest(),
            [hashlib.sha256(sprite).hexdigest() for sprite in sprites.values()],
            DEM_ORIGIN,
            points_origin,
            MIN_ZOOM,
            MAX_ZOOM,
            CONTOUR_INTERVAL_M,
        ]

        def key_for_bounds(bbox):
            # Preserve the existing key encoding so older manifests can prove their profile.
            key = [source.url, source.version, source.checksum, bbox, *profile]
            return hashlib.sha256(json.dumps(key).encode()).hexdigest()

        exact_key = (
            key_for_bounds([bounds.west, bounds.south, bounds.east, bounds.north])
            if bounds is not None
            else None
        )
        cached = self._cached_corridor(required, key_for_bounds, exact_key)
        if cached is not None:
            LOG.info("Maps stage=cache status=HIT size_bytes=%d", cached["sizeBytes"])
            return cached
        if limit is not None:
            raise limit
        manifest = self.cache.directory / f"{exact_key}.json"
        LOG.info("Maps stage=cache status=MISS")
        with TemporaryDirectory(prefix="map-build-", dir=self.private_directory) as work:
            directory = Path(work)
            bundle, info = self._build(
                directory,
                bounds,
                source,
                CORRIDOR_PROFILE,
                deadline,
                style_path,
                style,
                sprites,
                points_config=replace(coverage_config, overpass_url=points_origin),
            )
            _remaining(deadline)
            with _stage("store_corridor_zip"):
                digest = info["sha256"]
                destination = self.cache.directory / f"{digest}.zip"
                try:
                    self.cache.archive(digest, size=info["sizeBytes"])
                except PackageUnavailable:
                    used = sum(
                        path.lstat().st_size
                        for path in self.cache.directory.glob("*.zip")
                        if path != destination
                    )
                    if used + info["sizeBytes"] > CACHE_BYTES:
                        raise BuildError("MAP_LIMIT_EXCEEDED") from None
                    bundle.replace(destination)
                staged_manifest = directory / "cache.json"
                staged_manifest.write_text(json.dumps(info))
                staged_manifest.replace(manifest)
            return info

    def build_region(self, snapshot, output):
        from shapely.geometry import shape

        started = time.monotonic()
        deadline = started + REGION_PROFILE.seconds
        manifest = json.loads((snapshot / "manifest.json").read_bytes())
        geometry = json.loads((snapshot / "region.geojson").read_bytes())["geometry"]
        region = shape(geometry)
        bounds = BoundingBox(*region.bounds)
        basemap = manifest["basemap"]
        source = BasemapBuild(
            basemap["url"], basemap["version"], basemap["blake3"], basemap["etag"]
        )
        if manifest["dem"]["origin"] != DEM_ORIGIN:
            raise BuildError("MAP_SOURCE_UNAVAILABLE")
        style_path, style, sprites = self._style()
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".map-build-", dir=output) as work:
            directory = Path(work)
            with _measure_work(directory) as peak:
                bundle, info = self._build(
                    directory,
                    bounds,
                    source,
                    REGION_PROFILE,
                    deadline,
                    style_path,
                    style,
                    sprites,
                    region=region,
                    region_geometry=geometry,
                    snapshot=snapshot,
                    pinned=manifest,
                )
            _remaining(deadline)
            path = output / f"{info['sha256']}.zip"
            bundle.replace(path)
        return {
            **info,
            "regionId": manifest["regionId"],
            "path": str(path),
            "demTiles": len(manifest["dem"]["tiles"]),
            "durationSeconds": round(time.monotonic() - started, 3),
            "peakWorkBytes": peak[0],
        }

    def _build(
        self,
        directory,
        bounds,
        source,
        profile,
        deadline,
        style_path,
        style,
        sprites,
        *,
        points_config=None,
        region=None,
        region_geometry=None,
        snapshot=None,
        pinned=None,
    ):
        bbox = [bounds.west, bounds.south, bounds.east, bounds.north]
        tiles = _dem_tiles(bounds, profile.dem_tiles, region)
        if pinned is not None and set(tiles) != set(pinned["dem"]["tiles"]):
            raise BuildError("MAP_SOURCE_UNAVAILABLE")
        if not shutil.which("pmtiles") or not shutil.which("tippecanoe"):
            LOG.warning("Maps stage=toolchain status=FAILED code=MAP_PACKAGE_UNAVAILABLE")
            raise BuildError("MAP_PACKAGE_UNAVAILABLE")
        basemap = directory / "map.pmtiles"
        contours = directory / "contours.pmtiles"
        if region is None:
            extent = "--bbox=" + ",".join(map(str, bbox))
        else:
            region_file = directory / "coverage.geojson"
            region_file.write_text(json.dumps(region_geometry))
            extent = f"--region={region_file}"
        with _stage("protomaps_extract"):
            if source.etag is not None:
                request = urllib.request.Request(
                    source.url,
                    method="HEAD",
                    headers={"If-Match": source.etag, "User-Agent": MAPS_USER_AGENT},
                )
                try:
                    with urllib.request.urlopen(
                        request, timeout=min(15, _remaining(deadline))
                    ) as response:
                        if response.headers.get("ETag") != source.etag:
                            raise BuildError("MAP_SOURCE_UNAVAILABLE")
                except OSError as error:
                    raise BuildError("MAP_SOURCE_UNAVAILABLE") from error
            _run(
                [
                    "pmtiles",
                    "extract",
                    source.url,
                    str(basemap),
                    extent,
                    f"--minzoom={MIN_ZOOM}",
                    f"--maxzoom={MAX_ZOOM}",
                ],
                deadline,
                source=True,
            )
            basemap_size = basemap.stat().st_size
            if basemap_size > profile.zip_bytes:
                raise BuildError("MAP_LIMIT_EXCEEDED")
            with basemap.open("rb") as stream:
                basemap_metadata = read_pmtiles_metadata(stream, basemap_size, bounds)
            version = basemap_metadata.get("version")
            if not isinstance(version, str):
                version = None
            osm_timestamp = _osm_timestamp(basemap_metadata)
            if source.version is not None and (source.version != version or not osm_timestamp):
                raise BuildError("MAP_SOURCE_UNAVAILABLE")
        peaks = directory / "peaks.geojsonl"
        trail_points = directory / "trail-points.geojsonl"
        if region is None:
            points_xml = _fetch_map_points(points_config, bounds, directory, deadline)
            with (
                _stage("encode_map_points"),
                peaks.open("w") as summits,
                trail_points.open("w") as points,
            ):
                _write_map_points(points_xml, bounds, summits, points)
        else:
            with (
                _stage("encode_pinned_osm_points"),
                peaks.open("w") as summits,
                trail_points.open("w") as points,
            ):
                _write_pinned_map_points(
                    snapshot / "source.osm.pbf", region, summits, points, deadline
                )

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
                    if pinned is None:
                        _download_dem(tile, terrain, deadline)
                    else:
                        _download_dem(tile, terrain, deadline, etag=pinned["dem"]["tiles"][tile])
                with _stage("generate_contours"):
                    if region is None:
                        _contour_lines(terrain, bounds, stream, deadline)
                    else:
                        _contour_lines(terrain, bounds, stream, deadline, region=region)
                terrain.unlink(missing_ok=True)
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
                    f"--temporary-directory={directory}",
                    *layers,
                ],
                deadline,
            )
        with _stage("verify_basemap"):
            _run(["pmtiles", "verify", str(basemap)], deadline)
        with _stage("verify_terrain"):
            _run(["pmtiles", "verify", str(contours)], deadline)
        bundle = directory / "map.zip"
        metadata = {"basemapVersion": version, "osmDataTimestamp": osm_timestamp}
        if pinned is not None:
            metadata["sourceManifest"] = pinned
        with _stage("package_zip"), zipfile.ZipFile(bundle, "w") as archive:
            members = {"map.pmtiles": basemap, "contours.pmtiles": contours}
            for name in (*[f"{block}.pbf" for block in GLYPH_RANGES], "OFL.txt"):
                glyph = f"glyphs/Noto Sans Regular/{name}"
                members[glyph] = style_path.parent / glyph
            content = {
                "metadata.json": (json.dumps(metadata, indent=2) + "\n").encode(),
                "style.json": style,
                "ATTRIBUTION.txt": ATTRIBUTION_NOTICE.encode(),
                **sprites,
            }
            unpacked = sum(path.stat().st_size for path in members.values()) + sum(
                len(value) for value in content.values()
            )
            if unpacked > profile.unpacked_bytes or unpacked > profile.zip_bytes:
                # The PMTiles archives and other members are stored without ZIP compression.
                raise BuildError("MAP_LIMIT_EXCEEDED")
            for name, path in members.items():
                _remaining(deadline)
                archive.write(path, name)
            for name, value in content.items():
                archive.writestr(name, value)
        with _stage("validate_zip"):
            size = bundle.stat().st_size
            if size > profile.zip_bytes:
                raise BuildError("MAP_LIMIT_EXCEEDED")
            verify_inventory(bundle, bounds, "contours", list(GLYPH_RANGES))
            with bundle.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            _remaining(deadline)
        if region_geometry is None:
            region_geometry = {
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
            }
        info = {
            "contentType": "application/zip",
            "sizeBytes": size,
            "sha256": digest,
            "packageVersion": 1,
            "styleVersion": STYLE_VERSION,
            "dataVersion": "protomaps-v4+osm-map-points+copernicus-glo30-" + digest[:12],
            "attribution": ATTRIBUTION,
            "coverage": {
                "kind": "CORRIDOR" if region is None else "REGION",
                "bbox": bbox,
                "geometry": region_geometry,
            },
        }
        if region is None:
            info["_generated"] = True
        else:
            info["unpackedSizeBytes"] = unpacked
        return bundle, info
