"""Maps API acceptance with isolated state and synthetic course geometry."""

import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from uuid import uuid4

import osmium
import pytest
from shapely.geometry import LineString, Point, box, mapping, shape
from starlette.testclient import TestClient
from tests.test_repair_cli import _repairable_fixture
from warpbuster_osm_manager.config import OsmManagerConfig
from warpbuster_osm_manager.coverage import bounds_for_cell, plan_from_gpx, validated_point
from warpbuster_osm_manager.errors import ErrorCode, OsmManagerError
from warpbuster_osm_manager.models import BoundingBox, CellId
from warpbuster_web import maps_generation, maps_store, region_catalog
from warpbuster_web.admin.__main__ import main as admin_main
from warpbuster_web.app import create_app
from warpbuster_web.config import WebConfig
from warpbuster_web.maps import CORRIDOR_POLICY, GPX_LIMIT_BYTES, GPX_MAX_POINTS, required_corridor
from warpbuster_web.maps_catalog import verify_inventory
from warpbuster_web.region_catalog import RETENTION_SECONDS, MapCatalog
from warpbuster_web.store import open_database

ORIGIN = "http://127.0.0.1:8000"
BASE = "/api/maps/v1"
GPX = b"<gpx><rte><rtept lat='45' lon='10'/><rtept lat='45.001' lon='10'/></rte></gpx>"
BASEMAP_VERSION = "4.20.1"
OSM_DATA_TIMESTAMP = "2026-01-02T04:00:00Z"
REGION_HEADERS = {"X-Maps-Coverage": "geojson", "X-Maps-Region-Profile": "extended-v1"}


@pytest.fixture(autouse=True)
def isolate_map_sources(monkeypatch):
    def unavailable(*args, **kwargs):
        raise maps_generation.BuildError("MAP_PACKAGE_UNAVAILABLE")

    monkeypatch.setattr(maps_generation, "_run", unavailable)
    builds = [{"key": "20260102.pmtiles", "version": BASEMAP_VERSION, "b3sum": "1" * 64}]

    def open_index(request, *, timeout):
        assert request.full_url == maps_generation.PROTOMAPS_INDEX
        assert request.get_header("Accept") == "application/json"
        assert request.get_header("User-agent") == maps_generation.MAPS_USER_AGENT
        assert 0 < timeout <= maps_generation.BUILD_INDEX_TIMEOUT_SECONDS
        return io.BytesIO(json.dumps(builds).encode())

    monkeypatch.setattr(maps_generation.urllib.request, "urlopen", open_index)
    return builds


def headers():
    return {
        "Authorization": f"Bearer {secrets.token_urlsafe(32)}",
        "Content-Type": "application/xml",
        "X-Preparation-Requested-At": datetime.now(UTC).isoformat(),
    }


def test_map_submission_replay_and_delete(tmp_path):
    app = create_app(WebConfig(data_dir=tmp_path / "private"), start_worker=False)
    endpoint = f"{BASE}/preparations/{uuid4()}"
    owner = headers()
    with TestClient(app, base_url=ORIGIN) as client:
        submitted = client.put(endpoint, headers=owner, content=GPX)
        assert submitted.status_code == 202
        assert submitted.json()["gpxSha256"] == hashlib.sha256(GPX).hexdigest()
        assert submitted.json()["state"] == "QUEUED"
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 200
        changed = client.put(endpoint, headers=owner, content=GPX + b"\n")
        assert changed.json() == {"error": {"code": "REQUEST_CONFLICT"}}
        assert client.get(endpoint, headers=headers()).status_code == 404
        assert client.delete(endpoint, headers=owner).status_code == 204
        assert client.get(endpoint, headers=owner).status_code == 404
        repeated = client.put(endpoint, headers=owner, content=GPX)
        assert repeated.status_code == 410
        assert repeated.json() == {"error": {"code": "REQUEST_DELETED"}}


def map_endpoint():
    return f"{BASE}/preparations/{uuid4()}"


def pmtiles(bounds, *, include_contours=True, layers=None):
    """One real MVT tile and one PMTiles root directory entry, uncompressed."""

    def message(field, payload):
        return bytes((field * 8 + 2, len(payload))) + payload

    if layers is None:
        layers = ["roads", "contours"] if include_contours else ["roads"]
    # One line near 10° E, 45° N on the world tile at z=0.
    feature = bytes.fromhex("1802220809e42182170a1200")
    tile = b"".join(
        message(3, message(1, name.encode()) + message(2, feature) + bytes.fromhex("2880207802"))
        for name in layers
    )
    directory = bytes([1, 0, 1, len(tile), 1])
    metadata = json.dumps(
        {
            "vector_layers": [{"id": layer} for layer in layers],
            "version": BASEMAP_VERSION,
            maps_generation.OSM_REPLICATION_TIME: OSM_DATA_TIMESTAMP,
        }
    ).encode()
    header = bytearray(127)
    header[:8] = b"PMTiles\x03"
    metadata_offset = len(header) + len(directory)
    tiles_offset = metadata_offset + len(metadata)
    struct.pack_into(
        "<11Q",
        header,
        8,
        127,
        len(directory),
        metadata_offset,
        len(metadata),
        tiles_offset,
        0,
        tiles_offset,
        len(tile),
        1,
        1,
        1,
    )
    header[96:100] = bytes([1, 1, 1, 1])
    struct.pack_into("<4i", header, 102, *(round(value * 10_000_000) for value in bounds))
    return bytes(header) + directory + metadata + tile


def publish_region(root, *, version="1", bounds=None, fault=None):
    directory = root / "map-regions"
    directory.mkdir(exist_ok=True, parents=True)
    bounds = bounds or [9, 44, 11, 46]
    style = {
        "version": 8,
        "sources": {"region": {"type": "vector", "url": "pmtiles://map.pmtiles"}},
        "glyphs": "glyphs/{fontstack}/{range}.pbf",
        "layers": [
            {"id": "contours", "type": "line", "source": "region", "source-layer": "contours"},
            {
                "id": "labels",
                "type": "symbol",
                "source": "region",
                "source-layer": "roads",
                "layout": {"text-field": "A", "text-font": ["Test Regular"]},
            },
        ],
    }
    if fault == "external":
        style["sources"]["region"]["url"] = "https://example.test/tiles"
    if fault == "sprite":
        style["layers"][1]["layout"]["icon-image"] = "trail-marker"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("map.pmtiles", pmtiles(bounds, include_contours=fault != "contours"))
        archive.writestr("style.json", json.dumps(style))
        if fault != "glyphs":
            # A protobuf font stack for the fixture's single label, A.
            archive.writestr(
                "glyphs/Test Regular/0-255.pbf",
                bytes.fromhex(
                    "0a260a0c5465737420526567756c61721205302d3235351a0f08411201ff18012001280030003801"
                ),
            )
        if fault == "traversal":
            archive.writestr("../escaped", b"unexpected")
    contents = buffer.getvalue()
    digest = hashlib.sha256(contents).hexdigest()
    if fault == "digest":
        digest = "0" * 64
    package = directory / f"{digest}.zip"
    package.write_bytes(contents)
    (directory / "catalog.json").write_text(
        json.dumps(
            {
                "regions": [
                    {
                        "id": "pilot",
                        "name": "Pilot",
                        "sha256": digest,
                        "packageVersion": 1,
                        "styleVersion": version,
                        "dataVersion": version,
                        "attribution": "Synthetic fixture",
                        "bbox": bounds,
                        "contourLayer": "contours",
                        "glyphRanges": ["0-255"],
                    }
                ]
            }
        )
    )
    return package


def finish(app):
    maps = app.state.maps
    job = maps.store.claim()
    assert job is not None
    maps.process(job)
    maps.store.expire()


@pytest.mark.parametrize("with_elevation", [False, True])
def test_ready_map_is_the_catalog_zip_and_supports_authorized_resume(tmp_path, with_elevation):
    root = tmp_path / "private"
    path = publish_region(root)
    original_zip = path.read_bytes()
    gpx = GPX
    if with_elevation:
        gpx = (
            b"<gpx xmlns='http://www.topografix.com/GPX/1/1'><trk><trkseg>"
            b"<trkpt lat='45' lon='10'><ele>12</ele></trkpt>"
            b"<trkpt lat='45.001' lon='10'/></trkseg></trk></gpx>"
        )
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        submitted = client.put(endpoint, headers=owner, content=gpx)
        assert submitted.status_code == 202
        assert submitted.headers["retry-after"] == "5"
        assert client.get(endpoint + "/artifacts/map", headers=owner).status_code == 409
        finish(app)
        ready = client.get(endpoint, headers=owner).json()
        assert ready["state"] == "READY"
        assert ready["gpxSha256"] == hashlib.sha256(gpx).hexdigest()
        assert not list(app.state.maps.store.root.glob("*.gpx"))
        meta = ready["map"]
        (entry,) = client.get(f"{BASE}/regions").json()["regions"]
        details = client.get(entry["detailsUrl"]).json()
        assert "coverage" not in entry
        assert meta["unpackedSizeBytes"] == details["unpackedSizeBytes"]
        for key in meta.keys() - {"downloadPath"}:
            assert details[key] == meta[key]
        public = client.get(entry["url"])
        assert public.content == original_zip
        assert meta["sha256"] == hashlib.sha256(original_zip).hexdigest()
        assert meta["sizeBytes"] == len(original_zip)
        assert client.get(f"/map-regions/{path.name}").status_code == 404

        download = meta["downloadPath"]
        full = client.get(download, headers=owner)
        assert full.content == original_zip
        assert full.headers["content-length"] == str(len(original_zip))
        assert "content-encoding" not in full.headers
        assert full.headers["etag"] == f'"{meta["sha256"]}"'
        ranges = {"Range": "bytes=7-", "If-Range": full.headers["etag"]}
        assert client.get(download, headers={**headers(), **ranges}).status_code == 404
        assert client.head(download, headers=headers()).status_code == 404
        partial = client.get(download, headers={**owner, **ranges})
        assert partial.status_code == 206
        assert (
            partial.headers["content-range"]
            == f"bytes 7-{len(original_zip) - 1}/{len(original_zip)}"
        )
        assert partial.headers["content-length"] == str(len(original_zip) - 7)
        assert partial.content == original_zip[7:]
        stale = client.get(download, headers={**owner, **ranges, "If-Range": '"stale"'})
        assert stale.status_code == 200 and stale.content == original_zip
        tail = client.get(download, headers={**owner, "Range": "bytes=-999999"})
        assert tail.status_code == 206 and tail.content == original_zip
        assert client.get(download, headers={**owner, "Range": "bytes=9-8"}).json() == {
            "error": {"code": "INVALID_REQUEST"}
        }
        beyond = client.get(download, headers={**owner, "Range": "bytes=999999-"})
        assert beyond.status_code == 416
        assert beyond.headers["content-range"] == f"bytes */{len(original_zip)}"
        assert beyond.json() == {"error": {"code": "INVALID_REQUEST"}}
        for url, access in ((download, owner), (entry["url"], {})):
            head = client.head(url, headers={**access, **ranges})
            assert head.status_code == 200 and head.content == b""
            assert head.headers["content-length"] == str(len(original_zip))
            assert head.headers["etag"] == full.headers["etag"]
            assert head.headers["accept-ranges"] == "bytes"
            for validator in (head.headers["etag"], head.headers["last-modified"]):
                partial = client.get(
                    url, headers={**access, "Range": "bytes=0-7", "If-Range": validator}
                )
                assert partial.status_code == 206 and partial.content == original_zip[:8]
                assert partial.headers["content-range"] == f"bytes 0-7/{len(original_zip)}"
            for fallback in (
                {"Range": "bytes=0-7", "If-Range": 'W/"stale"'},
                {"Range": "bytes=0-7,10-12"},
            ):
                whole = client.get(url, headers={**access, **fallback})
                assert whole.status_code == 200 and whole.content == original_zip
                assert "content-range" not in whole.headers

        assert client.delete(endpoint, headers=owner).status_code == 204
        assert client.get(download, headers={**owner, **ranges}).status_code == 404
        assert client.get(entry["url"]).content == original_zip


