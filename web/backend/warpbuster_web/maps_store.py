"""Private, durable queue for Maps preparations."""

import hmac
import json
import logging
import shutil
import time

from starlette.exceptions import HTTPException

from .store import open_database

LOG = logging.getLogger(__name__)


def active_archive_hashes(root, now, *, generated):
    path = root / "preparations.sqlite3"
    if not path.exists():
        return set()
    with open_database(path) as db:
        return {
            digest
            for (digest,) in db.execute(
                """
                SELECT DISTINCT json_extract(map_json, '$.sha256') FROM preparations
                WHERE state='READY' AND expires>?
                AND coalesce(json_extract(map_json, '$._generated'), 0)=?
                """,
                (now, generated),
            )
        }


class MapsError(HTTPException):
    def __init__(self, status: int, code: str):
        super().__init__(status, code, {"Retry-After": "5"} if status in {429, 503} else None)


class MapsStore:
    def __init__(self, config):
        self.config = config
        self.root = config.data_dir / "maps-private"
        self.root.mkdir(mode=0o700, exist_ok=True)
        if self.root.is_symlink() or self.root.resolve().is_relative_to(
            config.static_dir.resolve()
        ):
            raise ValueError("Maps preparations must reside outside the static directory")
        self.root.chmod(0o700)
        self.path = self.root / "preparations.sqlite3"
        with open_database(self.path) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS preparations (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, requested_at TEXT NOT NULL,
                    expires REAL NOT NULL, gpx_sha256 TEXT NOT NULL, input TEXT,
                    state TEXT NOT NULL, map_json TEXT, error TEXT,
                    accepts_geojson INTEGER NOT NULL DEFAULT 0,
                    accepts_extended INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS preparations_state ON preparations (state);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(preparations)")}
            for name in ("accepts_geojson", "accepts_extended"):
                if name not in columns:
                    db.execute(
                        f"ALTER TABLE preparations ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
                    )
        self.path.chmod(0o600)

    @staticmethod
    def _find(db, uid, owner):
        row = db.execute("SELECT * FROM preparations WHERE id=?", (uid,)).fetchone()
        if row is not None and not hmac.compare_digest(row["owner"], owner):
            raise MapsError(404, "NOT_FOUND")
        return row

    def _check_put(self, db, uid, owner, requested_at, expires, capabilities, digest):
        row = self._find(db, uid, owner)
        now = time.time()
        if row is not None:
            if row["expires"] <= now:
                raise MapsError(410, "REQUEST_EXPIRED")
            if row["state"] == "DELETED":
                raise MapsError(410, "REQUEST_DELETED")
            if (
                row["requested_at"] != requested_at
                or (row["accepts_geojson"], row["accepts_extended"]) != capabilities
                or (digest is not None and row["gpx_sha256"] != digest)
            ):
                raise MapsError(409, "REQUEST_CONFLICT")
        if expires <= now:
            raise MapsError(410, "REQUEST_EXPIRED")
        return row

    def check_put(self, uid, owner, requested_at, expires, capabilities, digest=None):
        with open_database(self.path) as db:
            return self._check_put(db, uid, owner, requested_at, expires, capabilities, digest)

    def reserve(self, uid, owner, requested_at, expires, capabilities, digest, upload):
        accepted = upload.with_suffix(".gpx")
        moved = False
        try:
            with open_database(self.path) as db:
                db.execute("BEGIN IMMEDIATE")
                row = self._check_put(db, uid, owner, requested_at, expires, capabilities, digest)
                if row is not None:
                    return row, False
                total, pending = db.execute(
                    """
                    SELECT count(*), count(*) FILTER (
                        WHERE state IN ('QUEUED', 'RUNNING') AND expires > ?
                    ) FROM preparations
                """,
                    (time.time(),),
                ).fetchone()
                if (
                    total >= self.config.maps_max_jobs
                    or pending >= self.config.maps_max_pending_jobs
                ):
                    raise MapsError(429, "RATE_LIMITED")
                db.execute(
                    """
                    INSERT INTO preparations
                        (id, owner, requested_at, expires, gpx_sha256, input, state,
                         accepts_geojson, accepts_extended)
                    VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?)
                """,
                    (uid, owner, requested_at, expires, digest, accepted.name, *capabilities),
                )
                upload.replace(accepted)
                moved = True
                row = self._find(db, uid, owner)
        except Exception:
            if moved:
                accepted.unlink(missing_ok=True)
            raise
        return row, True

    def get(self, uid, owner, *, delete=False):
        with open_database(self.path) as db:
            if delete:
                db.execute("BEGIN IMMEDIATE")
            row = self._find(db, uid, owner)
            if row is None or row["expires"] <= time.time() or row["state"] == "DELETED":
                raise MapsError(404, "NOT_FOUND")
            if delete:
                db.execute(
                    """
                    UPDATE preparations SET state='DELETED', map_json=NULL, error=NULL
                    WHERE id=?
                """,
                    (uid,),
                )
        return row

    def requeue_running(self):
        with open_database(self.path) as db:
            db.execute("UPDATE preparations SET state='QUEUED' WHERE state='RUNNING'")

    def recover(self):
        self.requeue_running()
        with open_database(self.path) as db:
            inputs = {row["input"] for row in db.execute("SELECT input FROM preparations")}
        for upload in self.root.glob("upload-*"):
            if upload.name not in inputs:
                upload.unlink(missing_ok=True)
        for build in self.root.glob("map-build-*"):
            if build.is_dir() and not build.is_symlink():
                shutil.rmtree(build)

    def claim(self):
        with open_database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                """
                SELECT * FROM preparations WHERE state='QUEUED' AND expires>?
                ORDER BY rowid LIMIT 1
            """,
                (time.time(),),
            ).fetchone()
            if job is not None:
                db.execute("UPDATE preparations SET state='RUNNING' WHERE id=?", (job["id"],))
            return job

    def finish(self, job, *, map_info=None, error=None):
        with open_database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                UPDATE preparations SET state=?, map_json=?, error=?
                WHERE id=? AND input=? AND state='RUNNING' AND expires>?
            """,
                (
                    "READY" if map_info is not None else "FAILED",
                    json.dumps(map_info) if map_info is not None else None,
                    error,
                    job["id"],
                    job["input"],
                    time.time(),
                ),
            )

    def expire(self):
        with open_database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            rows = db.execute(
                """
                SELECT id, input FROM preparations WHERE input IS NOT NULL AND (
                    state IN ('READY', 'FAILED', 'DELETED') OR expires<=?
                )
            """,
                (now,),
            ).fetchall()
            for row in rows:
                try:
                    (self.root / row["input"]).unlink(missing_ok=True)
                except OSError:
                    LOG.warning("Maps state=cleanup_pending code=SERVICE_UNAVAILABLE")
                    continue
                db.execute("UPDATE preparations SET input=NULL WHERE id=?", (row["id"],))
            db.execute("DELETE FROM preparations WHERE expires<=? AND input IS NULL", (now,))
