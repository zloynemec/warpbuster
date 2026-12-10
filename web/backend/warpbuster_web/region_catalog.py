"""Versioned publication of immutable regional map packages."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import time
import unicodedata
import zipfile
import zlib
from contextlib import contextmanager
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory

from shapely.errors import GEOSException
from shapely.geometry import box, shape
from warpbuster_osm_manager.coverage import WEB_MERCATOR_MAX_LATITUDE
from warpbuster_osm_manager.models import BoundingBox

from .maps_catalog import (
    REGION_ID,
    SHA256,
    MapArchives,
    PackageUnavailable,
    _json,
    contains,
    verify_inventory,
)
from .maps_generation import CORRIDOR_PROFILE, REGION_PROFILE
from .maps_store import active_archive_hashes
from .region_names import extract_region_names
from .store import open_database

RETENTION_SECONDS = 7 * 24 * 60 * 60
AVAILABLE_VERSION = "(state IN ('ACTIVE', 'ROLLBACK') OR retain_until>?)"
NAME_PRIORITY = {"MAP": 0, "REGION": 1, "TOPONYM": 2}
CATALOG_ERRORS = (
    OSError,
    sqlite3.Error,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    EOFError,
    RuntimeError,
    GEOSException,
    zipfile.BadZipFile,
    zlib.error,
    PackageUnavailable,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS region_packages (
    region_id TEXT NOT NULL,
    region_version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    publication_key TEXT NOT NULL,
    metadata TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('ACTIVE', 'ROLLBACK', 'RETIRED')),
    published_at REAL NOT NULL,
    activated_at REAL NOT NULL,
    retired_at REAL,
    retain_until REAL,
    PRIMARY KEY (region_id, region_version),
    UNIQUE (region_id, publication_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS region_active ON region_packages (region_id)
    WHERE state = 'ACTIVE';
CREATE UNIQUE INDEX IF NOT EXISTS region_rollback ON region_packages (region_id)
    WHERE state = 'ROLLBACK';
CREATE INDEX IF NOT EXISTS region_digest ON region_packages (sha256);
CREATE TABLE IF NOT EXISTS region_package_names (
    region_id TEXT NOT NULL,
    region_version INTEGER NOT NULL,
    search_key TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('MAP', 'REGION', 'TOPONYM')),
    PRIMARY KEY (region_id, region_version, search_key),
    FOREIGN KEY (region_id, region_version)
        REFERENCES region_packages ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS region_version_counters (
    region_id TEXT PRIMARY KEY, last_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS region_previews (
    region_id TEXT NOT NULL,
    region_version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    metadata TEXT NOT NULL,
    image BLOB NOT NULL,
    PRIMARY KEY (region_id, region_version),
    FOREIGN KEY (region_id, region_version) REFERENCES region_packages ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS region_catalog_meta (key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS region_cleanup_pending (sha256 TEXT PRIMARY KEY);
"""


def normalize_name(name):
    normalized = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    return " ".join(re.sub(r"[-‐‑‒–—―−]", " ", normalized).split())


def client_compatible(entry, *, geojson=False, extended=False):
    profile = REGION_PROFILE if extended else CORRIDOR_PROFILE
    return (
        (geojson or "geometry" not in entry["coverage"])
        and entry["sizeBytes"] <= profile.zip_bytes
        and entry["unpackedSizeBytes"] <= profile.unpacked_bytes
    )


def _names(entry, toponyms=()):
    candidates = entry.get("names", [])
    if not isinstance(candidates, list):
        raise ValueError("names must be a list")
    names = {}
    defaults = [{"name": entry["name"], "kind": "MAP"}]
    if "regionName" in entry:
        defaults.append({"name": entry["regionName"], "kind": "REGION"})
    for candidate in chain(
        defaults, candidates, ({"name": name, "kind": "TOPONYM"} for name in toponyms)
    ):
        name, kind = candidate["name"], candidate["kind"]
        if not isinstance(name, str) or kind not in NAME_PRIORITY:
            raise ValueError("invalid searchable name")
        key = normalize_name(name)
        if not key:
            raise ValueError("empty searchable name")
        if key not in names or NAME_PRIORITY[kind] < NAME_PRIORITY[names[key][1]]:
            names[key] = (name, kind)
    return [(key, *names[key]) for key in sorted(names)]