@pytest.mark.parametrize(
    "fault", ["external", "contours", "glyphs", "sprite", "traversal", "digest"]
)
def test_invalid_catalog_package_is_never_published(tmp_path, fault):
    root = tmp_path / "private"
    publish_region(root, fault=fault)
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(f"{BASE}/regions").status_code == 503
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        status = client.get(endpoint, headers=owner).json()
    assert status["state"] == "FAILED"
    assert status["error"] == {"code": "MAP_PACKAGE_UNAVAILABLE"}
    assert "map" not in status


@pytest.mark.parametrize("east", [10.01954, 10.0195401])
def test_pmtiles_extent_allows_one_header_unit_of_rounding(tmp_path, east):
    package = publish_region(tmp_path, bounds=[9, 44, 10.0195399, 46])
    requested = BoundingBox(9, 44, east, 46)
    if east == 10.01954:
        verify_inventory(package, requested, "contours", ["0-255"])
    else:
        with pytest.raises(ValueError, match="bounds exceed the PMTiles extent"):
            verify_inventory(package, requested, "contours", ["0-255"])


def test_catalog_update_preserves_prepared_version_and_missing_zip_is_reported(tmp_path):
    root = tmp_path / "private"
    old = publish_region(root)
    original_zip = old.read_bytes()
    config = WebConfig(data_dir=root)
    app = create_app(config, start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        old_meta = client.get(endpoint, headers=owner).json()["map"]

    # Version 2 has different bytes and covers a larger region.
    entry, new = catalog_fixture(tmp_path / "new", version="2", bounds=[8, 43, 12, 47])
    assert app.state.maps.catalog.publish(entry, new) == 2
    new = old.parent / new.name
    assert old != new
    with TestClient(create_app(config, start_worker=False), base_url=ORIGIN) as client:
        (current,) = client.get(f"{BASE}/regions").json()["regions"]
        assert client.get(current["detailsUrl"]).json()["dataVersion"] == "2"
        assert client.get(old_meta["downloadPath"], headers=owner).content == original_zip
        old.unlink()
        assert client.get(f"{BASE}/regions/{old.name}").status_code == 404
        unavailable = client.get(old_meta["downloadPath"], headers=owner)
        assert unavailable.status_code == 503
        assert unavailable.json() == {"error": {"code": "SERVICE_UNAVAILABLE"}}
        assert unavailable.headers["retry-after"] == "5"

        # Removing the current package before preparation prevents READY publication.
        new.unlink()
        assert client.get(f"{BASE}/regions").status_code == 503
        other = map_endpoint()
        assert client.put(other, headers=owner, content=GPX).status_code == 202
        finish(client.app)
        failure = client.get(other, headers=owner).json()
        assert failure["state"] == "FAILED"
        assert failure["error"] == {"code": "MAP_PACKAGE_UNAVAILABLE"}


def catalog_fixture(root, **options):
    package = publish_region(root, **options)
    entry = json.loads(package.with_name("catalog.json").read_text())["regions"][0]
    return entry, package


def test_region_selection_reuses_archive_verification_until_file_changes(tmp_path, monkeypatch):
    entry, package = catalog_fixture(tmp_path / "source")
    catalog = MapCatalog(tmp_path / "published")
    catalog.publish(entry, package)
    digest_file = hashlib.file_digest
    reads = []

    def count_digest(stream, algorithm):
        reads.append(algorithm)
        return digest_file(stream, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", count_digest)
    required = box(9.9, 44.9, 10.1, 45.1)
    for _ in range(2):
        with catalog.select(required, geojson=True, extended=True) as selected:
            assert selected["sha256"] == entry["sha256"]
    assert reads == ["sha256"]

    with (catalog.directory / package.name).open("r+b") as archive:
        archive.write(b"X")
    with catalog.select(required, geojson=True, extended=True) as selected:
        assert selected is None
    assert reads == ["sha256", "sha256"]


def _active_names(catalog):
    with open_database(catalog.path) as db:
        return [
            tuple(row)
            for row in db.execute(
                """
                SELECT n.region_id, n.region_version, n.search_key, n.name, n.kind
                FROM region_package_names n JOIN region_packages p
                  USING (region_id, region_version)
                WHERE p.state='ACTIVE' ORDER BY n.region_id, n.search_key
                """
            )
        ]


def test_catalog_cli_import_publish_rollback_and_unpublish_without_restart(tmp_path, capsys):
    root = tmp_path / "private"
    original, old = catalog_fixture(root)
    old_url = f"{BASE}/regions/{old.name}"
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    catalog = app.state.maps.catalog
    clock = [time.time()]
    catalog.clock = lambda: clock[0]
    args = ["--data-dir", str(root)]

    def command(*options):
        assert admin_main([*args, *options]) == 0
        return json.loads(capsys.readouterr().out)

    with TestClient(app, base_url=ORIGIN) as client:
        (first,) = client.get(f"{BASE}/regions").json()["regions"]
        assert (first["id"], first["regionVersion"], first["url"]) == ("pilot", 1, old_url)
        assert first["sha256"] == original["sha256"]
        first_details = client.get(first["detailsUrl"]).json()
        assert first_details["coverage"]["bbox"] == original["bbox"]
        assert "description" not in first
        # A legacy edit after the one-time import has no effect on a subsequent process.
        old.with_name("catalog.json").write_text('{"regions":[]}')
        assert MapCatalog(old.parent).active()[0]["regionVersion"] == 1
        assert _active_names(catalog) == [("pilot", 1, "pilot", "Pilot", "MAP")]

        updated, new = catalog_fixture(tmp_path / "v2", version="2", bounds=[8, 43, 12, 47])
        updated["description"] = "Новая граница"
        updated["names"] = [
            {"name": "Чёрная—гора", "kind": "TOPONYM"},
            {"name": "Черная гора", "kind": "REGION"},
        ]
        manifest = tmp_path / "publish.json"
        manifest.write_text(json.dumps(updated))
        publish = ("publish-region", "--manifest", str(manifest), "--archive", str(new))
        assert command(*publish)["regionVersion"] == 2
        assert command(*publish)["regionVersion"] == 2
        (current,) = client.get(f"{BASE}/regions").json()["regions"]
        assert current["regionVersion"] == 2
        assert current["sha256"] == updated["sha256"]
        assert current["description"] == "Новая граница"
        assert "coverage" not in current
        assert ("pilot", 2, "черная гора", "Черная гора", "REGION") in _active_names(catalog)
        (found,) = client.get(f"{BASE}/regions", params={"q": "Чёрная гора"}).json()["regions"]
        assert found["regionVersion"] == 2 and found["matchedName"] == "Черная гора"
        assert found["detailsUrl"] == current["detailsUrl"] and "coverage" not in found
        assert client.get(first["detailsUrl"]).json() == first_details
        assert client.get(old_url).content == old.read_bytes()

        assert command("rollback-region", "pilot")["regionVersion"] == 1
        assert _active_names(catalog) == [("pilot", 1, "pilot", "Pilot", "MAP")]
        assert client.get(f"{BASE}/regions", params={"q": "Чёрная гора"}).json() == {"regions": []}
        # A delayed publication retry keeps the rollback active.
        assert command(*publish)["regionVersion"] == 2
        assert client.get(f"{BASE}/regions").json()["regions"] == [first]
        assert client.get(current["detailsUrl"]).json()["coverage"]["bbox"] == updated["bbox"]
        assert (
            client.get(current["url"], headers={"Range": "bytes=0-9"}).content
            == new.read_bytes()[:10]
        )

        assert command("unpublish-region", "pilot")["status"] == "ok"
        assert client.get(f"{BASE}/regions").json() == {
            "regions": [],
            "corridorPolicy": CORRIDOR_POLICY,
        }
        assert client.get(old_url).status_code == 200
        assert _active_names(catalog) == []
        clock[0] = time.time() + RETENTION_SECONDS + 1
        assert client.get(old_url).status_code == 404
        assert client.get(first["detailsUrl"]).json() == {"error": {"code": "NOT_FOUND"}}
        assert catalog.prune() == 2
        assert command(*publish)["regionVersion"] == 3


def test_region_details_are_specific_to_the_catalog_entry_even_with_shared_zip(tmp_path):
    root = tmp_path / "private"
    first, package = catalog_fixture(tmp_path / "input")
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    catalog = app.state.maps.catalog
    bounds = [9.25, 44.25, 9.75, 44.75]
    second = {**first, "id": "test-subset", "name": "Subset", "bbox": bounds}
    assert catalog.publish(first, package) == catalog.publish(second, package) == 1
    with TestClient(app, base_url=ORIGIN) as client:
        rows = client.get(f"{BASE}/regions").json()["regions"]
        assert rows[0]["sha256"] == rows[1]["sha256"]
        assert rows[0]["url"] == rows[1]["url"]
        assert rows[0]["detailsUrl"] != rows[1]["detailsUrl"]
        for row, expected in zip(rows, (first, second), strict=True):
            details = client.get(row["detailsUrl"])
            assert details.status_code == 200
            assert details.json()["id"] == expected["id"]
            assert details.json()["coverage"]["bbox"] == expected["bbox"]
        for version in ("0", "bogus", "9", "9223372036854775808"):
            result = client.get(f"{BASE}/regions/pilot/versions/{version}")
            assert result.status_code == 404
            assert result.json() == {"error": {"code": "NOT_FOUND"}}


def test_region_preview_is_optional_immutable_and_bound_to_the_version(tmp_path, monkeypatch):
    from PIL import Image
    from warpbuster_web.admin import region_preview

    entry, package = catalog_fixture(tmp_path / "input")
    entry["names"] = [{"name": "Терскол", "kind": "TOPONYM"}]
    region = box(*entry["bbox"])
    entry["coverage"] = {"bbox": entry["bbox"], "geometry": mapping(region)}
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "manifest.json").write_text(
        json.dumps(
            {
                "regionId": entry["id"],
                "basemap": {
                    "url": "pinned",
                    "version": BASEMAP_VERSION,
                    "blake3": "a" * 64,
                    "etag": "a",
                },
            }
        )
    )

    def fake_extract(source, path, extent, min_zoom, max_zoom, deadline):
        assert source.url == "pinned"
        assert min_zoom == max_zoom
        bounds = [float(value) for value in extent.removeprefix("--bbox=").split(",")]
        assert box(*bounds).contains_properly(region)
        path.write_bytes(pmtiles(bounds, layers=["places"]))

    monkeypatch.setattr(region_catalog, "extract_region_names", lambda *args: ())
    monkeypatch.setattr(region_preview, "extract_basemap", fake_extract)
    x, y = region_preview.project(10, 45)
    features = [("places", {"name:ru": "Терскол", "kind_detail": "town"}, Point(x, y))]
    monkeypatch.setattr(region_preview, "_features", lambda *args: iter(features))
    app = create_app(WebConfig(data_dir=tmp_path / "data"), start_worker=False)
    catalog = app.state.maps.catalog
    clock = [time.time()]
    catalog.clock = lambda: clock[0]
    assert catalog.publish(entry, package) == 1
    with TestClient(app, base_url=ORIGIN) as client:
        (result,) = client.get(
            f"{BASE}/regions/search", params={"q": "Терскол"}, headers=REGION_HEADERS
        ).json()["regions"]
        details_url = result["detailsUrl"]
        assert "preview" not in result and "preview" not in client.get(details_url).json()
        assert catalog.publish(entry, package, snapshot=snapshot) == 1
        details = client.get(details_url).json()
        preview = details["preview"]
        assert details["sha256"] == entry["sha256"] and details["regionVersion"] == 1
        assert preview["projection"] == "EPSG:3857" and preview["attribution"]
        west, south, east, north = region.bounds
        assert box(*preview["bbox"]).contains_properly(
            box(*region_preview.project(west, south), *region_preview.project(east, north))
        )
        assert client.get(f"{BASE}/regions", headers=REGION_HEADERS).json()["regions"] == [
            {key: value for key, value in result.items() if key != "matchedName"}
        ]
        url = preview["url"]
        image = client.get(url)
        assert image.status_code == 200 and image.headers["content-type"] == "image/webp"
        assert len(image.content) == preview["sizeBytes"] < region_preview.MAX_IMAGE_BYTES
        with Image.open(io.BytesIO(image.content)) as raster:
            assert raster.size == (preview["width"], preview["height"])
        digest = hashlib.sha256(image.content).hexdigest()
        assert image.headers["etag"] == f'"{digest}"' and url.endswith(f"/{digest}.webp")
        assert image.headers["cache-control"] == "public, max-age=604800, immutable"
        head = client.head(url)
        assert head.status_code == 200 and not head.content
        assert head.headers["content-length"] == str(preview["sizeBytes"])
        assert client.get(url, headers={"If-None-Match": f'W/"{digest}"'}).status_code == 304
        assert client.get(url.replace(digest, "0" * 64)).status_code == 404
        assert client.get(url.replace("versions/1", "versions/2")).status_code == 404

        assert catalog.publish({**entry, "description": "Second"}, package) == 2
        assert "preview" not in client.get(details_url.replace("versions/1", "versions/2")).json()
        assert client.get(url).content == image.content
        assert catalog.rollback(entry["id"]) == 1
        catalog.unpublish(entry["id"])
        assert client.get(url).status_code == 200
        clock[0] += RETENTION_SECONDS + 1
        assert client.get(url).status_code == 404
        assert catalog.prune() == 2
        with open_database(catalog.path) as db:
            assert not db.execute("SELECT 1 FROM region_previews").fetchall()


@pytest.mark.parametrize("failure", ["disk", "transaction"])
def test_failed_catalog_publish_preserves_live_zip_and_names(tmp_path, monkeypatch, failure):
    root = tmp_path / "private"
    original, old = catalog_fixture(root)
    catalog = MapCatalog(old.parent)
    assert catalog.active()[0]["sha256"] == original["sha256"]
    entry, new = catalog_fixture(tmp_path / "new", version="2", bounds=[8, 43, 12, 47])
    if failure == "disk":

        def disk_full(*args):
            raise OSError("no space left")

        monkeypatch.setattr("warpbuster_web.region_catalog.shutil.copyfile", disk_full)
        error = OSError
    else:
        with open_database(catalog.path) as db:
            db.execute(
                """
                CREATE TRIGGER reject_test_names BEFORE INSERT ON region_package_names
                BEGIN SELECT RAISE(ABORT, 'name insert failed'); END
                """
            )
        error = sqlite3.IntegrityError
    with pytest.raises(error):
        catalog.publish(entry, new)
    assert catalog.active()[0]["regionVersion"] == 1
    assert _active_names(catalog) == [("pilot", 1, "pilot", "Pilot", "MAP")]
    assert not (old.parent / new.name).exists()
    assert set(old.parent.glob("*.zip")) == {old}


def test_parallel_catalog_retries_install_one_version_and_archive(tmp_path):
    entry, package = catalog_fixture(tmp_path / "input")
    directory = tmp_path / "live" / "map-regions"
    with ThreadPoolExecutor(max_workers=4) as pool:
        versions = list(pool.map(lambda _: MapCatalog(directory).publish(entry, package), range(4)))
    assert versions == [1, 1, 1, 1]
    with open_database(directory / "catalog.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM region_packages").fetchone()[0] == 1
    assert list(directory.glob("*.zip")) == [directory / package.name]


def test_region_prune_respects_streams_jobs_and_shared_archives(tmp_path):
    root = tmp_path / "private"
    original, old = catalog_fixture(root)
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    catalog = app.state.maps.catalog
    clock = [time.time()]
    catalog.clock = lambda: clock[0]
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        job = client.get(endpoint, headers=owner).json()
        assert job["map"]["sha256"] == original["sha256"]
        catalog.unpublish("pilot")
        clock[0] += RETENTION_SECONDS + 1
        with open_database(app.state.maps.store.path) as db:
            db.execute("UPDATE preparations SET expires=?", (clock[0] + 1,))
        assert catalog.prune() == 0
        assert old.exists()
        assert client.delete(endpoint, headers=owner).status_code == 204
        with catalog.hold_archive(original["sha256"], old.stat().st_size):
            assert catalog.prune() == 0
            assert old.exists()
        assert catalog.publish({**original, "id": "test-shared", "name": "Shared"}, old) == 1
        assert catalog.prune() == 1
        assert old.exists()
        assert _active_names(catalog) == [("test-shared", 1, "shared", "Shared", "MAP")]
        with open_database(catalog.path) as db:
            assert db.execute("SELECT COUNT(*) FROM region_package_names").fetchone()[0] == 1
        catalog.unpublish("test-shared")
        clock[0] += RETENTION_SECONDS + 1
        assert catalog.prune() == 1
        assert not old.exists()


def test_catalog_keeps_polygon_and_parent_without_offering_it_to_legacy_clients(tmp_path):
    root = tmp_path / "private"
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    catalog = app.state.maps.catalog
    entry, package = catalog_fixture(tmp_path / "region")
    geometry = {
        "type": "Polygon",
        "coordinates": [[[9, 44], [11, 44], [11, 46], [9, 46], [9, 44]]],
    }
    entry["coverage"] = {"kind": "REGION", "bbox": entry.pop("bbox"), "geometry": geometry}
    entry.update(regionType="LOCAL_AREA", parentRegionId="test-parent", regionName="Test Parent")
    entry["parentGeometry"] = {
        "type": "Polygon",
        "coordinates": [[[9, 44], [10, 44], [10, 46], [9, 46], [9, 44]]],
    }
    with pytest.raises(ValueError, match="outside the parent"):
        catalog.publish(entry, package)
    entry["parentGeometry"] = geometry
    assert catalog.publish(entry, package) == 1
    (stored,) = catalog.active()
    assert stored["coverage"] == entry["coverage"]
    assert stored["parentRegionId"] == "test-parent"
    assert "parentGeometry" not in stored
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(f"{BASE}/regions").json()["regions"] == []


def _search_snapshot(snapshot):
    snapshot.mkdir()
    manifest = {"regionId": "ru-kb", "geoboundariesVersion": "test-boundaries"}
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    (snapshot / "region.geojson").write_text(
        json.dumps({"type": "Feature", "geometry": _geometry([9, 44, 11, 46])})
    )
    nodes = {
        1: (
            (9.5, 44.5),
            {
                "place": "village",
                "name": "Terskol",
                "name:ru": "Терскол",
                "alt_name": "Терскол;Старый Терскол",
            },
        ),
        2: ((10.4, 45.4), {"place": "hamlet", "name": "Безенги"}),
        3: ((9.1, 44.55), {}),
        4: ((10.4, 44.55), {}),
        5: ((9.48, 44.4), {"natural": "spring", "name": "Родник в отверстии"}),
        6: ((9.1, 44.25), {}),
        7: ((10.4, 44.25), {}),
        8: ((9.1, 44.1), {}),
        9: ((10.4, 44.1), {}),
        10: ((10.4, 44.9), {}),
        11: ((9.1, 44.9), {}),
        12: ((9.52, 44.6), {"natural": "peak", "name:ru": "Чегет"}),
    }
    with osmium.SimpleWriter(snapshot / "source.osm.pbf") as writer:
        for uid, (position, tags) in nodes.items():
            writer.add_node(osmium.osm.mutable.Node(id=uid, location=position, tags=tags))
        writer.add_way(
            osmium.osm.mutable.Way(id=100, nodes=[3, 4], tags={"highway": "path", "name": "Чегет"})
        )
        writer.add_way(
            osmium.osm.mutable.Way(
                id=101, nodes=[6, 7], tags={"waterway": "stream", "name": "Краевой ручей"}
            )
        )
        writer.add_way(
            osmium.osm.mutable.Way(
                id=102, nodes=[8, 9, 10, 11, 8], tags={"natural": "water", "name": "Большое озеро"}
            )
        )
        writer.add_way(osmium.osm.mutable.Way(id=103, nodes=[3, 4]))
        writer.add_relation(
            osmium.osm.mutable.Relation(
                id=200,
                members=[("w", 103, "")],
                tags={"type": "route", "route": "hiking", "name": "Кольцевая тропа"},
            )
        )
        writer.add_relation(
            osmium.osm.mutable.Relation(
                id=201,
                members=[("r", 200, "")],
                tags={"type": "route", "route": "hiking", "name": "Верхняя тропа"},
            )
        )
    return manifest


def _geometry(bounds, *holes):
    def ring(bbox):
        west, south, east, north = bbox
        return [[west, south], [east, south], [east, north], [west, north], [west, south]]

    return {"type": "Polygon", "coordinates": [ring(bounds), *map(ring, holes)]}


def test_search_overlapping_regions_uses_their_coverage_and_active_names(tmp_path):
    snapshot = tmp_path / "snapshot"
    manifest = _search_snapshot(snapshot)
    app = create_app(WebConfig(data_dir=tmp_path / "private"), start_worker=False)
    catalog = app.state.maps.catalog
    parent, parent_zip = catalog_fixture(tmp_path / "parent")
    parent.update(id="ru-kb", name="Кабардино-Балкария", names=[{"name": "КБР", "kind": "REGION"}])
    with zipfile.ZipFile(parent_zip, "a") as archive:
        archive.writestr("metadata.json", json.dumps({"sourceManifest": manifest}))
    parent["sha256"] = hashlib.sha256(parent_zip.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="requires the prepared OSM"):
        catalog.publish(parent, parent_zip)
    (snapshot / "manifest.json").write_text(
        json.dumps({**manifest, "geoboundariesVersion": "wrong"})
    )
    with pytest.raises(ValueError, match="differ from the ZIP source"):
        catalog.publish(parent, parent_zip, snapshot=snapshot)
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="coverage differs from the prepared boundary"):
        catalog.publish({**parent, "bbox": [9, 44, 10, 46]}, parent_zip, snapshot=snapshot)
    assert catalog.publish(parent, parent_zip, snapshot=snapshot) == 1

    area_bounds = [9.25, 44.25, 9.75, 44.75]
    area, area_zip = catalog_fixture(tmp_path / "area", bounds=area_bounds)
    area.update(
        id="test-elbrus",
        name="Приэльбрусье",
        regionType="LOCAL_AREA",
        parentRegionId="ru-kb",
        regionName="Кабардино-Балкария",
        coverage={
            "kind": "REGION",
            "bbox": area_bounds,
            "geometry": _geometry(area_bounds, [9.45, 44.37, 9.52, 44.43]),
        },
    )
    assert catalog.publish(area, area_zip, snapshot=snapshot) == 1

    with TestClient(app, base_url=ORIGIN) as client:

        def find(query, headers=REGION_HEADERS):
            response = client.get(f"{BASE}/regions/search", params={"q": query}, headers=headers)
            assert response.status_code == 200
            assert response.headers["Vary"] == "X-Maps-Coverage, X-Maps-Region-Profile"
            return response.json()["regions"]

        for name in (
            "Терскол",
            "Чегет",
            "Кабардино Балкария",
            "Большое озеро",
            "Кольцевая тропа",
            "Верхняя тропа",
        ):
            assert [row["id"] for row in find(name)] == ["ru-kb", "test-elbrus"]
        for name in ("Безенги", "Краевой ручей", "Родник в отверстии", "КБР"):
            assert [row["id"] for row in find(name)] == ["ru-kb"]
        assert [row["matchedName"] for row in find("БАЛКАР кабард")] == ["Кабардино-Балкария"] * 2
        assert find("Терскол Безенги") == []
        assert find("%") == []
        assert [row["id"] for row in find("Старый Терскол", {})] == ["ru-kb"]
        assert all("matchedName" not in row for row in find(" \t "))

        parent_before, child_before = find("Терскол")
        assert (
            client.get(parent_before["detailsUrl"]).json()["sourceVersion"]
            == manifest["geoboundariesVersion"]
        )
        assert "sourceVersion" not in client.get(child_before["detailsUrl"]).json()
        catalog.unpublish("test-elbrus")
        assert find("Терскол") == [parent_before]
        assert client.get(child_before["url"]).content == area_zip.read_bytes()


