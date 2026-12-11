"""Ingest ordered, immutable snapshots of measurements made during one operation."""
from dataclasses import dataclass
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import inventory as inputs


@dataclass(frozen=True)
class Snapshot:
    stream: str
    revision: int
    inventory_version: int
    at: int
    rows: list
    digest: str

    @classmethod
    def from_row(cls, row):
        return cls(row["stream"], row["revision"], row["inventory_version"], row["at"],
                   json.loads(row["measurements"]), row["digest"])

    def describe(self):
        return {"stream": self.stream, "revision": self.revision, "inventory_version": self.inventory_version,
                "observed_at": self.at, "count": len(self.rows), "digest": self.digest}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS measurement_frames (
            stream TEXT NOT NULL, revision INTEGER NOT NULL, inventory_version INTEGER NOT NULL
                REFERENCES feed_publications(version), at INTEGER NOT NULL, measurements TEXT NOT NULL,
            digest TEXT NOT NULL, PRIMARY KEY(stream, revision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS measurement_time ON measurement_frames(stream, at DESC, revision DESC)
    """)


def load(db, stream, revision=None):
    row = db.execute("""
        SELECT * FROM measurement_frames WHERE stream=? AND (? IS NULL OR revision=?)
        ORDER BY revision DESC LIMIT 1
    """, (stream, revision, revision)).fetchone()
    return Snapshot.from_row(row) if row else None


def normalize(values, row_validator):
    if not isinstance(values, list) or not 1 <= len(values) <= 80:
        raise ValueError("A measurement frame requires 1–80 records")
    clean = {}
    for value in values:
        row = row_validator(value)
        row_id = row["event"]
        if row_id in clean:
            raise ValueError("Measurement event identities must be distinct")
        clean[row_id] = row
    return [clean[key] for key in sorted(clean)]


def append(db, data, row_validator):
    inputs.fields(data, ("stream", "revision", "inventory_version", "observed_at", "measurements"))
    stream = inputs.token(data["stream"], "stream")
    revision = inputs.number(data["revision"], "revision", 1, 2**62)
    version = inputs.number(data["inventory_version"], "inventory_version", 1, 2**62)
    at = inputs.timestamp(data["observed_at"], "observed_at")
    rows = normalize(data["measurements"], row_validator)
    digest = payload_hash(rows)
    previous = load(db, stream, revision)
    if previous:
        if (previous.inventory_version, previous.at, previous.digest) != (version, at, digest):
            raise ServiceError(409, "measurement_conflict", "Revision already declares a different measurement frame")
        return previous
    latest = load(db, stream)
    if revision != (latest.revision + 1 if latest else 1):
        raise ServiceError(409, "measurement_gap", "Import the preceding measured revision first")
    if latest and at < latest.at:
        raise ServiceError(409, "measurement_clock", "Observed time cannot move backwards")
    if inputs.active(db)["version"] != version:
        raise ServiceError(409, "inventory_moved", "Confirm measurements against the current inventory version")
    db.execute("INSERT INTO measurement_frames VALUES (?, ?, ?, ?, ?, ?)", (stream, revision, version, at, encode(rows), digest))
    return Snapshot(stream, revision, version, at, rows, digest)


def history(db, data):
    inputs.fields(data, ("stream",), ("limit", "since"))
    stream = inputs.token(data["stream"], "stream")
    limit = inputs.number(data.get("limit", 20), "limit", 1, 80)
    since = inputs.timestamp(data.get("since", 0), "since")
    rows = db.execute("""
        SELECT * FROM measurement_frames WHERE stream=? AND at>=? ORDER BY revision DESC LIMIT ?
    """, (stream, since, limit))
    return {"stream": stream, "frames": [Snapshot.from_row(row).describe() for row in rows]}


def difference(db, data):
    inputs.fields(data, ("stream", "before", "after"))
    stream = inputs.token(data["stream"], "stream")
    first = inputs.number(data["before"], "before", 1, 2**62)
    last = inputs.number(data["after"], "after", first, 2**62)
    before, after = (load(db, stream, revision) for revision in (first, last))
    if not (before and after):
        raise ServiceError(404, "frame_unknown", "Both revisions must exist to compare observations")
    old, new = ({row["event"]: row for row in snapshot.rows} for snapshot in (before, after))
    changed = [key for key in sorted(old.keys() & new.keys()) if old[key] != new[key]]
    return {"stream": stream, "before": first, "after": last, "introduced": sorted(new.keys() - old.keys()),
            "removed": sorted(old.keys() - new.keys()), "changed": changed,
            "same_evidence": before.digest == after.digest}


def by_time(db, data):
    inputs.fields(data, ("stream", "at"))
    stream = inputs.token(data["stream"], "stream")
    at = inputs.timestamp(data["at"], "at")
    row = db.execute("""
        SELECT * FROM measurement_frames WHERE stream=? AND at<=? ORDER BY at DESC, revision DESC LIMIT 1
    """, (stream, at)).fetchone()
    if row is None:
        raise ServiceError(404, "frame_unknown", "No measurement frame existed at the requested time")
    frame = Snapshot.from_row(row)
    return frame.describe() | {"measurements": frame.rows}


def known_inventory(db, frame):
    row = db.execute("SELECT label FROM feed_publications WHERE version=?", (frame.inventory_version,)).fetchone()
    return {item["id"]: item for item in inputs.rows(db, row["label"])}


def streams(db, data):
    inputs.fields(data, (), ("limit", "inventory_version"))
    limit = inputs.number(data.get("limit", 15), "limit", 1, 100)
    version = data.get("inventory_version")
    if version is not None:
        version = inputs.number(version, "inventory_version", 1, 2**62)
    rows = db.execute("""
        SELECT a.* FROM measurement_frames a WHERE NOT EXISTS (
            SELECT 1 FROM measurement_frames b WHERE b.stream=a.stream AND b.revision>a.revision
        ) AND (? IS NULL OR a.inventory_version=?) ORDER BY at DESC, stream LIMIT ?
    """, (version, version, limit))
    return {"streams": [Snapshot.from_row(row).describe() for row in rows]}


def current_version(db, stream):
    latest = load(db, stream)
    if latest is None:
        raise ServiceError(409, "measurement_missing", "Supply a measured frame before requesting recommendations")
    return latest
