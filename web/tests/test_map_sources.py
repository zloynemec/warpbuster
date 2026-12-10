"""Local, checksummed inputs for the operator's regional preparation command."""

import hashlib
import io
import json
import time
from pathlib import Path

import osmium
import pytest
from shapely.geometry import box
from warpbuster_osm_manager.models import BoundingBox
from warpbuster_web.admin import map_sources
from warpbuster_web.admin.__main__ import main
from warpbuster_web.maps_generation import _write_map_points, _write_pinned_map_points

OSM_VERSION = "2026-12-08T22:21:00Z"


def _polygon(west, south, east, north):
    return {
        "type": "Polygon",
        "coordinates": [
            [[west, south], [east, south], [east, north], [west, north], [west, south]]
        ],
    }


def _write_boundary(path, key, value, geometry):
    feature = {"type": "Feature", "properties": {key: value}, "geometry": geometry}
    path.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}))
    return feature


def _fixture(tmp_path, *, outside=False):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    district = inputs / "district.geojson"
    _write_boundary(district, "osmElement", "relation/389344", _polygon(0, 0, 2, 2))
    region = inputs / "boundaries.geojson"
    feature = _write_boundary(region, "shapeISO", "RU-KB", _polygon(0, 0, 3 if outside else 1, 1))
    osm = inputs / "source.osm.pbf"
    header = osmium.io.Header()
    header.set("osmosis_replication_timestamp", OSM_VERSION)
    with osmium.SimpleWriter(osm, header=header) as writer:
        writer.add_node(osmium.osm.mutable.Node(id=1, location=(0.2, 0.3)))
        writer.add_node(osmium.osm.mutable.Node(id=2, location=(0.5, 0.6)))
        writer.add_way(
            osmium.osm.mutable.Way(id=3, nodes=[1, 2], tags={"highway": "path", "name:ru": "Тропа"})
        )
    sources = {}
    for role, path in (("district", district), ("region", region), ("osm", osm)):
        raw = path.read_bytes()
        sources[role] = {
            "filename": path.name,
            "url": f"https://example.test/{path.name}",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "sizeBytes": len(raw),
        }
    sources["osm"]["version"] = OSM_VERSION
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "regionId": "ru-kb",
                "shapeISO": "RU-KB",
                "districtOsmElement": "relation/389344",
                "sources": sources,
            }
        )
    )
    args = [
        "--data-dir",
        str(tmp_path / "data"),
        "prepare-map-sources",
        "--manifest",
        str(manifest),
        "--source-dir",
        str(inputs),
    ]
    return args, feature, region


def test_prepare_retains_geometry_and_named_osm_way_on_replay(tmp_path, capsys):
    args, feature, original = _fixture(tmp_path)
    assert main(args) == 0
    first = json.loads(capsys.readouterr().out)
    path = Path(first["path"])
    assert first["regionId"] == "ru-kb" and path.name == first["sha256"]
    assert json.loads((path / "region.geojson").read_bytes()) == feature
    ways = [
        (obj.tags["name:ru"], [(node.lon, node.lat) for node in obj.nodes])
        for obj in osmium.FileProcessor(path / "source.osm.pbf").with_locations()
        if obj.is_way()
    ]
    assert ways == [("Тропа", [(0.2, 0.3), (0.5, 0.6)])]
    original.unlink()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == first

    pbf = path / "source.osm.pbf"
    pbf.write_bytes(b"\x00" * pbf.stat().st_size)
    assert main(args) == 2
    assert "SHA-256 mismatch" in json.loads(capsys.readouterr().out)["error"]


def test_volcano_on_region_boundary_is_a_summit_in_both_source_formats(tmp_path):
    tags = {"natural": "volcano", "name:ru": "Вулкан", "ele": "4100"}
    pbf = tmp_path / "source.osm.pbf"
    with osmium.SimpleWriter(pbf) as writer:
        writer.add_node(osmium.osm.mutable.Node(id=1, location=(0, 0.5), tags=tags))
    xml = tmp_path / "source.osm"
    xml.write_text(
        '<osm><node id="1" lon="0" lat="0.5">'
        '<tag k="natural" v="volcano"/><tag k="name:ru" v="Вулкан"/><tag k="ele" v="4100"/>'
        '</node></osm>'
    )

    pbf_summits, xml_summits, trail_points = io.StringIO(), io.StringIO(), io.StringIO()
    _write_pinned_map_points(pbf, box(0, 0, 1, 1), pbf_summits, trail_points, time.monotonic() + 10)
    _write_map_points(xml, BoundingBox(0, 0, 1, 1), xml_summits, trail_points)

    assert json.loads(pbf_summits.getvalue()) == json.loads(xml_summits.getvalue()) == {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [0, 0.5]},
        "properties": {"name:ru": "Вулкан", "ele": "4100"},
    }
    assert not trail_points.getvalue()


def test_publish_cli_indexes_the_prepared_osm_pbf(tmp_path, capsys):
    from warpbuster_web.region_catalog import MapCatalog
    from web.tests.test_maps_api import catalog_fixture

    _fixture(tmp_path)
    entry, package = catalog_fixture(tmp_path / "package", bounds=[0, 0, 1, 1])
    entry["id"] = "ru-kb"
    publication = tmp_path / "publication.json"
    publication.write_text(json.dumps(entry))
    data = tmp_path / "data"
    assert (
        main(
            [
                "--data-dir",
                str(data),
                "publish-region",
                "--manifest",
                str(publication),
                "--archive",
                str(package),
                "--source-manifest",
                str(tmp_path / "manifest.json"),
                "--source-dir",
                str(tmp_path / "inputs"),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["regionVersion"] == 1
    (result,) = MapCatalog(data / "map-regions").search("троп")
    assert result["matchedName"] == "Тропа"


def test_prepare_can_download_pinned_sources(tmp_path, monkeypatch, capsys):
    args, _, original = _fixture(tmp_path)
    requested = []

    def open_source(request, *, timeout):
        requested.append(request.full_url)
        return (original.parent / request.full_url.rsplit("/", 1)[-1]).open("rb")

    monkeypatch.setattr(map_sources.urllib.request, "urlopen", open_source)
    assert main(args[:-2]) == 0
    assert requested == [
        "https://example.test/district.geojson",
        "https://example.test/boundaries.geojson",
        "https://example.test/source.osm.pbf",
    ]
    assert json.loads(capsys.readouterr().out)["status"] == "ready"


@pytest.mark.parametrize("failure", ["outside", "checksum"])
def test_prepare_rejects_bad_inputs_without_publishing(tmp_path, capsys, failure):
    args, _, region = _fixture(tmp_path, outside=failure == "outside")
    if failure == "checksum":
        region.write_bytes(region.read_bytes().replace(b"RU-KB", b"RU-XX"))
    assert main(args) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert ("covered by the district" if failure == "outside" else "SHA-256 mismatch") in error
    assert not list((tmp_path / "data" / "map-sources" / "ru-kb").iterdir())