def test_catalog_capabilities_filter_both_profiles_before_download(tmp_path, monkeypatch):
    root = tmp_path / "private"
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    catalog = app.state.maps.catalog
    monkeypatch.setattr(
        region_catalog,
        "CORRIDOR_PROFILE",
        replace(region_catalog.CORRIDOR_PROFILE, zip_bytes=2000, unpacked_bytes=2000),
    )
    expected = {}
    for region_id in ("small", "geo", "large-zip", "large-unpacked", "both"):
        entry, package = catalog_fixture(tmp_path / region_id)
        entry.update(id=region_id, names=[{"kind": "TOPONYM", "name": "Карта"}])
        if region_id in {"geo", "both"}:
            bbox = entry.pop("bbox")
            polygon = _geometry(bbox)
            entry["coverage"] = {
                "bbox": bbox,
                "geometry": {"type": "MultiPolygon", "coordinates": [polygon["coordinates"]]},
            }
        if region_id in {"large-zip", "large-unpacked", "both"}:
            with zipfile.ZipFile(package, "a") as archive:
                archive.writestr(
                    "test-padding.bin",
                    b"z" * 4096,
                    compress_type=zipfile.ZIP_DEFLATED
                    if region_id == "large-unpacked"
                    else zipfile.ZIP_STORED,
                )
            entry["sha256"] = hashlib.sha256(package.read_bytes()).hexdigest()
        catalog.publish(entry, package)
        expected[region_id] = package.read_bytes()
    with TestClient(app, base_url=ORIGIN) as client:
        headers_to_ids = (
            ({}, {"small"}),
            ({"X-Maps-Coverage": "geojson"}, {"small", "geo"}),
            ({"X-Maps-Region-Profile": "extended-v1"}, {"small", "large-zip", "large-unpacked"}),
            (REGION_HEADERS, set(expected)),
        )
        for headers, ids in headers_to_ids:
            query = "?q=%D0%9A%D0%B0%D1%80%D1%82%D0%B0"
            for suffix in ("", f"/search{query}", query):
                response = client.get(f"{BASE}/regions{suffix}", headers=headers)
                assert response.headers["Vary"] == "X-Maps-Coverage, X-Maps-Region-Profile"
                entries = response.json()["regions"]
                assert {row["id"] for row in entries} == ids
                assert all(("matchedName" in row) == bool(suffix) for row in entries)
                assert all("coverage" not in row for row in entries)

        rows = client.get(f"{BASE}/regions", headers=REGION_HEADERS).json()["regions"]
        large = next(row for row in rows if row["id"] == "both")
        details = client.get(large["detailsUrl"])
        assert details.status_code == 200
        assert details.json()["coverage"]["geometry"]["type"] == "MultiPolygon"
        assert details.json()["sha256"] == large["sha256"]
        etag = f'"{large["sha256"]}"'
        partial = client.get(large["url"], headers={"Range": "bytes=0-9", "If-Range": etag})
        assert partial.status_code == 206 and partial.content == expected["both"][:10]
        assert partial.headers["ETag"] == etag
        resumed = client.get(large["url"], headers={"Range": "bytes=0-9", "If-Range": '"stale"'})
        assert resumed.status_code == 200 and resumed.content == expected["both"]


