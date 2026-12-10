"""GPX-to-offline-map HTTP service; all map bytes come from the published catalog."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkstemp
from urllib.parse import parse_qsl
from uuid import UUID

from shapely import transform as transform_shape
from shapely.affinity import translate
from shapely.geometry import LineString, box, mapping
from shapely.ops import unary_union
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from warpbuster.gpx.course import (
    GpxCoursePointLimitError,
    GpxCourseReadError,
    read_gpx_course,
)
from warpbuster_osm_manager.config import OsmManagerConfig
from warpbuster_osm_manager.coverage import (
    validate_line_lengths,
    validated_point,
)
from warpbuster_osm_manager.errors import InvalidInputError, RequestLimitError

from .maps_catalog import REGION_ID, SHA256, PackageUnavailable
from .maps_generation import BuildError, MapGenerator
from .maps_store import MapsError, MapsStore
from .region_catalog import MapCatalog, client_compatible
from .store import valid_token
from .worker import run_queue

LOG = logging.getLogger(__name__)
MAPS_PREFIX = "/api/maps/v1"
GPX_LIMIT_BYTES = 20 * 1024 * 1024
GPX_MAX_POINTS = 100_000
REQUEST_WINDOW_SECONDS = 24 * 60 * 60
MAX_FUTURE_SECONDS = 5 * 60
REQUESTED_AT = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt]([0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.([0-9]+))?(?:[Zz]|\+00:00)"
)
BYTE_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.IGNORECASE)
REGIONS_QUERY_LENGTH = 120
REGIONS_VARY = "X-Maps-Coverage, X-Maps-Region-Profile"
REGION_PREVIEW_CACHE_CONTROL = "public, max-age=604800, immutable"
INVALID_PERCENT = re.compile(rb"%(?![0-9a-fA-F]{2})")
REGION_VERSION = re.compile(r"[1-9][0-9]{0,18}")
CORRIDOR_BUFFER_M = 1000
CORRIDOR_ARC_SEGMENTS = 64
CORRIDOR_ALGORITHM = "wgs84-aeqd-round-v1"
CORRIDOR_POLICY = {
    "id": f"{CORRIDOR_ALGORITHM}:{CORRIDOR_BUFFER_M}m:{CORRIDOR_ARC_SEGMENTS}",
    "algorithmVersion": CORRIDOR_ALGORITHM,
    "bufferMeters": CORRIDOR_BUFFER_M,
    "arcSegmentsPerQuadrant": CORRIDOR_ARC_SEGMENTS,
}
REGION_SUMMARY_FIELDS = (
    "id",
    "name",
    "description",
    "regionVersion",
    "regionType",
    "parentRegionId",
    "regionName",
    "packageVersion",
    "sizeBytes",
    "unpackedSizeBytes",
    "sha256",
    "matchedName",
)


def _region_links(entry):
    return {
        "detailsUrl": f"{MAPS_PREFIX}/regions/{entry['id']}/versions/{entry['regionVersion']}",
        "url": f"{MAPS_PREFIX}/regions/{entry['sha256']}.zip",
    }


def _region_version(request):
    region_id, version = request.path_params["regionId"], request.path_params["regionVersion"]
    if not REGION_ID.fullmatch(region_id) or not REGION_VERSION.fullmatch(version):
        raise MapsError(404, "NOT_FOUND")
    return region_id, version


def _region_query(request):
    raw = request.scope["query_string"]
    try:
        if INVALID_PERCENT.search(raw):
            raise ValueError
        query = [
            value
            for key, value in parse_qsl(
                raw.decode("utf-8"), keep_blank_values=True, errors="strict"
            )
            if key == "q"
        ]
    except ValueError:
        raise MapsError(400, "INVALID_REQUEST") from None
    if len(query) > 1 or (query and len(query[0]) > REGIONS_QUERY_LENGTH):
        raise MapsError(400, "INVALID_REQUEST")
    return query[0] if query else ""


def _client_capabilities(request):
    return (
        request.headers.getlist("x-maps-coverage") == ["geojson"],
        request.headers.getlist("x-maps-region-profile") == ["extended-v1"],
    )


def maps_error_response(error):
    code = (
        error.detail
        if isinstance(error, MapsError)
        else ("NOT_FOUND" if error.status_code == 404 else "INVALID_REQUEST")
    )
    return JSONResponse({"error": {"code": code}}, error.status_code, headers=error.headers)


def _identity(request):
    authorization = request.headers.getlist("authorization")
    scheme, _, token = authorization[0].partition(" ") if len(authorization) == 1 else ("", "", "")
    if scheme.lower() != "bearer" or not valid_token(token):
        raise MapsError(404, "NOT_FOUND")
    secret = base64.urlsafe_b64decode(token + "=")
    if base64.urlsafe_b64encode(secret).decode().rstrip("=") != token:
        raise MapsError(404, "NOT_FOUND")
    uid = request.path_params["id"]
    try:
        canonical = str(UUID(uid))
    except ValueError:
        raise MapsError(404, "NOT_FOUND") from None
    if canonical != uid.lower():
        raise MapsError(404, "NOT_FOUND")
    return canonical, hashlib.sha256(secret).hexdigest()


def _requested_at(request):
    values = request.headers.getlist("x-preparation-requested-at")
    match = REQUESTED_AT.fullmatch(values[0]) if len(values) == 1 else None
    if match is None:
        raise MapsError(400, "INVALID_REQUEST")
    day, clock, fraction = match.groups()
    canonical = f"{day}T{clock}"
    if fraction and (fraction := fraction.rstrip("0")):
        canonical += "." + fraction
    canonical += "Z"
    try:
        timestamp = datetime.fromisoformat(canonical).timestamp()
    except ValueError, OverflowError, OSError:
        raise MapsError(400, "INVALID_REQUEST") from None
    if timestamp > time.time() + MAX_FUTURE_SECONDS:
        raise MapsError(400, "INVALID_REQUEST")
    return canonical, timestamp + REQUEST_WINDOW_SECONDS


def _validate_gpx(path):
    try:
        return read_gpx_course(path, maximum_points=GPX_MAX_POINTS)
    except GpxCoursePointLimitError:
        raise MapsError(422, "GPX_TOO_MANY_POINTS") from None
    except GpxCourseReadError:
        raise MapsError(422, "INVALID_GPX") from None


def required_corridor(line):
    """Buffer the continuous GPX line in meters and return its WGS84 geometry."""
    from rasterio.crs import CRS
    from rasterio.warp import transform

    start = line[0]
    lon0, lat0 = start.longitude, start.latitude
    local = CRS.from_proj4(f"+proj=aeqd +lon_0={lon0} +lat_0={lat0} +datum=WGS84 +units=m")
    longitude, latitude = zip(*((p.longitude, p.latitude) for p in line), strict=True)
    x, y = transform("EPSG:4326", local, longitude, latitude)
    buffered = LineString(zip(x, y, strict=True)).buffer(
        CORRIDOR_BUFFER_M, quad_segs=CORRIDOR_ARC_SEGMENTS
    )

    def unwrapped_wgs84(x, y):
        longitudes, latitudes = transform(local, "EPSG:4326", x, y)
        longitudes = [lon0 + (longitude - lon0 + 180) % 360 - 180 for longitude in longitudes]
        return longitudes, latitudes

    geometry = transform_shape(buffered, unwrapped_wgs84, interleaved=False)
    west, _, east, _ = geometry.bounds
    if west >= -180 and east <= 180:
        return geometry
    inside = geometry.intersection(box(-180, -90, 180, 90))
    west_side = geometry.intersection(box(-540, -90, -180, 90))
    east_side = geometry.intersection(box(180, -90, 540, 90))
    return unary_union([inside, translate(west_side, xoff=360), translate(east_side, xoff=-360)])


def _status(job, status_code=200):
    state = job["state"]
    payload = {
        "id": job["id"],
        "state": state,
        "expiresAt": datetime.fromtimestamp(job["expires"], UTC).isoformat().replace("+00:00", "Z"),
        "gpxSha256": job["gpx_sha256"],
    }
    if state == "READY":
        map_info = json.loads(job["map_json"])
        for field in ("requiredCoverage", "corridorPolicy"):
            if f"_{field}" in map_info:
                payload[field] = map_info[f"_{field}"]
        payload["map"] = {
            **{key: value for key, value in map_info.items() if not key.startswith("_")},
            "downloadPath": f"{MAPS_PREFIX}/preparations/{job['id']}/artifacts/map",
        }
    if state == "FAILED":
        payload["error"] = {"code": job["error"]}
    return JSONResponse(
        payload,
        status_code,
        headers={"Retry-After": "5"} if state in {"QUEUED", "RUNNING"} else None,
    )


class MapFileResponse(FileResponse):
    """Reuse Starlette's file streaming with a single byte range for resume."""

    def __init__(self, path, info, digest, slots, lease=None):
        super().__init__(
            path, media_type="application/zip", stat_result=info, headers={"ETag": f'"{digest}"'}
        )
        self.file_size = info.st_size
        self.slots = slots
        self.lease = lease

    async def __call__(self, scope, receive, send):
        acquired = self.slots.acquire(blocking=False)
        try:
            if not acquired:
                response = maps_error_response(MapsError(429, "RATE_LIMITED"))
                return await response(scope, receive, send)
            request = Request(scope)
            value = request.headers.get("range")
            if (
                request.method == "GET"
                and value is not None
                and "," not in value
                and request.headers.get("if-range", self.headers["etag"])
                in {self.headers["etag"], self.headers["last-modified"]}
            ):
                scope = self._single_range(scope, value)
            elif value is not None:
                scope = {**scope, "headers": [(k, v) for k, v in scope["headers"] if k != b"range"]}
            await super().__call__(scope, receive, send)
        finally:
            if acquired:
                self.slots.release()
            if self.lease is not None:
                self.lease.__exit__(None, None, None)

    def _single_range(self, scope, value):
        match = BYTE_RANGE.fullmatch(value) if len(value) <= 128 else None
        if not match or not any(match.groups()):
            raise MapsError(400, "INVALID_REQUEST")
        first, last = match.groups()
        if first and last and int(last) < int(first):
            raise MapsError(400, "INVALID_REQUEST")
        if (first and int(first) >= self.file_size) or (not first and int(last) == 0):
            error = MapsError(416, "INVALID_REQUEST")
            error.headers = {"Content-Range": f"bytes */{self.file_size}"}
            raise error
        if not first:
            value = f"bytes=-{min(int(last), self.file_size)}"
        return {
            **scope,
            "headers": [(k, v) for k, v in scope["headers"] if k != b"range"]
            + [(b"range", value.encode("ascii"))],
        }


