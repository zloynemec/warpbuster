"""Render a small Web Mercator overview from the version's pinned basemap."""

import gzip
import io
import math
import subprocess
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
from google.protobuf.message import DecodeError
from mapbox_vector_tile import decode
from PIL import Image, ImageDraw, ImageFont
from shapely import get_parts, transform
from shapely.affinity import affine_transform
from shapely.geometry import box, shape
from warpbuster_osm_manager.coverage import WEB_MERCATOR_MAX_LATITUDE
from warpbuster_osm_manager.models import BoundingBox

from ..maps_catalog import read_pmtiles_metadata
from ..maps_generation import BasemapBuild, BuildError, _osm_timestamp, extract_basemap

WIDTH, HEIGHT = 768, 512
SUPERSAMPLE = 2
HALF_WORLD = math.pi * 6_378_137
FRAME_PADDING = 0.21  # Leave a little context on both sides of the region.
MAX_SOURCE_ZOOM = 12
MAX_IMAGE_BYTES = 256 * 1024
TIMEOUT_SECONDS = 90
ATTRIBUTION = "© OpenStreetMap contributors (ODbL) · Protomaps"
LAND = {
    "wood": "#d8e6d5",
    "grassland": "#e5ecdc",
    "glacier": "#e3edf0",
    "bare_rock": "#e8e2d9",
    "residential": "#e9dfd3",
}
ROADS = {"highway": 3, "major_road": 2, "medium_road": 1}
LAYERS = {"landuse", "water", "roads", "places"}


def project(lon, lat):
    lat = np.clip(lat, -WEB_MERCATOR_MAX_LATITUDE, WEB_MERCATOR_MAX_LATITUDE)
    return HALF_WORLD * lon / 180, HALF_WORLD * np.arcsinh(np.tan(np.radians(lat))) / math.pi


def _unproject(x, y):
    return 180 * x / HALF_WORLD, math.degrees(math.atan(math.sinh(math.pi * y / HALF_WORLD)))


def _frame(bounds):
    west, south, east, north = bounds
    step = (1 + FRAME_PADDING) * max((east - west) / WIDTH, (north - south) / HEIGHT)

    def center(low, high, size):
        span = min(2 * HALF_WORLD, size * step)
        start = min(HALF_WORLD - span, max(-HALF_WORLD, (low + high - span) / 2))
        return start, start + span

    left, right = center(west, east, WIDTH)
    bottom, top = center(south, north, HEIGHT)
    return left, bottom, right, top


def _features(path, frame, zoom, deadline):
    west, south, east, north = frame
    count = 2**zoom
    tile_width = 2 * HALF_WORLD / count

    def tile_index(value):
        return min(count - 1, max(0, math.floor(value / tile_width)))

    for x in range(tile_index(west + HALF_WORLD), tile_index(east + HALF_WORLD) + 1):
        for y in range(tile_index(HALF_WORLD - north), tile_index(HALF_WORLD - south) + 1):
            data = subprocess.run(
                ["pmtiles", "tile", str(path), str(zoom), str(x), str(y)],
                check=True,
                capture_output=True,
                timeout=max(0.01, deadline - time.monotonic()),
            ).stdout
            if not data:
                continue
            if data.startswith(b"\x1f\x8b"):
                data = gzip.decompress(data)
            for name, layer in decode(data, default_options={"y_coord_down": True}).items():
                if name not in LAYERS:
                    continue
                unit = tile_width / layer["extent"]
                matrix = [
                    unit,
                    0,
                    0,
                    -unit,
                    x * tile_width - HALF_WORLD,
                    HALF_WORLD - y * tile_width,
                ]
                for feature in layer["features"]:
                    yield (
                        name,
                        feature["properties"],
                        affine_transform(shape(feature["geometry"]), matrix),
                    )


def _font(size):
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size * SUPERSAMPLE)
    except OSError:
        mac_font = Path("/System/Library/Fonts/Supplemental/Arial.ttf")
        if not mac_font.is_file():
            raise
        return ImageFont.truetype(str(mac_font), size * SUPERSAMPLE)