@pytest.mark.parametrize(
    "query", ["q=&q=x", "q=x&%71=y", "q=%FF", "q=%E2%28", "q=%ZZ", "q=" + "x" * 121]
)
def test_region_search_rejects_bad_query_parameters(tmp_path, query):
    app = create_app(WebConfig(data_dir=tmp_path), start_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        for endpoint in ("/regions/search", "/regions"):
            result = client.get(f"{BASE}{endpoint}?{query}")
            assert result.status_code == 400
            assert result.json() == {"error": {"code": "INVALID_REQUEST"}}
            assert result.headers["Vary"] == "X-Maps-Coverage, X-Maps-Region-Profile"


def test_region_search_empty_and_unavailable_catalog(tmp_path, caplog):
    root = tmp_path / "private"
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    caplog.set_level("INFO", logger="warpbuster_web.maps")
    with TestClient(app, base_url=ORIGIN) as client:
        result = client.get(f"{BASE}/regions/search", params={"q": "ё" * 120})
        assert result.status_code == 200 and result.json() == {"regions": []}
        result = client.get(f"{BASE}/regions/search", params={"q": "ё" * 121})
        assert result.status_code == 400
        app.state.maps.catalog.path.write_bytes(b"not a SQLite database")
        result = client.get(f"{BASE}/regions/search", params={"q": "Терскол"})
        assert result.status_code == 503
        assert result.json() == {"error": {"code": "SERVICE_UNAVAILABLE"}}
    messages = [row.getMessage() for row in caplog.records if row.name == "warpbuster_web.maps"]
    assert any("catalog_status=503" in message for message in messages)
    assert all("Терскол" not in message and "ё" * 120 not in message for message in messages)


def test_corridor_policy_matches_shared_fixtures():
    path = Path(__file__).resolve().parents[2] / "tasks" / "030-corridor-fixtures.json"
    fixture = json.loads(path.read_text())
    assert fixture["corridorPolicy"] == CORRIDOR_POLICY
    for case in fixture["cases"]:
        geometry = required_corridor(tuple(validated_point(*coords) for coords in case["line"]))
        assert geometry.is_valid and geometry.geom_type == case["geometryType"], case["name"]
        assert geometry.bounds == pytest.approx(case["bbox"], abs=1e-8, rel=0), case["name"]
        assert all(geometry.covers(Point(*point)) for point in case["inside"]), case["name"]
        assert all(not geometry.covers(Point(*point)) for point in case["outside"]), case["name"]


@pytest.mark.parametrize("cut", [None, "edge", "hole", "gap"])
def test_region_selection_checks_buffer_not_cells_or_bbox(tmp_path, monkeypatch, cut):
    root = tmp_path / "private"
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    maps = app.state.maps
    line = ((10, 45), (10, 45.001))
    required = required_corridor(tuple(validated_point(*coords) for coords in line))
    region = required
    if cut == "edge":
        region = region.intersection(box(9.99, 44, 11, 46))
    elif cut == "hole":
        region = region.difference(box(9.994, 45, 9.996, 45.001))
    elif cut == "gap":
        region = region.difference(box(9.994, 44, 9.996, 46))
    assert region.covers(LineString(line))
    assert not region.covers(box(*required.bounds))
    path = tmp_path / "route.gpx"
    path.write_bytes(GPX)
    cells = tuple(map(bounds_for_cell, plan_from_gpx(path, maps.coverage).cells))
    assert any(not region.covers(box(b.west, b.south, b.east, b.north)) for b in cells)
    entry, package = catalog_fixture(tmp_path / "source")
    entry["coverage"] = {"kind": "REGION", "bbox": entry["bbox"], "geometry": mapping(region)}
    maps.catalog.publish(entry, package)
    fallbacks = []

    def unsupported(line, config, required, *, buffer_m):
        fallbacks.append(required)
        raise maps_generation.BuildError("MAP_NO_COVERAGE")

    monkeypatch.setattr(maps.generator, "prepare", unsupported)
    endpoint, owner = map_endpoint(), headers() | REGION_HEADERS
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        result = client.get(endpoint, headers=owner).json()
        if cut is not None:
            assert result["state"] == "FAILED"
            assert len(fallbacks) == 1
            return
        assert result["state"] == "READY"
        assert result["corridorPolicy"] == CORRIDOR_POLICY
        assert shape(result["requiredCoverage"]["geometry"]).equals(required)
        assert result["requiredCoverage"]["kind"] == "CORRIDOR"
        assert result["map"]["coverage"]["kind"] == "REGION"
        assert result["map"]["sha256"] == entry["sha256"]
        response = client.get(result["map"]["downloadPath"], headers=owner)
        assert response.content == package.read_bytes()
        assert not fallbacks


def test_preparation_preserves_negotiated_capabilities_on_retry(tmp_path, monkeypatch):
    root = tmp_path / "private"
    entry, package = catalog_fixture(tmp_path / "source")
    entry["coverage"] = {
        "kind": "REGION",
        "bbox": entry["bbox"],
        "geometry": mapping(box(*entry["bbox"])),
    }
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    app.state.maps.catalog.publish(entry, package)
    monkeypatch.setattr(
        region_catalog,
        "CORRIDOR_PROFILE",
        replace(region_catalog.CORRIDOR_PROFILE, zip_bytes=package.stat().st_size - 1),
    )
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner | REGION_HEADERS, content=GPX).status_code == 202
        for header in REGION_HEADERS:
            changed = client.put(
                endpoint, headers=owner | {header: REGION_HEADERS[header]}, content=GPX
            )
            assert changed.status_code == 409
            assert changed.json() == {"error": {"code": "REQUEST_CONFLICT"}}
        finish(app)
        ready = client.get(endpoint, headers=owner).json()
        assert ready["map"]["sha256"] == entry["sha256"]
        replay = client.put(endpoint, headers=owner | REGION_HEADERS, content=GPX)
        assert replay.status_code == 200 and replay.json() == ready


