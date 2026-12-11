"""Create recommendations against a precise evidence revision and release only current clean plans."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import diagnostics, inventory as inputs, observations


REQUEST = ("stream", "request_id")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS dispatch_proposals (
            request_id TEXT PRIMARY KEY, stream TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL,
            inventory_version INTEGER NOT NULL REFERENCES feed_publications(version), criteria TEXT NOT NULL,
            recommendation TEXT NOT NULL, FOREIGN KEY(stream, revision) REFERENCES measurement_frames(stream, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS release_register (
            receipt TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE REFERENCES dispatch_proposals(request_id),
            operator TEXT NOT NULL, released_at INTEGER NOT NULL, selection TEXT NOT NULL
        )
    """)


def load(db, request_id):
    row = db.execute("SELECT * FROM dispatch_proposals WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "recommendation_unknown", "No recommendation with this request identity")
    return row


def compose(db, data, rule):
    inputs.fields(data, (*REQUEST, *rule.REQUIRED), rule.OPTIONAL)
    identity = inputs.token(data["request_id"], "request_id")
    stream = inputs.token(data["stream"], "stream")
    request = rule.query({key: value for key, value in data.items() if key not in REQUEST})
    checksum = payload_hash(data)
    existing = db.execute("SELECT digest, recommendation FROM dispatch_proposals WHERE request_id=?",
                          (identity,)).fetchone()
    if existing:
        if existing["digest"] != checksum:
            raise ServiceError(409, "request_conflict", "Request identifier already names different criteria")
        return json.loads(existing["recommendation"])
    frame = observations.load(db, stream)
    if frame is None:
        raise ServiceError(409, "measurement_missing", "Supply a measured frame before requesting recommendations")
    active = inputs.active(db)
    if frame.inventory_version != active["version"]:
        raise ServiceError(409, "inventory_moved", "Record a frame against the active inventory version")
    inventory = observations.known_inventory(db, frame)
    health = diagnostics.get(db, stream, frame.revision)
    if health["incident_count"]:
        options = []
        reason = "invariant_hold"
    else:
        options = rule.rank(inventory, frame.rows, request, frame.at)
        reason = "ready" if options else "no_match"
    seen = set()
    for item in options:
        if not isinstance(item["id"], str) or not 1 <= len(item["id"]) <= 260 or item["id"] in seen:
            raise RuntimeError("Ranking emitted invalid option identifiers")
        seen.add(item["id"])
    report = {"request_id": identity, "stream": stream, "revision": frame.revision, "inventory_version": active["version"],
              "status": reason, "options": options, "incident_count": health["incident_count"],
              "open_rules": sorted(health["counts_by_rule"]), "frame_digest": frame.digest}
    db.execute("INSERT INTO dispatch_proposals VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, stream, frame.revision, checksum, active["version"], encode(request), encode(report)))
    return report


def verify(db, row):
    latest = observations.load(db, row["stream"])
    active = inputs.active(db)
    if row["inventory_version"] != active["version"]:
        return "inventory_moved"
    if row["revision"] != latest.revision:
        return "measurements_moved"
    return json.loads(row["recommendation"])["status"]


def inspect(db, data):
    inputs.fields(data, ("request_id",))
    row = load(db, inputs.token(data["request_id"], "request_id"))
    return json.loads(row["recommendation"]) | {"criteria": json.loads(row["criteria"]), "validity": verify(db, row)}


def release(db, data):
    inputs.fields(data, ("receipt", "request_id", "operator", "option_id", "released_at"))
    receipt = inputs.token(data["receipt"], "receipt")
    identity = inputs.token(data["request_id"], "request_id")
    operator = inputs.token(data["operator"], "operator")
    at = inputs.timestamp(data["released_at"], "released_at")
    target = data["option_id"]
    if not isinstance(target, str) or not 1 <= len(target) <= 260:
        raise ValueError("option_id must identify a listed recommendation")
    row = load(db, identity)
    previous = db.execute("SELECT * FROM release_register WHERE receipt=?", (receipt,)).fetchone()
    if previous:
        if (previous["request_id"], previous["operator"], previous["released_at"], json.loads(previous["selection"])["id"]) == (identity, operator, at, target):
            return public_receipt(previous, row)
        raise ServiceError(409, "receipt_conflict", "Receipt identifier already names another dispatch")
    status = verify(db, row)
    if status != "ready":
        raise ServiceError(409, status, "Dispatch requires a current, eligible recommendation")
    frame = observations.load(db, row["stream"], row["revision"])
    if at < frame.at:
        raise ValueError("Release time cannot predate the measured frame")
    candidate = next((item for item in json.loads(row["recommendation"])["options"] if item["id"] == target), None)
    if candidate is None:
        raise ServiceError(404, "option_unknown", "No such option in the recommendation")
    if "release_until" in candidate and at > candidate["release_until"]:
        raise ServiceError(409, "option_window_elapsed", "The selected option has already reached its start window")
    db.execute("INSERT INTO release_register VALUES (?, ?, ?, ?, ?)", (receipt, identity, operator, at, encode(candidate)))
    written = db.execute("SELECT * FROM release_register WHERE receipt=?", (receipt,)).fetchone()
    return public_receipt(written, row)


def public_receipt(receipt, proposal):
    return dict(receipt) | {"selection": json.loads(receipt["selection"]), "status": "released",
                            "stream": proposal["stream"], "revision": proposal["revision"],
                            "inventory_version": proposal["inventory_version"]}


def receipt_detail(db, data):
    inputs.fields(data, ("receipt",))
    token = inputs.token(data["receipt"], "receipt")
    row = db.execute("SELECT * FROM release_register WHERE receipt=?", (token,)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No dispatch receipt with this identifier")
    proposal = load(db, row["request_id"])
    return public_receipt(row, proposal) | {"current_validity": verify(db, proposal)}


def release_history(db, data):
    inputs.fields(data, ("stream",), ("limit",))
    stream = inputs.token(data["stream"], "stream")
    limit = inputs.number(data.get("limit", 15), "limit", 1, 100)
    rows = db.execute("""
        SELECT r.*, p.stream, p.revision, p.inventory_version FROM release_register r
        JOIN dispatch_proposals p USING(request_id) WHERE p.stream=?
        ORDER BY released_at DESC, receipt LIMIT ?
    """, (stream, limit))
    return {"stream": stream, "receipts": [public_receipt(row, row) for row in rows]}