def _render(region, frame, features):
    width, height = WIDTH * SUPERSAMPLE, HEIGHT * SUPERSAMPLE
    west, south, east, north = frame
    x_scale, y_scale = width / (east - west), height / (north - south)
    size = (width, height)
    image = Image.new("RGB", size, "#f4f0e7")
    draw = ImageDraw.Draw(image)
    grouped = defaultdict(list)
    for layer, props, geometry in features:
        geometry = affine_transform(
            geometry, [x_scale, 0, 0, -y_scale, -west * x_scale, north * y_scale]
        )
        grouped[layer].extend((props, part) for part in get_parts(geometry))

    def mask_for(polygon):
        mask = Image.new("L", size)
        area = ImageDraw.Draw(mask)
        area.polygon(list(polygon.exterior.coords), fill=255)
        for ring in polygon.interiors:
            area.polygon(list(ring.coords), fill=0)
        return mask

    def fill(part, color):
        if part.interiors:
            image.paste(color, mask=mask_for(part))
        else:
            draw.polygon(list(part.exterior.coords), fill=color)

    for props, part in grouped["landuse"]:
        color = LAND.get(props.get("kind"))
        if color and part.geom_type == "Polygon":
            fill(part, color)
    for props, part in grouped["water"]:
        if part.geom_type == "Polygon":
            fill(part, "#9ecde0")
        elif part.geom_type == "LineString" and props.get("kind") in {"river", "canal"}:
            draw.line(list(part.coords), fill="#7ebed8", width=2 * SUPERSAMPLE)
    for props, part in sorted(grouped["roads"], key=lambda item: ROADS.get(item[0].get("kind"), 0)):
        weight = ROADS.get(props.get("kind"))
        if weight and part.geom_type == "LineString":
            draw.line(list(part.coords), fill="#ca9d62", width=(weight + 1) * SUPERSAMPLE)
            draw.line(list(part.coords), fill="#fff7de", width=weight * SUPERSAMPLE)

    pixels = affine_transform(region, [x_scale, 0, 0, -y_scale, -west * x_scale, north * y_scale])
    overlay = Image.new("RGB", size, "#54a39a")
    for polygon in get_parts(pixels):
        image.paste(overlay, mask=mask_for(polygon).point(lambda value: value * 0.13))
        for ring in (polygon.exterior, *polygon.interiors):
            draw.line(list(ring.coords), fill="#fffdf5", width=4 * SUPERSAMPLE, joint="curve")
            draw.line(list(ring.coords), fill="#247b72", width=2 * SUPERSAMPLE, joint="curve")

    font, small = _font(15), _font(12)
    label_margin = 6 * SUPERSAMPLE
    attribution = draw.textbbox(
        (width - label_margin, height - label_margin),
        ATTRIBUTION,
        font=small,
        anchor="rb",
        stroke_width=2,
    )
    occupied = [box(*attribution).buffer(label_margin, join_style="mitre")]
    canvas = box(0, 0, width, height)
    seen = set()
    for props, point in sorted(grouped["places"], key=_place_rank):
        name = props.get("name:ru") or props.get("name")
        if not name or name in seen or point.geom_type != "Point" or point.is_empty:
            continue
        if props.get("kind_detail") not in {"city", "town", "village", "hamlet"}:
            continue
        face = font if props["kind_detail"] in {"city", "town"} else small
        x, y = point.x, point.y
        pos = (x + 5 * SUPERSAMPLE, y)
        _, top, right, bottom = draw.textbbox(pos, name, font=face, anchor="lm", stroke_width=2)
        label = box(x - label_margin, top, right, bottom).buffer(label_margin, join_style="mitre")
        if not canvas.covers(label) or any(label.intersects(r) for r in occupied):
            continue
        seen.add(name)
        occupied.append(label)
        radius = 3 * SUPERSAMPLE
        draw.ellipse(
            (x - radius, y - radius, x + radius, y + radius),
            fill="#405755",
            outline="#fffdf5",
            width=SUPERSAMPLE,
        )
        draw.text(
            pos, name, font=face, anchor="lm", fill="#243635", stroke_width=2, stroke_fill="#fffdf5"
        )
    draw.rectangle(
        (attribution[0] - label_margin, attribution[1] - label_margin, width, height),
        fill="#fffdf5",
    )
    draw.text(
        (width - label_margin, height - label_margin),
        ATTRIBUTION,
        font=small,
        anchor="rb",
        fill="#3b4e49",
    )

    output = io.BytesIO()
    image.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS).save(output, "WEBP", quality=84)
    content = output.getvalue()
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError("regional preview exceeds the image size limit")
    return content


def _place_rank(item):
    props, _ = item
    return (
        {"city": 0, "town": 1, "village": 2, "hamlet": 3}.get(props.get("kind_detail"), 4),
        -props.get("population", 0),
        props.get("name:ru") or props.get("name") or "",
    )


def render_preview(coverage, basemap, work):
    source = BasemapBuild(basemap["url"], basemap["version"], basemap["blake3"], basemap["etag"])
    region = shape(coverage["geometry"]) if "geometry" in coverage else box(*coverage["bbox"])
    projected = transform(region, project, interleaved=False)
    frame = _frame(projected.bounds)
    west, south = _unproject(*frame[:2])
    east, north = _unproject(*frame[2:])
    bounds = BoundingBox(west, south, east, north)
    extent = f"--bbox={west},{south},{east},{north}"
    zoom = min(
        MAX_SOURCE_ZOOM,
        max(
            0,
            math.floor(
                math.log2(
                    2
                    * HALF_WORLD
                    / max((frame[2] - frame[0]) / WIDTH, (frame[3] - frame[1]) / HEIGHT)
                    / 256
                )
            ),
        ),
    )
    deadline = time.monotonic() + TIMEOUT_SECONDS
    tiles = work / "preview.pmtiles"
    try:
        extract_basemap(source, tiles, extent, zoom, zoom, deadline)
        size = tiles.stat().st_size
        with tiles.open("rb") as stream:
            metadata = read_pmtiles_metadata(stream, size, bounds)
        if metadata.get("version") != source.version or not _osm_timestamp(metadata):
            raise ValueError("regional preview basemap differs from the pinned source")
        content = _render(projected, frame, _features(tiles, frame, zoom, deadline))
    except (BuildError, DecodeError, subprocess.SubprocessError) as error:
        raise ValueError(f"cannot build regional preview: {error}") from error
    return {
        "contentType": "image/webp",
        "width": WIDTH,
        "height": HEIGHT,
        "sizeBytes": len(content),
        "bbox": frame,
        "projection": "EPSG:3857",
        "attribution": ATTRIBUTION,
    }, content