def test_planner_requires_one_region_to_cover_the_buffered_route(tmp_path, monkeypatch):
    root = tmp_path / "private"
    publish_region(root, bounds=[9.9999, 44.9999, 10.0001, 45.0011])
    app = create_app(WebConfig(data_dir=root), start_worker=False)

    def unsupported(line, config, required, *, buffer_m):
        assert line
        raise maps_generation.BuildError("MAP_NO_COVERAGE")

    monkeypatch.setattr(app.state.maps.generator, "prepare", unsupported)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        failure = client.get(endpoint, headers=owner).json()
        assert failure["state"] == "FAILED"
        assert failure["error"] == {"code": "MAP_NO_COVERAGE"}


@pytest.mark.parametrize(
    ("with_peaks", "with_trail_points"), [(True, True), (False, False), (False, True)]
)
def test_empty_catalog_automatically_builds_and_reuses_a_private_zip(
    tmp_path, monkeypatch, with_peaks, with_trail_points, isolate_map_sources
):
    maps_endpoint = "https://maps-overpass.example.test/api/interpreter"
    config = WebConfig(
        data_dir=tmp_path / "private",
        maps_overpass_url=maps_endpoint,
        osm_overpass_url="https://fit-overpass.example.test/api/interpreter",
    )
    app = create_app(config, start_worker=False)
    style_path = app.state.config.static_dir / "assets" / "maps" / "topographic.style.json"
    style = json.loads(style_path.read_text())
    base_layers = sorted(
        {layer["source-layer"] for layer in style["layers"] if layer.get("source") == "base"}
    )
    archive_bounds = [9, 44, 11, 46]
    source_requests = []
    point_requests = []

    def fetch_map_points(client, bounds, destination):
        assert client.config.overpass_url == maps_endpoint
        assert client.config.network_timeout_seconds <= maps_generation.MAP_POINTS_TIMEOUT_SECONDS
        point_requests.append(bounds)
        lon, lat = (bounds.west + bounds.east) / 2, (bounds.south + bounds.north) / 2
        nodes = f"""
        <node id="1" lat="{lat}" lon="{lon}">
          <tag k="natural" v="peak"/><tag k="name:ru" v="Вершина"/>
          <tag k="ele" v="162"/>
        </node>
        <node id="2" lat="{lat}" lon="{lon}">
          <tag k="natural" v="peak"/><tag k="name" v="Named Without Height"/>
        </node>
        <node id="3" lat="{lat}" lon="{lon}">
          <tag k="natural" v="peak"/><tag k="ele" v="-0.5"/>
        </node>
        <node id="4" lat="{lat}" lon="{lon}">
          <tag k="natural" v="peak"/><tag k="ele" v="unknown"/>
        </node>
        <node id="5" lat="0" lon="0">
          <tag k="natural" v="peak"/><tag k="ele" v="888"/>
        </node>"""
        trail_points = f"""
        <node id="11" lat="{lat}" lon="{lon}"><tag k="natural" v="spring"/></node>
        <node id="12" lat="{lat}" lon="{lon}">
          <tag k="mountain_pass" v="yes"/><tag k="natural" v="saddle"/>
          <tag k="name" v="Sheep Pass"/><tag k="ele" v="550"/>
        </node>
        <node id="13" lat="{lat}" lon="{lon}"><tag k="amenity" v="shelter"/></node>
        <way id="14"><center lat="{lat}" lon="{lon}"/><tag k="tourism" v="camp_site"/></way>
        <node id="15" lat="{lat}" lon="{lon}"><tag k="tourism" v="viewpoint"/></node>
        <node id="16" lat="{lat}" lon="{lon}"><tag k="man_made" v="water_well"/></node>
        <node id="17" lat="{lat}" lon="{lon}"><tag k="ford" v="yes"/></node>
        <relation id="18">
          <center lat="{lat}" lon="{lon}"/><tag k="waterway" v="waterfall"/>
        </relation>
        <node id="19" lat="0" lon="0"><tag k="natural" v="spring"/></node>
        <way id="20"><tag k="tourism" v="camp_site"/></way>
        <way id="21"><center lat="invalid" lon="{lon}"/><tag k="tourism" v="viewpoint"/></way>
        <node id="22" lat="{lat}" lon="{lon}"><tag k="ford" v="no"/></node>
        """
        destination.write_text(
            f"<osm>{nodes if with_peaks else ''}{trail_points if with_trail_points else ''}</osm>"
        )

    def run(command, deadline, *, source=False):
        if command[1] == "extract":
            source_requests.append(command)
            assert command[2].startswith("https://")
            assert command[4].startswith("--bbox=")
            Path(command[3]).write_bytes(pmtiles(archive_bounds, layers=base_layers))
        if command[0] == "tippecanoe":
            layers = ["contours"]
            if with_peaks:
                peaks_arg = next(arg for arg in command if arg.startswith("peaks:"))
                peaks = Path(peaks_arg.removeprefix("peaks:"))
                assert [
                    json.loads(line)["properties"] for line in peaks.read_text().splitlines()
                ] == [
                    {"name:ru": "Вершина", "ele": "162"},
                    {"name": "Named Without Height"},
                    {"ele": "-0.5"},
                    {},
                ]
                layers.append("peaks")
            if with_trail_points:
                points_arg = next(arg for arg in command if arg.startswith("trail_points:"))
                points = Path(points_arg.removeprefix("trail_points:"))
                rows = [json.loads(line)["properties"] for line in points.read_text().splitlines()]
                assert rows == [
                    {"kind": "spring"},
                    {"kind": "pass", "name": "Sheep Pass", "ele": "550"},
                    {"kind": "shelter"},
                    {"kind": "camp_site"},
                    {"kind": "viewpoint"},
                    {"kind": "water_well"},
                    {"kind": "ford"},
                    {"kind": "waterfall"},
                ]
                layers.append("trail_points")
            Path(command[2]).write_bytes(pmtiles(archive_bounds, layers=layers))

    def download(tile, path, deadline):
        source_requests.append(tile)
        assert tile.startswith("N44_") or tile.startswith("N45_")

    monkeypatch.setattr(maps_generation, "_run", run)
    monkeypatch.setattr(maps_generation.OverpassClient, "fetch_map_points", fetch_map_points)
    monkeypatch.setattr(maps_generation, "_download_dem", download)
    monkeypatch.setattr(maps_generation, "_contour_lines", lambda *args: None)
    monkeypatch.setattr(maps_generation.shutil, "which", lambda command: command)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(f"{BASE}/regions").json()["regions"] == []
        for update_file in (GPX, GPX + b"\n"):
            endpoint, owner = map_endpoint(), headers()
            assert client.put(endpoint, headers=owner, content=update_file).status_code == 202
            finish(app)
            result = client.get(endpoint, headers=owner).json()
            assert result["state"] == "READY"
            assert result["gpxSha256"] == hashlib.sha256(update_file).hexdigest()
            assert result["map"]["coverage"]["kind"] == "CORRIDOR"
            assert result["map"]["coverage"]["geometry"]["type"] == "Polygon"
            assert result["map"]["styleVersion"] == "topographic-5"
            assert "_generated" not in result["map"]
            archive = client.get(result["map"]["downloadPath"], headers=owner)
            assert archive.status_code == 200
            assert hashlib.sha256(archive.content).hexdigest() == result["map"]["sha256"]
            with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
                assert {"map.pmtiles", "contours.pmtiles", "style.json"} <= set(bundle.namelist())
                assert json.loads(bundle.read("metadata.json")) == {
                    "basemapVersion": BASEMAP_VERSION,
                    "osmDataTimestamp": OSM_DATA_TIMESTAMP,
                }
                layers = {
                    layer["id"]: layer for layer in json.loads(bundle.read("style.json"))["layers"]
                }
                fill = layers["landuse"]["paint"]["fill-color"]
                assert fill[:2] == ["match", ["get", "kind"]]
                colors = {
                    kind: color
                    for kinds, color in zip(fill[2:-1:2], fill[3:-1:2], strict=True)
                    for kind in (kinds if isinstance(kinds, list) else [kinds])
                }
                assert colors["wood"] == colors["forest"]
                assert (
                    len({colors[kind] for kind in ("wood", "farmland", "grassland", "scrub")}) == 4
                )
                assert layers["water-names"]["source-layer"] == "water"
                assert layers["waterway-names"]["layout"]["symbol-placement"] == "line"
                assert layers["landmark-names"]["source-layer"] == "pois"
                if with_peaks:
                    assert layers["summits"]["source-layer"] == "peaks"
                    assert layers["summits"]["layout"]["icon-image"] == "summit"
                    assert {"summit.json", "summit.png", "summit@2x.json", "summit@2x.png"} <= set(
                        bundle.namelist()
                    )
                else:
                    assert "summits" not in layers
                if with_trail_points:
                    trail = layers["trail-points"]
                    assert trail["source-layer"] == "trail_points"
                    assert "filter" not in trail
                    assert trail["layout"]["icon-image"] == ["get", "kind"]
                    assert trail["layout"]["text-optional"] is True
                    assert not {"spring", "saddle", "viewpoint", "waterfall"} & set(
                        layers["landmark-names"]["filter"][2][2][1]
                    )
                    icons = (
                        "summit spring pass shelter camp_site viewpoint water_well ford waterfall"
                    )
                    for sprite, ratio in (("summit", 1), ("summit@2x", 2)):
                        sprites = json.loads(bundle.read(sprite + ".json"))
                        png = bundle.read(sprite + ".png")
                        width, height = struct.unpack_from(">II", png, 16)
                        assert set(sprites) == set(icons.split())
                        for icon in sprites.values():
                            assert icon["pixelRatio"] == ratio
                            assert icon["x"] + icon["width"] <= width
                            assert icon["y"] + icon["height"] <= height
                else:
                    assert "trail-points" not in layers
                assert layers["contours-minor"]["minzoom"] == 15
                assert all(not name.endswith(".gpx") for name in bundle.namelist())
            assert client.delete(endpoint, headers=owner).status_code == 204
            assert client.get(result["map"]["downloadPath"], headers=owner).status_code == 404
            isolate_map_sources[0]["b3sum"] = "2" * 64
        assert len([item for item in source_requests if isinstance(item, list)]) == 1
        assert len(point_requests) == 1
        assert client.get(f"{BASE}/regions").json()["regions"] == []

        # A republished build at the same URL can still invalidate a cached ZIP.
        app.state.maps.generator.basemap_checked_at -= maps_generation.BUILD_INDEX_AGE_SECONDS
        endpoint, owner = map_endpoint(), headers()
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        assert client.get(endpoint, headers=owner).json()["state"] == "READY"
        assert len([item for item in source_requests if isinstance(item, list)]) == 2
        assert len(point_requests) == 2

        if with_peaks and with_trail_points:
            sprite = style_path.with_name("summit.json")
            read_bytes = Path.read_bytes

            def read_updated_sprite(path):
                content = read_bytes(path)
                return content + b"\n" if path == sprite else content

            monkeypatch.setattr(Path, "read_bytes", read_updated_sprite)
            endpoint, owner = map_endpoint(), headers()
            assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
            finish(app)
            assert client.get(endpoint, headers=owner).json()["state"] == "READY"
            assert len(point_requests) == 3