def _bbox(values):
    if (
        not isinstance(values, list)
        or len(values) != 4
        or any(type(value) not in {int, float} for value in values)
    ):
        raise ValueError("invalid region bounds")
    west, south, east, north = values
    if not (
        -180 <= west < east <= 180
        and -WEB_MERCATOR_MAX_LATITUDE <= south < north <= WEB_MERCATOR_MAX_LATITUDE
    ):
        raise ValueError("invalid region bounds")
    return BoundingBox(west, south, east, north)


def _polygon(geojson):
    geometry = shape(geojson)
    if (
        geometry.geom_type not in {"Polygon", "MultiPolygon"}
        or geometry.is_empty
        or not geometry.is_valid
    ):
        raise ValueError("invalid region polygon")
    return geometry


def _metadata(entry):
    if (
        not REGION_ID.fullmatch(entry["id"])
        or not SHA256.fullmatch(entry["sha256"])
        or type(entry["packageVersion"]) is not int
        or entry["packageVersion"] != 1
        or any(
            not isinstance(entry[key], str) or not entry[key].strip()
            for key in ("name", "styleVersion", "dataVersion", "attribution", "contourLayer")
        )
    ):
        raise ValueError("invalid region manifest")
    coverage = entry.get("coverage", {})
    if coverage.get("kind", "REGION") != "REGION":
        raise ValueError("invalid region coverage kind")
    bbox = coverage["bbox"] if "bbox" in coverage else entry["bbox"]
    bounds = _bbox(bbox)
    info = {
        key: entry[key]
        for key in (
            "id",
            "name",
            "packageVersion",
            "styleVersion",
            "dataVersion",
            "sha256",
            "attribution",
        )
    }
    info.update(contentType="application/zip", coverage={"kind": "REGION", "bbox": bbox})
    if "description" in entry:
        description = entry["description"]
        if not isinstance(description, str):
            raise ValueError("invalid region description")
        if description.strip():
            info["description"] = description.strip()
    if "geometry" in coverage:
        geometry = _polygon(coverage["geometry"])
        if not contains(bounds, BoundingBox(*geometry.bounds)):
            raise ValueError("region polygon exceeds its bbox")
        info["coverage"]["geometry"] = coverage["geometry"]
    info["regionType"] = entry.get("regionType", "ADMINISTRATIVE")
    if info["regionType"] == "LOCAL_AREA":
        parent = entry["parentRegionId"]
        if (
            not REGION_ID.fullmatch(parent)
            or parent == entry["id"]
            or "geometry" not in coverage
            or not isinstance(entry["regionName"], str)
            or not entry["regionName"].strip()
        ):
            raise ValueError("invalid parent region")
        info.update(parentRegionId=parent, regionName=entry["regionName"])
    elif info["regionType"] != "ADMINISTRATIVE" or "parentRegionId" in entry:
        raise ValueError("invalid region type")
    if "sourceVersion" in entry:
        if not isinstance(entry["sourceVersion"], str) or not entry["sourceVersion"].strip():
            raise ValueError("invalid source version")
        info["sourceVersion"] = entry["sourceVersion"]
    return info, bounds


def _check_package(entry, path, size, info, bounds):
    if size > REGION_PROFILE.zip_bytes:
        raise ValueError("ZIP exceeds the regional package limit")
    info["sizeBytes"] = size
    info["unpackedSizeBytes"] = verify_inventory(
        path,
        bounds,
        entry["contourLayer"],
        entry.get("glyphRanges"),
        unpacked_limit=REGION_PROFILE.unpacked_bytes,
    )