class MapsAPI:
    def __init__(self, config):
        self.store = MapsStore(config)
        self.catalog = MapCatalog(config.data_dir / "map-regions")
        self.generator = MapGenerator(config, self.store.root)
        defaults = OsmManagerConfig.defaults()
        self.coverage = replace(
            defaults,
            gpx_corridor_buffer_m=config.osm_coverage_buffer_m,
            maximum_requested_area_km2=config.osm_maximum_area_km2,
            maximum_ensure_cells=config.osm_maximum_cells,
            maximum_cells_per_overpass_request=min(
                defaults.maximum_cells_per_overpass_request, config.osm_maximum_cells
            ),
        )
        self.uploads = threading.BoundedSemaphore(2)
        self.downloads = threading.BoundedSemaphore(4)
        self.stop_event = threading.Event()
        self.thread = None

    def routes(self):
        return [
            Route("/docs", self.docs),
            Route("/openapi.json", self.openapi),
            Route("/preparations/{id}", self.submit, methods=["PUT"]),
            Route("/preparations/{id}", self.status, methods=["GET"]),
            Route("/preparations/{id}", self.delete, methods=["DELETE"]),
            Route("/preparations/{id}/artifacts/map", self.artifact),
            Route("/regions", self.regions),
            Route("/regions/search", self.regions),
            Route("/regions/{regionId}/versions/{regionVersion}", self.region_details),
            Route(
                "/regions/{regionId}/versions/{regionVersion}/preview/{digest}.webp",
                self.region_preview,
            ),
            Route("/regions/{digest}.zip", self.region_archive),
        ]

    def docs(self, request):
        return RedirectResponse("/api/docs?section=maps", status_code=302)

    def openapi(self, request):
        return FileResponse(self.store.config.static_dir / "api-docs" / "maps.openapi.json")

    def start(self):
        self.store.recover()
        self.store.expire()
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, name="warpbuster-maps", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join()

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.store.requeue_running()
                run_queue(
                    self.store, self.stop_event, self.process, maintenance=self.generator.prune
                )
            except OSError, sqlite3.Error:
                LOG.warning("Maps state=worker_retry code=SERVICE_UNAVAILABLE")
                self.stop_event.wait(self.store.config.worker_poll_seconds)

    def process(self, job):
        started = time.monotonic()
        map_info = None
        error = None
        with ExitStack() as selection:
            try:
                course = _validate_gpx(self.store.root / job["input"])
                line = tuple(
                    validated_point(point.longitude, point.latitude)
                    for point in course.segments[0].points
                )
                validate_line_lengths((line,), self.coverage, gpx=True)
                required = required_corridor(line)
                with suppress(PackageUnavailable):
                    map_info = selection.enter_context(
                        self.catalog.select(
                            required,
                            geojson=job["accepts_geojson"],
                            extended=job["accepts_extended"],
                        )
                    )
                if map_info is None:
                    map_info = self.generator.prepare(
                        line, self.coverage, required, buffer_m=CORRIDOR_BUFFER_M
                    )
                map_info = map_info | {
                    "_requiredCoverage": {
                        "kind": "CORRIDOR",
                        "bbox": required.bounds,
                        "geometry": mapping(required),
                    },
                    "_corridorPolicy": CORRIDOR_POLICY,
                }
            except RequestLimitError:
                error = "MAP_LIMIT_EXCEEDED"
            except InvalidInputError:
                error = "MAP_NO_COVERAGE"
            except PackageUnavailable:
                error = "MAP_PACKAGE_UNAVAILABLE"
            except BuildError as failure:
                error = failure.code
            except Exception:
                error = "MAP_PREPARATION_FAILED"
            self.store.finish(job, map_info=map_info if error is None else None, error=error)
        LOG.info(
            "Maps state=%s size_bytes=%s duration_ms=%s code=%s",
            "FAILED" if error else "READY",
            map_info["sizeBytes"] if map_info else 0,
            round((time.monotonic() - started) * 1000),
            error,
        )

    async def submit(self, request):
        uid, owner = _identity(request)
        requested_at, expires = _requested_at(request)
        capabilities = _client_capabilities(request)
        if request.url.query:
            raise MapsError(400, "INVALID_REQUEST")
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/xml"
            or request.headers.get("content-encoding", "identity").lower() != "identity"
        ):
            raise MapsError(415, "UNSUPPORTED_MEDIA_TYPE")
        try:
            declared_size = int(request.headers.get("content-length", "0"))
        except ValueError:
            raise MapsError(400, "INVALID_REQUEST") from None
        if declared_size < 0:
            raise MapsError(400, "INVALID_REQUEST")
        if declared_size > GPX_LIMIT_BYTES:
            raise MapsError(413, "GPX_TOO_LARGE")
        try:
            await run_in_threadpool(
                self.store.check_put, uid, owner, requested_at, expires, capabilities
            )
            if not self.uploads.acquire(blocking=False):
                raise MapsError(429, "RATE_LIMITED")
            try:
                return await self._receive(request, uid, owner, requested_at, expires, capabilities)
            finally:
                self.uploads.release()
        except OSError, sqlite3.Error:
            raise MapsError(503, "SERVICE_UNAVAILABLE") from None

    async def _receive(self, request, uid, owner, requested_at, expires, capabilities):
        fd, name = mkstemp(prefix="upload-", suffix=".part", dir=self.store.root)
        staged = Path(name)
        digest = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(fd, "wb") as stream:
                async with asyncio.timeout(self.store.config.upload_timeout_seconds):
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > GPX_LIMIT_BYTES:
                            raise MapsError(413, "GPX_TOO_LARGE")
                        digest.update(chunk)
                        await run_in_threadpool(stream.write, chunk)
            checksum = digest.hexdigest()
            existing = await run_in_threadpool(
                self.store.check_put, uid, owner, requested_at, expires, capabilities, checksum
            )
            if existing is not None:
                return _status(existing)
            await run_in_threadpool(_validate_gpx, staged)
            row, created = await run_in_threadpool(
                self.store.reserve,
                uid,
                owner,
                requested_at,
                expires,
                capabilities,
                checksum,
                staged,
            )
            return _status(row, 202 if created else 200)
        except TimeoutError, ClientDisconnect:
            raise MapsError(400, "INVALID_REQUEST") from None
        finally:
            staged.unlink(missing_ok=True)

    def status(self, request):
        return _status(self._owned_job(request))

    def delete(self, request):
        self._owned_job(request, delete=True)
        return Response(status_code=204)

    def artifact(self, request):
        job = self._owned_job(request)
        if job["state"] != "READY":
            raise MapsError(409, "ARTIFACT_NOT_READY")
        return self._response(json.loads(job["map_json"]))

    def regions(self, request):
        started = time.monotonic()
        try:
            query = _region_query(request)
            geojson, extended = _client_capabilities(request)
            entries = self.catalog.search(query) if query.strip() else self.catalog.active()
            regions = []
            for entry in entries:
                if not client_compatible(entry, geojson=geojson, extended=extended):
                    continue
                self.catalog.archive(entry["sha256"], size=entry["sizeBytes"])
                summary = {field: entry[field] for field in REGION_SUMMARY_FIELDS if field in entry}
                regions.append(summary | _region_links(entry))
        except PackageUnavailable:
            response = maps_error_response(MapsError(503, "SERVICE_UNAVAILABLE"))
        except MapsError as error:
            response = maps_error_response(error)
        else:
            payload = {"regions": regions}
            if not query.strip():
                payload["corridorPolicy"] = CORRIDOR_POLICY
            response = JSONResponse(payload)
        response.headers["Vary"] = REGIONS_VARY
        LOG.info(
            "Maps catalog_status=%d duration_ms=%d size_bytes=%d",
            response.status_code,
            round((time.monotonic() - started) * 1000),
            len(response.body),
        )
        return response

    def region_details(self, request):
        region_id, version = _region_version(request)
        try:
            entry = self.catalog.available_version(region_id, version)
            preview = self.catalog.preview(region_id, version) if entry is not None else None
        except PackageUnavailable:
            raise MapsError(503, "SERVICE_UNAVAILABLE") from None
        if entry is None:
            raise MapsError(404, "NOT_FOUND")
        try:
            self.catalog.archive(entry["sha256"], size=entry["sizeBytes"])
        except PackageUnavailable:
            raise MapsError(404, "NOT_FOUND") from None
        details = entry | _region_links(entry)
        if preview is not None:
            metadata, digest = preview
            details["preview"] = metadata | {
                "url": f"{details['detailsUrl']}/preview/{digest}.webp"
            }
        return JSONResponse(details)

    def region_preview(self, request):
        region_id, version = _region_version(request)
        digest = request.path_params["digest"]
        if not SHA256.fullmatch(digest):
            raise MapsError(404, "NOT_FOUND")
        try:
            image = self.catalog.preview(region_id, version, digest=digest)
        except PackageUnavailable:
            raise MapsError(503, "SERVICE_UNAVAILABLE") from None
        if image is None:
            raise MapsError(404, "NOT_FOUND")
        etag = f'"{digest}"'
        headers = {"ETag": etag, "Cache-Control": REGION_PREVIEW_CACHE_CONTROL}
        validators = request.headers.getlist("if-none-match")
        if any(
            tag.strip().removeprefix("W/") in {etag, "*"}
            for value in validators
            for tag in value.split(",")
        ):
            return Response(status_code=304, headers=headers)
        headers["Content-Length"] = str(len(image))
        return Response(
            image if request.method == "GET" else b"", media_type="image/webp", headers=headers
        )

    def region_archive(self, request):
        try:
            entry = self.catalog.available(request.path_params["digest"])
        except PackageUnavailable:
            raise MapsError(503, "SERVICE_UNAVAILABLE") from None
        if entry is None:
            raise MapsError(404, "NOT_FOUND")
        return self._response(entry, public=True)

    def _owned_job(self, request, *, delete=False):
        try:
            return self.store.get(*_identity(request), delete=delete)
        except sqlite3.Error:
            raise MapsError(503, "SERVICE_UNAVAILABLE") from None

    def _response(self, meta, *, public=False):
        digest, size = meta["sha256"], meta["sizeBytes"]
        archives = self.generator.cache if meta.get("_generated") else self.catalog
        lease = archives.hold_archive(digest, size)
        try:
            path, info = lease.__enter__()
        except PackageUnavailable:
            if public:
                raise MapsError(404, "NOT_FOUND") from None
            raise MapsError(503, "SERVICE_UNAVAILABLE") from None
        try:
            return MapFileResponse(path, info, digest, self.downloads, lease)
        except BaseException:
            lease.__exit__(None, None, None)
            raise