@pytest.mark.parametrize("case", ["same", "covered", "expired", "damaged", "profile", "partial"])
def test_shared_corridor_zip_is_selected_and_retained_by_independent_jobs(
    tmp_path, monkeypatch, isolate_map_sources, case
):
    root = tmp_path / "private"
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    maps = app.state.maps
    builds = []

    def build(directory, bounds, *args, **kwargs):
        bbox = [bounds.west, bounds.south, bounds.east, bounds.north]
        bundle = directory / "map.zip"
        builds.append(bbox)
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("metadata.json", json.dumps({"bbox": bbox, "build": len(builds)}))
        content = bundle.read_bytes()
        return bundle, {
            "_generated": True,
            "packageVersion": 1,
            "contentType": "application/zip",
            "sha256": hashlib.sha256(content).hexdigest(),
            "sizeBytes": len(content),
            "coverage": {"kind": "CORRIDOR", "bbox": bbox, "geometry": mapping(box(*bbox))},
        }

    monkeypatch.setattr(maps.generator, "_build", build)
    wide = GPX.replace(b"45.001", b"45.18")
    nested = GPX.replace(b"lat='45'", b"lat='45.05'").replace(b"45.001", b"45.051")
    partial = GPX.replace(b"45.001", b"45.26")
    second_gpx = {"same": wide, "partial": partial}.get(case, nested)
    first, second = map_endpoint(), map_endpoint()
    alice, bob = headers(), headers()

    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(f"{BASE}/regions").json()["regions"] == []
        assert client.put(first, headers=alice, content=wide).status_code == 202
        finish(app)
        initial = client.get(first, headers=alice).json()
        assert initial["state"] == "READY"
        initial_map = initial["map"]
        first_download = initial_map["downloadPath"]
        original = client.get(first_download, headers=alice).content
        cache = maps.generator.cache
        (manifest,) = cache.directory.glob("*.json")
        filename = cache.directory / f"{initial_map['sha256']}.zip"

        if case == "expired":
            expired_at = time.time() - maps_generation.CACHE_SECONDS - 1
            os.utime(manifest, (expired_at, expired_at))
        elif case == "damaged":
            filename.write_bytes(b"X" + original[1:])
        elif case == "profile":
            isolate_map_sources[0]["b3sum"] = "2" * 64
            maps.generator.basemap_checked_at -= maps_generation.BUILD_INDEX_AGE_SECONDS

        assert client.put(second, headers=bob, content=second_gpx).status_code == 202
        finish(app)
        updated = client.get(second, headers=bob).json()
        assert updated["state"] == "READY"
        updated_map = updated["map"]
        second_download = updated_map["downloadPath"]
        response = client.get(second_download, headers=bob)
        assert response.status_code == 200
        assert hashlib.sha256(response.content).hexdigest() == updated_map["sha256"]
        assert client.get(first_download, headers=bob).status_code == 404
        assert client.get(second_download, headers=alice).status_code == 404
        assert first_download != second_download
        assert initial["id"].encode() not in response.content
        assert initial["id"] not in json.dumps(updated)
        assert not any(key.startswith("_") for key in updated_map)

        if case not in {"same", "covered"}:
            assert len(builds) == 2
            assert updated_map["sha256"] != initial_map["sha256"]
            if case == "expired":
                assert client.get(first_download, headers=alice).content == original
            return

        assert len(builds) == 1
        assert updated_map["sha256"] == initial_map["sha256"]
        assert response.content == original
        assert updated_map["coverage"] == initial_map["coverage"]
        if case == "covered":
            required = shape(updated["requiredCoverage"]["geometry"])
            assert required.area < shape(initial["requiredCoverage"]["geometry"]).area
            assert shape(updated_map["coverage"]["geometry"]).covers(required)
            path = tmp_path / "nested.gpx"
            path.write_bytes(nested)
            nested_bounds = maps_generation._bounds(
                plan_from_gpx(path, maps.coverage).cells, maps.coverage
            )
            assert [
                nested_bounds.west,
                nested_bounds.south,
                nested_bounds.east,
                nested_bounds.north,
            ] != builds[0]

        expired_at = time.time() - maps_generation.CACHE_SECONDS - 1
        os.utime(manifest, (expired_at, expired_at))
        assert client.delete(first, headers=alice).status_code == 204
        maps.generator.prune(force=True)
        assert not manifest.exists()
        assert client.get(first_download, headers=alice).status_code == 404
        assert client.get(second_download, headers=bob).content == original
        assert client.delete(second, headers=bob).status_code == 204
        with cache.hold_archive(initial_map["sha256"], len(original)):
            maps.generator.prune(force=True)
            assert filename.is_file()
        maps.generator.prune(force=True)
        assert not filename.exists()


def test_shared_corridor_prioritizes_exact_key_then_size_and_hash(tmp_path):
    maps = create_app(WebConfig(data_dir=tmp_path), start_worker=False).state.maps
    generator = maps.generator
    directory = generator.cache.directory
    directory.mkdir()

    def key_for_bounds(bbox):
        return str(bbox[0])

    candidates = []
    for west, size in [(6, 20), (7, 10), (8, 10)]:
        content = str(west).encode() * size
        sha256 = hashlib.sha256(content).hexdigest()
        (directory / f"{sha256}.zip").write_bytes(content)
        coverage = {"kind": "CORRIDOR", "bbox": [west, 44, 11, 46]}
        info = {
            "coverage": coverage,
            "packageVersion": 1,
            "_generated": True,
            "sizeBytes": size,
            "sha256": sha256,
        }
        (directory / f"{west}.json").write_text(json.dumps(info))
        candidates.append(info)
    required = box(9, 45, 10, 45.1)
    assert generator._cached_corridor(required, key_for_bounds, "6") == candidates[0]
    assert generator._cached_corridor(required, key_for_bounds, "9") == min(
        candidates, key=lambda info: (info["sizeBytes"], info["sha256"])
    )