def _pinned_names(path, snapshot, info):
    with zipfile.ZipFile(path) as archive:
        if "metadata.json" in archive.namelist():
            with archive.open("metadata.json") as stream:
                embedded = _json(stream).get("sourceManifest")
        else:
            embedded = None
    if snapshot is None:
        if embedded is not None:
            raise ValueError("publication requires the prepared OSM source manifest")
        return ()
    manifest = json.loads((snapshot / "manifest.json").read_bytes())
    if embedded is not None and embedded != manifest:
        raise ValueError("prepared sources differ from the ZIP source manifest")
    source_region = manifest["regionId"]
    if source_region not in {info["id"], info.get("parentRegionId")}:
        raise ValueError("prepared OSM sources are for a different region")
    version = manifest.get("geoboundariesVersion") if source_region == info["id"] else None
    if version is not None and info.setdefault("sourceVersion", version) != version:
        raise ValueError("region source version differs from the prepared sources")
    coverage = info["coverage"]
    geometry = _polygon(coverage["geometry"]) if "geometry" in coverage else box(*coverage["bbox"])
    if embedded is not None:
        feature = json.loads((snapshot / "region.geojson").read_bytes())
        if not geometry.equals(_polygon(feature["geometry"])):
            raise ValueError("publication coverage differs from the prepared boundary")
    return extract_region_names(snapshot / "source.osm.pbf", geometry)


def _row_info(row):
    info = json.loads(row["metadata"])
    info["regionVersion"] = row["region_version"]
    return info


