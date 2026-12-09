"""Prepare immutable regional-map inputs for an operator-selected region."""

import errno
import hashlib
import json
import re
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import osmium
from shapely.errors import GEOSException
from shapely.geometry import shape

from .cleanup import AdminError

SOURCE_FILES = {
    "district": "district.geojson",
    "region": "boundaries.geojson",
    "osm": "source.osm.pbf",
}
CHUNK_BYTES = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60


def _json_bytes(value):
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def _validated_spec(spec_path):
    spec = json.loads(spec_path.read_text())
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", spec["regionId"]):
        raise ValueError("invalid region id")
    for role in SOURCE_FILES:
        entry = spec["sources"][role]
        url = urlsplit(entry["url"])
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", entry["filename"])
            or url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
            or type(entry["sizeBytes"]) is not int
            or entry["sizeBytes"] <= 0
        ):
            raise ValueError(f"invalid pinned {role} source")
    return spec


def _stage_source(entry, target, source_dir):
    if source_dir is None:
        request = urllib.request.Request(entry["url"], headers={"User-Agent": "WarpBuster/0.1"})
        stream = urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS)
    else:
        stream = (source_dir / entry["filename"]).open("rb")
    with stream, target.open("wb") as output:
        remaining = entry["sizeBytes"]
        while chunk := stream.read(min(CHUNK_BYTES, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError("source exceeds pinned size")
            output.write(chunk)


def _check_sources(spec, directory):
    for role, name in SOURCE_FILES.items():
        entry = spec["sources"][role]
        path = directory / name
        if path.stat().st_size != entry["sizeBytes"]:
            raise ValueError(f"size mismatch for {role}")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]:
                raise ValueError(f"SHA-256 mismatch for {role}")


def _feature(path, identifier, expected):
    collection = json.loads(path.read_bytes())
    if collection["type"] != "FeatureCollection":
        raise ValueError("expected a GeoBoundaries FeatureCollection")
    matches = [
        feature
        for feature in collection["features"]
        if feature["properties"].get(identifier) == expected
    ]
    if len(matches) != 1 or matches[0]["type"] != "Feature":
        raise ValueError(f"expected exactly one feature for {identifier}={expected}")
    feature = matches[0]
    geometry = shape(feature["geometry"])
    if (
        geometry.geom_type not in {"Polygon", "MultiPolygon"}
        or geometry.is_empty
        or not geometry.is_valid
    ):
        raise ValueError("invalid GeoBoundaries polygon")
    return feature, geometry


def _region_geojson(spec, directory):
    _, district = _feature(
        directory / SOURCE_FILES["district"], "osmElement", spec["districtOsmElement"]
    )
    feature, region = _feature(directory / SOURCE_FILES["region"], "shapeISO", spec["shapeISO"])
    if not district.covers(region):
        raise ValueError("region polygon is not covered by the district")
    return _json_bytes(feature)


def _check_osm_header(spec, directory):
    with osmium.io.Reader(str(directory / SOURCE_FILES["osm"])) as reader:
        header = reader.header()
        if header.get("osmosis_replication_timestamp") != spec["sources"]["osm"]["version"]:
            raise ValueError("OSM PBF replication timestamp does not match the pinned version")


def prepare_map_sources(data_dir: Path, spec_path: Path, source_dir: Path | None = None):
    """Atomically store a checksummed set and validate it on repeat runs."""
    try:
        spec = _validated_spec(spec_path)
        manifest = _json_bytes(spec)
        digest = hashlib.sha256(manifest).hexdigest()
        root = data_dir / "map-sources" / spec["regionId"]
        destination = root / digest
        root.mkdir(parents=True, exist_ok=True)
        existing = destination.exists()
        if not existing:
            with TemporaryDirectory(prefix=".prepare-", dir=root) as work:
                staged = Path(work)
                for role, name in SOURCE_FILES.items():
                    _stage_source(spec["sources"][role], staged / name, source_dir)
                _check_sources(spec, staged)
                _check_osm_header(spec, staged)
                (staged / "region.geojson").write_bytes(_region_geojson(spec, staged))
                (staged / "manifest.json").write_bytes(manifest)
                try:
                    staged.rename(destination)
                except OSError as error:
                    if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                        raise
                    existing = True
        if existing:
            _check_sources(spec, destination)
            _check_osm_header(spec, destination)
            if (destination / "manifest.json").read_bytes() != manifest or (
                destination / "region.geojson"
            ).read_bytes() != _region_geojson(spec, destination):
                raise ValueError("prepared snapshot metadata has changed")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, GEOSException) as error:
        raise AdminError(f"cannot prepare regional map sources: {error}") from error
    return {
        "status": "ready",
        "regionId": spec["regionId"],
        "sha256": digest,
        "path": str(destination),
    }