@pytest.mark.parametrize("limit", [None, "zip_bytes", "unpacked_bytes", "dem_tiles", "seconds"])
def test_operator_region_build_uses_pinned_polygons_and_profile(tmp_path, monkeypatch, limit):
    config = WebConfig(data_dir=tmp_path)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    geometry = {
        "type": "Polygon",
        "coordinates": [[[9, 44], [11, 44], [11, 45], [10, 45], [10, 46], [9, 46], [9, 44]]],
    }
    bounds = [9, 44, 11, 46]
    tiles = {
        "N44_00_E009_00": '"one"',
        "N45_00_E009_00": '"two"',
        "N44_00_E010_00": '"three"',
    }
    manifest = {
        "regionId": "ru-kb",
        "basemap": {
            "url": "https://example.test/20260102.pmtiles",
            "version": BASEMAP_VERSION,
            "blake3": "1" * 64,
            "etag": '"basemap"',
        },
        "dem": {"origin": maps_generation.DEM_ORIGIN, "tiles": tiles},
    }
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    (snapshot / "region.geojson").write_text(json.dumps({"geometry": geometry}))
    output = tmp_path / "map-builds" / "ru-kb"
    static = config.static_dir / "assets" / "maps" / "topographic.style.json"
    style = json.loads(static.read_bytes())
    base_layers = sorted(
        {layer["source-layer"] for layer in style["layers"] if layer.get("source") == "base"}
    )
    commands = []
    fetched = {}

    def open_basemap(request, *, timeout):
        assert request.full_url == manifest["basemap"]["url"]
        assert request.get_method() == "HEAD"
        assert request.get_header("If-match") == manifest["basemap"]["etag"]
        return nullcontext(SimpleNamespace(headers={"ETag": manifest["basemap"]["etag"]}))

    def run(command, deadline, *, source=False):
        commands.append(command)
        if command[1] == "extract":
            assert command[2] == manifest["basemap"]["url"]
            extent = Path(command[4].removeprefix("--region="))
            assert json.loads(extent.read_bytes()) == geometry
            Path(command[3]).write_bytes(pmtiles(bounds, layers=base_layers))
        if command[0] == "tippecanoe":
            Path(command[2]).write_bytes(pmtiles(bounds, layers=["contours"]))

    def dem(tile, path, deadline, *, etag):
        fetched[tile] = etag
        path.write_bytes(b"synthetic DEM")

    monkeypatch.setattr(maps_generation.urllib.request, "urlopen", open_basemap)
    monkeypatch.setattr(maps_generation, "_run", run)
    monkeypatch.setattr(maps_generation, "_download_dem", dem)
    monkeypatch.setattr(maps_generation, "_contour_lines", lambda *args, **kwargs: None)
    monkeypatch.setattr(maps_generation, "_write_pinned_map_points", lambda *args: None)
    monkeypatch.setattr(maps_generation.shutil, "which", lambda command: command)
    builder = maps_generation.MapGenerator(config, output)
    if limit is not None:
        monkeypatch.setattr(
            maps_generation, "REGION_PROFILE", replace(maps_generation.REGION_PROFILE, **{limit: 0})
        )
        with pytest.raises(maps_generation.BuildError, match="MAP_LIMIT_EXCEEDED"):
            builder.build_region(snapshot, output)
        assert not list(output.iterdir())
        return

    info = builder.build_region(snapshot, output)
    package = output / f"{info['sha256']}.zip"
    assert fetched == tiles and info["demTiles"] == len(tiles)
    assert sum(command[1] == "verify" for command in commands) == 2
    assert info["coverage"] == {"kind": "REGION", "bbox": bounds, "geometry": geometry}
    assert info["packageVersion"] == 1
    assert info["sha256"] == hashlib.sha256(package.read_bytes()).hexdigest()
    assert info["sizeBytes"] == package.stat().st_size
    assert info["peakWorkBytes"] >= info["sizeBytes"]
    assert not (tmp_path / "map-regions").exists()
    assert not (tmp_path / "maps-private").exists()
    with zipfile.ZipFile(package) as archive:
        assert archive.testzip() is None
        assert info["unpackedSizeBytes"] == sum(entry.file_size for entry in archive.infolist())
        assert json.loads(archive.read("metadata.json"))["sourceManifest"] == manifest
        assert "OpenStreetMap" in archive.read("ATTRIBUTION.txt").decode()


def test_protomaps_index_selects_the_latest_compatible_global_build(isolate_map_sources):
    isolate_map_sources.extend(
        [
            {"key": "20260101.pmtiles", "version": "4.21.1", "b3sum": "a" * 64},
            {"key": "20260103.pmtiles", "version": "5.1.0", "b3sum": "b" * 64},
            {"key": "20260104-region.pmtiles", "version": BASEMAP_VERSION, "b3sum": "c" * 64},
            {"key": "20260105.pmtiles", "version": BASEMAP_VERSION, "b3sum": "invalid"},
            {"key": "20260230.pmtiles", "version": BASEMAP_VERSION, "b3sum": "e" * 64},
        ]
    )
    selected = maps_generation._latest_basemap(time.monotonic() + 10)
    assert selected == maps_generation.BasemapBuild(
        "https://build.protomaps.com/20260102.pmtiles", BASEMAP_VERSION, "1" * 64
    )
    isolate_map_sources.clear()
    with pytest.raises(maps_generation.BuildError, match="MAP_SOURCE_UNAVAILABLE"):
        maps_generation._latest_basemap(time.monotonic() + 10)


@pytest.mark.parametrize(
    ("cause", "diagnostic"),
    [
        (TimeoutError("private details"), "reason=TimeoutError http_status=None"),
        (
            HTTPError("https://example.test", 503, "private details", None, None),
            "reason=HTTPError http_status=503",
        ),
    ],
)
def test_overpass_failure_logs_stage_and_safe_cause(
    tmp_path, monkeypatch, caplog, cause, diagnostic
):
    app = create_app(WebConfig(data_dir=tmp_path / "private"), start_worker=False)

    def extract(command, deadline, *, source=False):
        assert command[1] == "extract"
        Path(command[3]).write_bytes(pmtiles([9, 44, 11, 46]))

    def fetch_map_points(client, bounds, destination):
        assert client.config.network_timeout_seconds == 60
        raise OsmManagerError(ErrorCode.OVERPASS_UNAVAILABLE, "private details") from cause

    monkeypatch.setattr(maps_generation.shutil, "which", lambda command: command)
    monkeypatch.setattr(maps_generation, "_run", extract)
    monkeypatch.setattr(maps_generation.OverpassClient, "fetch_map_points", fetch_map_points)
    caplog.set_level("INFO", logger=maps_generation.__name__)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        finish(app)
        failed = client.get(endpoint, headers=owner).json()
        assert failed["state"] == "FAILED"
        assert failed["error"] == {"code": "MAP_SOURCE_UNAVAILABLE"}
    assert "stage=protomaps_extract status=OK" in caplog.text
    assert "stage=overpass_map_points status=STARTED timeout_seconds=60" in caplog.text
    assert "stage=overpass_map_points status=FAILED" in caplog.text
    assert "upstream_code=OVERPASS_UNAVAILABLE" in caplog.text
    assert diagnostic in caplog.text
    assert "private details" not in caplog.text
    assert "https://example.test" not in caplog.text
    assert owner["Authorization"] not in caplog.text
    assert not list((tmp_path / "private").rglob("*.zip"))


@pytest.mark.parametrize("size", [45_578_379, maps_generation.DEM_TILE_BYTES + 1])
def test_dem_download_accepts_full_size_cog_but_stops_at_byte_limit(monkeypatch, size):
    remaining = size

    def read(chunk_bytes):
        nonlocal remaining
        count = min(chunk_bytes, remaining)
        remaining -= count
        return bytes(count)

    response = nullcontext(SimpleNamespace(read=read))
    monkeypatch.setattr(maps_generation.urllib.request, "urlopen", lambda *args, **kwargs: response)
    deadline = time.monotonic() + 10
    if size > maps_generation.DEM_TILE_BYTES:
        with pytest.raises(maps_generation.BuildError, match="MAP_LIMIT_EXCEEDED"):
            maps_generation._download_dem("N44_00_E010_00", Path(os.devnull), deadline)
    else:
        maps_generation._download_dem("N44_00_E010_00", Path(os.devnull), deadline)
    assert remaining == 0