class MapCatalog(MapArchives):
    def __init__(self, directory, *, clock=time.time):
        super().__init__(directory)
        self.path = directory / "catalog.sqlite3"
        self.clock = clock
        self.initialized = False

    @contextmanager
    def _writer(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / ".catalog.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @contextmanager
    def _database(self):
        with open_database(self.path) as db:
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def initialize(self):
        if self.initialized:
            return
        with self._writer(), self._database() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM region_catalog_meta WHERE key='legacy-import'"
            ).fetchone():
                legacy = self.directory / "catalog.json"
                if legacy.exists():
                    with legacy.open("rb") as stream:
                        entries = _json(stream)["regions"]
                    if not isinstance(entries, list):
                        raise ValueError("invalid legacy region list")
                    ids = set()
                    for entry in entries:
                        info, bounds = _metadata(entry)
                        if info["id"] in ids:
                            raise ValueError("duplicate legacy region")
                        ids.add(info["id"])
                        path, stat_info = self.archive(info["sha256"])
                        _check_package(entry, path, stat_info.st_size, info, bounds)
                        self._activate(db, info, _names(entry), self.clock())
                db.execute("INSERT INTO region_catalog_meta VALUES ('legacy-import')")
        self.initialized = True

    def active(self):
        try:
            self.initialize()
            with self._database() as db:
                return [
                    _row_info(row)
                    for row in db.execute("""
                        SELECT p.* FROM region_packages p
                        JOIN region_version_counters c USING (region_id)
                        WHERE p.state='ACTIVE' ORDER BY c.rowid
                    """)
                ]
        except CATALOG_ERRORS as error:
            raise PackageUnavailable from error

    def search(self, query):
        key = normalize_name(query)
        try:
            self.initialize()
            if not key:
                return []
            with self._database() as db:
                db.create_function("region_name_key", 1, normalize_name, deterministic=True)
                rows = db.execute(
                    """
                    WITH matches AS (
                        SELECT p.region_id, p.region_version, p.metadata, n.name, n.search_key,
                            CASE
                                WHEN n.search_key <> :key THEN 2
                                WHEN n.search_key = region_name_key(json_extract(p.metadata, '$.name'))
                                    THEN 0
                                ELSE 1
                            END AS rank,
                            CASE n.kind WHEN 'MAP' THEN 0 WHEN 'REGION' THEN 1 ELSE 2 END AS priority
                        FROM region_packages p
                        JOIN region_package_names n USING (region_id, region_version)
                        WHERE p.state='ACTIVE' AND NOT EXISTS (
                            SELECT 1 FROM json_each(:words) word
                            WHERE instr(' ' || n.search_key, ' ' || word.value)=0
                        )
                    ), ranked AS (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY region_id ORDER BY rank, priority, search_key
                        ) AS position
                        FROM matches
                    )
                    SELECT * FROM ranked WHERE position=1 ORDER BY rank,
                        CASE json_extract(metadata, '$.regionType')
                            WHEN 'ADMINISTRATIVE' THEN 0 ELSE 1 END,
                        region_name_key(json_extract(metadata, '$.name')), region_id
                    """,
                    {"key": key, "words": json.dumps(key.split())},
                )
                return [_row_info(row) | {"matchedName": row["name"]} for row in rows]
        except CATALOG_ERRORS as error:
            raise PackageUnavailable from error

    def available(self, digest):
        try:
            self.initialize()
            with self._database() as db:
                row = db.execute(
                    f"""
                    SELECT * FROM region_packages WHERE sha256=?
                    AND {AVAILABLE_VERSION}
                    ORDER BY CASE state WHEN 'ACTIVE' THEN 0 WHEN 'ROLLBACK' THEN 1 ELSE 2 END,
                        region_id, region_version DESC LIMIT 1
                    """,
                    (digest, self.clock()),
                ).fetchone()
                return _row_info(row) if row is not None else None
        except CATALOG_ERRORS as error:
            raise PackageUnavailable from error

    def available_version(self, region_id, region_version):
        try:
            self.initialize()
            with self._database() as db:
                row = db.execute(
                    f"""
                    SELECT * FROM region_packages WHERE region_id=? AND region_version=?
                    AND {AVAILABLE_VERSION}
                    """,
                    (region_id, region_version, self.clock()),
                ).fetchone()
                return _row_info(row) if row is not None else None
        except CATALOG_ERRORS as error:
            raise PackageUnavailable from error

    def preview(self, region_id, version, *, digest=None):
        try:
            self.initialize()
            with self._database() as db:
                row = db.execute(
                    f"""
                    SELECT v.sha256, v.metadata{", v.image" if digest is not None else ""}
                    FROM region_previews v JOIN region_packages p USING (region_id, region_version)
                    WHERE region_id=? AND region_version=? AND {AVAILABLE_VERSION}
                    AND (? IS NULL OR v.sha256=?)
                    """,
                    (region_id, version, self.clock(), digest, digest),
                ).fetchone()
        except CATALOG_ERRORS as error:
            raise PackageUnavailable from error
        if row is None:
            return None
        if digest is not None:
            return row["image"]
        return json.loads(row["metadata"]), row["sha256"]

    @contextmanager
    def select(self, required_geometry, *, geojson, extended):
        bounds = BoundingBox(*required_geometry.bounds)
        try:
            self.initialize()
        except CATALOG_ERRORS as error:
            raise PackageUnavailable from error
        # Keep the archive available until the caller records the job reference.
        with self._writer():
            candidates = sorted(
                self.active(), key=lambda entry: (entry["sizeBytes"], entry["sha256"])
            )
            for entry in candidates:
                if not client_compatible(entry, geojson=geojson, extended=extended):
                    continue
                coverage = entry["coverage"]
                if not contains(BoundingBox(*coverage["bbox"]), bounds):
                    continue
                if "geometry" in coverage and not shape(coverage["geometry"]).covers(
                    required_geometry
                ):
                    continue
                try:
                    self.archive(entry["sha256"], size=entry["sizeBytes"])
                except PackageUnavailable:
                    continue
                yield {
                    key: entry[key]
                    for key in (
                        "contentType",
                        "sizeBytes",
                        "unpackedSizeBytes",
                        "sha256",
                        "packageVersion",
                        "styleVersion",
                        "dataVersion",
                        "attribution",
                        "coverage",
                    )
                } | {"_regionId": entry["id"], "_regionVersion": entry["regionVersion"]}
                return
        yield None

    def publish(self, entry, source, *, snapshot=None):
        info, bounds = _metadata(entry)
        self.initialize()
        source_info = source.stat()
        if not stat.S_ISREG(source_info.st_mode):
            raise ValueError("regional ZIP must be a regular file")
        if source_info.st_size > REGION_PROFILE.zip_bytes:
            raise ValueError("ZIP exceeds the regional package limit")
        with TemporaryDirectory(prefix=".publish-", dir=self.directory) as work:
            staged = Path(work) / "package.zip"
            shutil.copyfile(source, staged)
            with staged.open("rb+") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != info["sha256"]:
                    raise ValueError("ZIP SHA-256 does not match the manifest")
                os.fsync(stream.fileno())
            _check_package(entry, staged, staged.stat().st_size, info, bounds)
            names = _names(entry, _pinned_names(staged, snapshot, info))
            preview = None
            if snapshot is not None:
                basemap = json.loads((snapshot / "manifest.json").read_bytes()).get("basemap")
                if basemap is not None:
                    from .admin.region_preview import render_preview

                    preview = render_preview(info["coverage"], basemap, Path(work))
            digest = info["sha256"]
            destination = self.directory / f"{digest}.zip"
            with self._writer(), self._database() as db:
                self._check_parent(db, entry, info)
                created = not destination.exists()
                if created:
                    os.link(staged, destination)
                try:
                    if created:
                        directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(directory_fd)
                        finally:
                            os.close(directory_fd)
                    else:
                        self.archive(digest, size=info["sizeBytes"])
                    result = self._activate(db, info, names, self.clock())
                    if preview is not None:
                        metadata, image = preview
                        db.execute(
                            """
                            INSERT INTO region_previews VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT (region_id, region_version) DO NOTHING
                            """,
                            (
                                info["id"],
                                result,
                                hashlib.sha256(image).hexdigest(),
                                json.dumps(metadata),
                                image,
                            ),
                        )
                    db.execute("DELETE FROM region_cleanup_pending WHERE sha256=?", (digest,))
                    db.commit()
                    return result
                except Exception:
                    if created:
                        destination.unlink(missing_ok=True)
                    raise

    @staticmethod
    def _check_parent(db, entry, info):
        if info["regionType"] != "LOCAL_AREA":
            return
        row = db.execute(
            """
            SELECT metadata FROM region_packages WHERE region_id=? AND state='ACTIVE'
            """,
            (info["parentRegionId"],),
        ).fetchone()
        if row is None:
            parent = _polygon(entry["parentGeometry"])
        else:
            data = json.loads(row["metadata"])
            if data["regionType"] != "ADMINISTRATIVE":
                raise ValueError("parent region must be administrative")
            coverage = data["coverage"]
            parent = (
                _polygon(coverage["geometry"]) if "geometry" in coverage else box(*coverage["bbox"])
            )
        if not parent.covers(_polygon(info["coverage"]["geometry"])):
            raise ValueError("local area is outside the parent region")

    @staticmethod
    def _activate(db, info, names, now):
        region_id, digest = info["id"], info["sha256"]
        metadata = json.dumps(info, ensure_ascii=False, sort_keys=True, allow_nan=False)
        key = hashlib.sha256(json.dumps([metadata, names]).encode()).hexdigest()
        previous = db.execute(
            "SELECT region_version FROM region_packages WHERE region_id=? AND publication_key=?",
            (region_id, key),
        ).fetchone()
        if previous is not None:
            return previous["region_version"]
        version = db.execute(
            """
            INSERT INTO region_version_counters VALUES (?, 1)
            ON CONFLICT (region_id) DO UPDATE SET last_version=last_version+1
            RETURNING last_version
            """,
            (region_id,),
        ).fetchone()[0]
        db.execute(
            "UPDATE region_packages SET state='RETIRED' WHERE region_id=? AND state='ROLLBACK'",
            (region_id,),
        )
        MapCatalog._retire_active(db, region_id, "ROLLBACK", now)
        db.execute(
            """
            INSERT INTO region_packages (
                region_id, region_version, sha256, publication_key, metadata, state,
                published_at, activated_at
            ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
            """,
            (region_id, version, digest, key, metadata, now, now),
        )
        db.executemany(
            "INSERT INTO region_package_names VALUES (?, ?, ?, ?, ?)",
            [(region_id, version, *name) for name in names],
        )
        return version

    @staticmethod
    def _retire_active(db, region_id, state, now):
        db.execute(
            """
            UPDATE region_packages SET state=?, retired_at=?, retain_until=?
            WHERE region_id=? AND state='ACTIVE'
            """,
            (state, now, now + RETENTION_SECONDS, region_id),
        )

    def rollback(self, region_id):
        self.initialize()
        with self._writer(), self._database() as db:
            row = db.execute(
                "SELECT * FROM region_packages WHERE region_id=? AND state='ROLLBACK'",
                (region_id,),
            ).fetchone()
            if row is None:
                raise ValueError("no rollback version for this region")
            self.archive(row["sha256"], size=_row_info(row)["sizeBytes"])
            now = self.clock()
            db.execute(
                "UPDATE region_packages SET state='RETIRED' WHERE region_id=? AND state='ROLLBACK'",
                (region_id,),
            )
            self._retire_active(db, region_id, "ROLLBACK", now)
            db.execute(
                """
                UPDATE region_packages SET state='ACTIVE', activated_at=?, retired_at=NULL,
                    retain_until=NULL WHERE region_id=? AND region_version=?
                """,
                (now, region_id, row["region_version"]),
            )
            return row["region_version"]

    def unpublish(self, region_id):
        self.initialize()
        with self._writer(), self._database() as db:
            db.execute(
                "UPDATE region_packages SET state='RETIRED' WHERE region_id=? AND state='ROLLBACK'",
                (region_id,),
            )
            self._retire_active(db, region_id, "RETIRED", self.clock())

    def prune(self):
        self.initialize()
        removed = 0
        with self._writer(), self._database() as db:
            now = self.clock()
            retained = active_archive_hashes(
                self.directory.parent / "maps-private", now, generated=False
            )
            candidates = db.execute(
                """
                SELECT sha256 FROM region_packages WHERE state='RETIRED' AND retain_until<=?
                UNION SELECT sha256 FROM region_cleanup_pending
                """,
                (now,),
            ).fetchall()
            for (digest,) in candidates:
                if digest in retained:
                    continue
                locked = self._lock_archive(digest, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    locked.__enter__()
                except BlockingIOError:
                    continue
                except FileNotFoundError:
                    locked = None
                try:
                    deleted = db.execute(
                        """
                        DELETE FROM region_packages
                        WHERE sha256=? AND state='RETIRED' AND retain_until<=?
                        """,
                        (digest, now),
                    ).rowcount
                    unused = (
                        db.execute(
                            "SELECT 1 FROM region_packages WHERE sha256=?", (digest,)
                        ).fetchone()
                        is None
                    )
                    if unused:
                        db.execute(
                            "INSERT OR IGNORE INTO region_cleanup_pending VALUES (?)", (digest,)
                        )
                    db.commit()
                    removed += deleted
                    if unused:
                        (self.directory / f"{digest}.zip").unlink(missing_ok=True)
                        db.execute("DELETE FROM region_cleanup_pending WHERE sha256=?", (digest,))
                        db.commit()
                finally:
                    if locked is not None:
                        locked.__exit__(None, None, None)
        return removed