@pytest.mark.parametrize(
    "gpx",
    [
        b"<gpx><rte></rte></gpx>",
        b"<gpx><rte><rtept lat='45' lon='10'/><rtept lat='45' lon='10'/></rte></gpx>",
        GPX.replace(b"45.001", b"nan"),
        GPX.replace(b"45.001", b"90.001"),
        GPX.replace(b"</gpx>", b"<trk/></gpx>"),
        GPX.replace(b"</gpx>", b"<rte/></gpx>"),
        b"<!DOCTYPE gpx>" + GPX,
        ("<!DOCTYPE gpx>" + GPX.decode()).encode("utf-16"),
        GPX[:-1],
    ],
)
def test_rejected_gpx_leaves_no_upload(tmp_path, gpx):
    app = create_app(WebConfig(data_dir=tmp_path / "private"), start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        invalid = client.put(endpoint, headers=owner, content=gpx)
        assert invalid.status_code == 422
        assert invalid.json() == {"error": {"code": "INVALID_GPX"}}
        assert client.get(endpoint, headers=owner).status_code == 404
    assert not list(app.state.maps.store.root.glob("upload-*"))


def test_generated_rectangle_budget_counts_the_planner_cells_before_rounding():
    corners = (CellId(zoom=12, x=2152, y=1476), CellId(zoom=12, x=2154, y=1478))
    config = replace(
        OsmManagerConfig.defaults(), maximum_ensure_cells=9, maximum_cells_per_overpass_request=8
    )
    bounds = maps_generation._bounds(corners, config)
    assert bounds.west < bounds.east and bounds.south < bounds.north
    with pytest.raises(maps_generation.BuildError, match="MAP_LIMIT_EXCEEDED"):
        maps_generation._bounds(corners, replace(config, maximum_ensure_cells=8))


def test_streaming_and_point_count_boundaries(tmp_path):
    app = create_app(WebConfig(data_dir=tmp_path / "private"), start_worker=False)
    padding = b" " * (GPX_LIMIT_BYTES - len(GPX))
    with TestClient(app, base_url=ORIGIN) as client:
        accepted = client.put(map_endpoint(), headers=headers(), content=iter((GPX, padding)))
        assert accepted.status_code == 202
        assert accepted.json()["gpxSha256"] == hashlib.sha256(GPX + padding).hexdigest()
        oversized = client.put(
            map_endpoint(), headers=headers(), content=iter((GPX, padding, b" "))
        )
        assert oversized.status_code == 413
        assert oversized.json() == {"error": {"code": "GPX_TOO_LARGE"}}

        vertex = b"<rtept lat='45' lon='10'/>"
        exact = GPX.replace(vertex, vertex * (GPX_MAX_POINTS - 1))
        assert client.put(map_endpoint(), headers=headers(), content=exact).status_code == 202
        beyond = client.put(
            map_endpoint(), headers=headers(), content=exact.replace(b"<rte>", b"<rte>" + vertex)
        )
        assert beyond.status_code == 422
        assert beyond.json() == {"error": {"code": "GPX_TOO_MANY_POINTS"}}
    assert not list(app.state.maps.store.root.glob("*.part"))


def test_wrong_media_type_and_future_clock_are_rejected(tmp_path):
    app = create_app(WebConfig(data_dir=tmp_path / "private"), start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        invalid = client.put(
            endpoint, headers={**owner, "Content-Type": "application/gpx+xml"}, content=GPX
        )
        assert invalid.status_code == 415
        assert invalid.json() == {"error": {"code": "UNSUPPORTED_MEDIA_TYPE"}}
        future = (datetime.now(UTC) + timedelta(minutes=6)).isoformat()
        invalid = client.put(
            endpoint, headers={**owner, "X-Preparation-Requested-At": future}, content=GPX
        )
        assert invalid.status_code == 400
        assert invalid.json() == {"error": {"code": "INVALID_REQUEST"}}


def test_parallel_replays_reserve_once_and_have_a_separate_budget_from_fit(tmp_path):
    config = WebConfig(data_dir=tmp_path / "private", maps_max_pending_jobs=1, max_pending_jobs=1)
    app = create_app(config, start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client, ThreadPoolExecutor(max_workers=2) as pool:
        start = threading.Barrier(2)

        def submit():
            start.wait(timeout=5)
            return client.put(endpoint, headers=owner, content=GPX)

        pending = [pool.submit(submit) for _ in range(2)]
        results = [request.result(timeout=5) for request in pending]
        assert sorted(result.status_code for result in results) == [200, 202]
        assert results[0].json() == results[1].json()
        assert len(list(app.state.maps.store.root.glob("*.gpx"))) == 1
        limit = client.put(map_endpoint(), headers=headers(), content=GPX)
        assert limit.status_code == 429
        assert limit.json() == {"error": {"code": "RATE_LIMITED"}}
        assert limit.headers["retry-after"] == "5"
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 200

        browser = {"X-WarpBuster-Request": "1", "Origin": ORIGIN}
        assert client.get("/api/session", headers=browser).status_code == 200
        fixture = tmp_path / "fit"
        fixture.mkdir()
        original, _ = _repairable_fixture(fixture)
        queued_fit = client.post(
            "/api/jobs",
            headers={**browser, "X-WarpBuster-Upload-ID": str(uuid4())},
            files={"activity": ("original.fit", original.read_bytes())},
        )
        assert queued_fit.status_code == 202


def test_deleted_or_expired_work_cannot_publish_and_a_stale_put_cannot_resurrect_it(
    tmp_path, monkeypatch
):
    root = tmp_path / "private"
    publish_region(root)
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    maps = app.state.maps
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(maps_store, "time", clock)
    removed, expiring, owner = map_endpoint(), map_endpoint(), headers()
    with TestClient(app, base_url=ORIGIN) as client:
        for path in (removed, expiring):
            assert client.put(path, headers=owner, content=GPX).status_code == 202
        deleted_job = maps.store.claim()
        assert client.get(removed, headers=owner).json()["state"] == "RUNNING"
        assert client.delete(removed, headers=owner).status_code == 204
        maps.process(deleted_job)
        assert client.get(removed + "/artifacts/map", headers=owner).status_code == 404
        assert client.put(removed, headers=owner, content=GPX).json() == {
            "error": {"code": "REQUEST_DELETED"}
        }

        expiring_job = maps.store.claim()
        original_select = maps.catalog.select

        def expire_during_publication(geometry, **capabilities):
            nonlocal now
            now = expiring_job["expires"] + 1
            return original_select(geometry, **capabilities)

        monkeypatch.setattr(maps.catalog, "select", expire_during_publication)
        maps.process(expiring_job)
        assert client.get(expiring, headers=owner).status_code == 404
        for path in (removed, expiring):
            ended = client.put(path, headers=owner, content=GPX)
            assert ended.status_code == 410
            assert ended.json() == {"error": {"code": "REQUEST_EXPIRED"}}
        maps.store.expire()
        assert not list(maps.store.root.glob("*.gpx"))
        assert maps.store.claim() is None
        for path in (removed, expiring):
            assert client.put(path, headers=owner, content=GPX).json() == {
                "error": {"code": "REQUEST_EXPIRED"}
            }


def test_worker_recovers_an_interrupted_preparation(tmp_path):
    root = tmp_path / "private"
    publish_region(root)
    config = WebConfig(data_dir=root, worker_poll_seconds=0.01)
    first = create_app(config, start_worker=False)
    endpoint, owner = map_endpoint(), headers()
    with TestClient(first, base_url=ORIGIN) as client:
        assert client.put(endpoint, headers=owner, content=GPX).status_code == 202
        assert first.state.maps.store.claim() is not None
        assert client.get(endpoint, headers=owner).json()["state"] == "RUNNING"

    directory = first.state.maps.store.root
    orphan = directory / "upload-orphan.part"
    orphan.write_bytes(b"partial")
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = client.get(endpoint, headers=owner).json()
            if status["state"] in {"READY", "FAILED"} and not list(directory.glob("upload-*")):
                break
            time.sleep(0.01)
        assert status["state"] == "READY"
        assert not list(directory.glob("upload-*"))
        assert client.get(status["map"]["downloadPath"], headers=owner).status_code == 200


def test_scalar_serves_the_documented_gpx_exchange_with_a_scoped_browser_policy(tmp_path):
    root = tmp_path / "private"
    published_zip = publish_region(root).read_bytes()
    app = create_app(WebConfig(data_dir=root), start_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        entry = client.get(f"{BASE}/docs", follow_redirects=False)
        assert entry.status_code == 302
        assert entry.headers["location"] == "/api/docs?section=maps"
        assert "cdn.jsdelivr.net" not in entry.headers["content-security-policy"]
        page = client.get(entry.headers["location"])
        spec_response = client.get(f"{BASE}/openapi.json")
        assert page.status_code == spec_response.status_code == 200
        regional = spec_response.json()["paths"]
        actual_methods = {}
        for route in app.state.maps.routes():
            if route.path.startswith(("/regions", "/preparations")):
                actual_methods.setdefault(route.path, set()).update(route.methods)
        assert {
            path: {method.upper() for method in operations if method != "parameters"}
            for path, operations in regional.items()
        } == actual_methods
        assert {
            (path, method)
            for path, operations in regional.items()
            for method, operation in operations.items()
            if method != "parameters" and operation.get("x-scalar-ignore")
        } == {
            ("/preparations/{id}", "head"),
            ("/regions", "head"),
            ("/regions/search", "head"),
            ("/regions/{regionId}/versions/{regionVersion}", "head"),
            ("/regions/{regionId}/versions/{regionVersion}/preview/{digest}.webp", "head"),
        }
        for path, operations in regional.items():
            for method, operation in operations.items():
                if method == "parameters":
                    continue
                assert operation.get("security") == ([] if path.startswith("/regions") else None)
                if method == "head":
                    assert all(
                        "content" not in response for response in operation["responses"].values()
                    )
        listing = regional["/regions"]["get"]
        assert {parameter["name"] for parameter in regional["/regions"]["parameters"]} == {
            "q",
            "X-Maps-Coverage",
            "X-Maps-Region-Profile",
        }
        search = regional["/regions/search"]["get"]
        assert search["operationId"] != listing["operationId"]
        assert {parameter["name"] for parameter in regional["/regions/search"]["parameters"]} == {
            "q",
            "X-Maps-Coverage",
            "X-Maps-Region-Profile",
        }
        for endpoint in ("/regions", "/regions/search"):
            for parameter in regional[endpoint]["parameters"]:
                if parameter["in"] == "header":
                    assert not parameter["required"]
                    assert parameter["example"] == REGION_HEADERS[parameter["name"]]
                    assert parameter["x-disabled"] is False
                elif endpoint == "/regions":
                    assert "example" not in parameter and "examples" not in parameter["schema"]
        assert listing["responses"]["200"]["headers"]["Vary"]
        assert "get" in regional["/regions/{regionId}/versions/{regionVersion}"]
        schemas = spec_response.json()["components"]["schemas"]
        assert "coverage" not in schemas["CatalogRegion"]["properties"]
        assert "detailsUrl" in schemas["CatalogRegion"]["required"]
        for endpoint in ("/regions/{digest}.zip", "/preparations/{id}/artifacts/map"):
            archive = regional[endpoint]
            head = archive["head"]["responses"]["200"]["headers"]
            assert set(head) == {"Accept-Ranges", "Content-Length", "ETag", "Last-Modified"}
            get = archive["get"]["responses"]
            assert set(get["206"]["headers"]) == {*head, "Content-Range"}
            assert "Content-Range" in get["416"]["headers"]
        assert "sha384-" in page.text and 'crossorigin="anonymous"' in page.text
        assert page.headers["referrer-policy"] == "no-referrer"
        policy = page.headers["content-security-policy"]
        bundle = re.search(r'src="(https://cdn\.jsdelivr\.net/[^"]+)"', page.text)
        assert bundle is not None
        assert f"script-src 'self' {bundle[1]};" in policy and "connect-src 'self'" in policy
        assert "cdn.jsdelivr.net" not in spec_response.headers["content-security-policy"]
        assert "cdn.jsdelivr.net" not in client.get("/fix").headers["content-security-policy"]
        assert 'href="/api/maps/v1/openapi.json" data-openapi="maps"' in page.text
        assert client.get("/assets/api-docs.js").status_code == 200

        assert spec_response.headers["content-type"] == "application/json"
        spec = spec_response.json()
        assert spec["servers"] == [{"url": BASE}]
        assert spec["security"] == [{"bearerAuth": []}]
        documents = spec["paths"]
        ready = documents["/preparations/{id}"]["get"]["responses"]["200"]["content"]
        example = ready["application/json"]["examples"]["ready"]["value"]
        assert example["map"]["styleVersion"] == maps_generation.STYLE_VERSION
        assert example["map"]["coverage"]["kind"] == "CORRIDOR"
        assert example["map"]["coverage"]["geometry"]["type"] == "Polygon"
        assert example["requiredCoverage"]["geometry"]["type"] == "Polygon"
        assert example["corridorPolicy"] == CORRIDOR_POLICY
        media = documents["/preparations/{id}"]["put"]["requestBody"]["content"]
        gpx = media["application/xml"]["examples"]["route"]["value"].encode()
        endpoint, owner = map_endpoint(), headers()
        assert client.put(endpoint, headers=owner, content=gpx).status_code == 202
        finish(app)
        status = client.get(endpoint, headers=owner).json()
        assert status["gpxSha256"] == hashlib.sha256(gpx).hexdigest()
        assert client.get(status["map"]["downloadPath"], headers=owner).content == published_zip
        (row,) = client.get(f"{BASE}/regions").json()["regions"]
        for url in (
            endpoint,
            status["map"]["downloadPath"],
            f"{BASE}/regions",
            f"{BASE}/regions/search?q=Pilot",
            row["detailsUrl"],
            row["url"],
        ):
            response = client.head(url, headers=owner if "/preparations/" in url else {})
            assert response.status_code == 200 and response.content == b""
