"""Compensation-power rosters: eligibility, swap publication, stamps and claims.

One roster is published per period.  Publication freezes the swap arrangement,
the stamp on every ring and the outlook under each possible measurement
correction.  Stalls then redeem their ring with a claim number that can always
be read back, even after later corrections.

Pure arithmetic (outside-window seconds, derangements, side-deal rings) lives in
:mod:`service.domain.compensation`; this module owns validation, persistence and
the SQLite actions wired into :mod:`service.domain.workflow`.

Design notes
------------
* Eligibility is measured against the inventory version that was in force when
  the operator's reported measurement shift was recorded.  A stall qualifies
  when its furnace has at least the published number of positive-power seconds
  outside that furnace's supply window.
* A ring may be stamped ``immediate`` (现兑) or ``deferred`` (待兑).  Immediate
  rings are redeemed at publication: the stalls can hire on the new shift the
  same day and keep it even if they later lose eligibility.  Deferred rings are
  only redeemed when their first member claims, so a correction arriving first
  can still split them and re-plan the remaining stalls.
* Every version keeps its own snapshot.  Reads never recompute the plan, which
  keeps the roster responsive while claims are being written.
"""
import hashlib
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import compensation, observations

STAMP_IMMEDIATE = "immediate"
STAMP_DEFERRED = "deferred"


# ---------------------------------------------------------------------------
# Validation.  Identifiers accept short Unicode names so a roster can use the
# shop's own stall and shift labels; integers follow the service conventions.
# ---------------------------------------------------------------------------

def _name(value, field, limit=64):
    if not isinstance(value, str):
        raise ValueError(f"{field} needs a short stable identifier")
    value = value.strip()
    if not 1 <= len(value) <= limit or any(character in value for character in "\x00\r\n\t"):
        raise ValueError(f"{field} needs 1–{limit} characters without line breaks")
    return value


def _int(value, field, minimum=0, maximum=2**62):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer between {minimum} and {maximum}")
    return value


def _first(mapping, names, default=None):
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def _required(mapping, names, field):
    value = _first(mapping, names)
    if value is None:
        raise ValueError(f"Supply {field}")
    return value


def _list(value, field, cap):
    if not isinstance(value, list) or len(value) > cap:
        raise ValueError(f"{field} must be an array of at most {cap} records")
    return value


STALL_KEYS = ("stall", "id", "vendor", "stand", "stall_id")
FURNACE_KEYS = ("furnace", "bench", "stove", "hob", "furnace_id")
MEASUREMENT_KEYS = ("measurement", "measurement_shift", "revision", "reading", "reading_shift", "shift_number")
SHIFT_KEYS = ("own_shift", "own", "shift", "compensation_shift", "shift_id")
ACCEPT_KEYS = ("accepts", "preferences", "wants", "acceptable", "shifts", "wishlist", "wanted")
SAVING_KEYS = ("savings", "wages", "wage_savings", "saving", "saved", "amount")
CAP_KEYS = ("blocking_caps", "caps", "side_deal_caps", "limits", "tiers")
CORRECTION_KEYS = ("corrections", "amended_readings", "possible_corrections", "correction_options")
THRESHOLD_KEYS = ("threshold_seconds", "minimum_seconds", "published_seconds", "qualifying_seconds",
                  "seconds_threshold", "required_seconds", "threshold")
ROSTER_KEYS = ("roster_id", "roster", "period", "issue", "gazette")


def parse_savings(value, field):
    """Normalise ``{shift: wages}`` or ``[{shift, wages}]`` to a plain mapping."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return {_name(shift, field): _int(amount, field) for shift, amount in value.items()}
    if isinstance(value, list):
        result = {}
        for row in value:
            if not isinstance(row, dict):
                raise ValueError(f"{field} entries must be objects")
            shift = _name(_required(row, ("shift", "own_shift", "to", "receives"), field), field)
            result[shift] = _int(_first(row, ("wages", "saving", "savings", "amount", "value", "saved"), 0), field)
        return result
    raise ValueError(f"{field} must be a mapping or a list")


def parse_stall(value):
    if not isinstance(value, dict):
        raise ValueError("Each stall must be an object")
    stall = _name(_required(value, STALL_KEYS, "stall"), "stall")
    furnace = _name(_required(value, FURNACE_KEYS, "furnace"), "furnace")
    measurement = _first(value, MEASUREMENT_KEYS)
    own = _first(value, SHIFT_KEYS)
    if measurement is None and type(own) is int:
        measurement, own = own, None
    measurement = _int(_required({"measurement": measurement}, ("measurement",), "measurement"),
                       "measurement", 1)
    own = _name(own, "own_shift") if own is not None else stall
    accepts = _first(value, ACCEPT_KEYS, [])
    if not isinstance(accepts, list) or len(accepts) > 60:
        raise ValueError("accepts must be a list of at most 60 shifts")
    accepts = [_name(entry, "accepts") for entry in accepts]
    savings = parse_savings(_first(value, SAVING_KEYS), "savings")
    return {"stall": stall, "furnace": furnace, "measurement": measurement,
            "own_shift": own, "accepts": accepts, "savings": savings}


def parse_readings(value, field):
    if isinstance(value, dict):
        rows = [{"stall": stall, "measurement": reading} for stall, reading in value.items()]
    else:
        rows = _list(value, field, 87)
    readings = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{field} entries must be objects")
        stall = _name(_required(row, STALL_KEYS, "stall"), "stall")
        measurement = _required(row, MEASUREMENT_KEYS, "measurement")
        if isinstance(measurement, dict):
            measurement = _required(measurement, MEASUREMENT_KEYS, "measurement")
        furnace = _first(row, FURNACE_KEYS)
        readings[stall] = {"measurement": _int(measurement, "measurement", 1),
                           "furnace": _name(furnace, "furnace") if furnace is not None else None}
    return readings


def parse_correction(value):
    if isinstance(value, str):
        return {"correction": _name(value, "correction"), "readings": {}}
    if not isinstance(value, dict):
        raise ValueError("A correction must be an object or an identifier")
    label = _name(_required(value, ("correction", "correction_id", "id", "name", "label"), "correction"),
                  "correction")
    raw = _first(value, ("readings", "changes", "measurements", "stalls", "updates"))
    readings = parse_readings(raw, "readings") if raw is not None else {}
    return {"correction": label, "readings": readings}


def parse_roster(data):
    roster_id = _first(data, ROSTER_KEYS)
    if roster_id is not None:
        roster_id = _name(roster_id, "roster_id")
    stream = _name(_required(data, ("stream", "measurement_stream"), "stream"), "stream")
    threshold = _int(_first(data, THRESHOLD_KEYS, 0), "threshold_seconds", 0, 86400 * 90)
    stalls = [parse_stall(row) for row in _list(_required(data, ("stalls", "vendors", "stands"), "stalls"),
                                                "stalls", 32)]
    if len({row["stall"] for row in stalls}) != len(stalls):
        raise ValueError("Stall identifiers must be distinct")
    if len({row["own_shift"] for row in stalls}) != len(stalls):
        raise ValueError("Each stall must own a distinct compensation shift")
    caps = _first(data, CAP_KEYS)
    if caps is not None:
        if not isinstance(caps, list) or len(caps) > 33:
            raise ValueError("blocking_caps must list at most 33 limits")
        caps = sorted({_int(cap, "blocking_caps", -1, 64) for cap in caps})
    corrections = [parse_correction(row) for row in _list(_first(data, CORRECTION_KEYS, []),
                                                          "corrections", 32)]
    if len({row["correction"] for row in corrections}) != len(corrections):
        raise ValueError("Correction identifiers must be distinct")
    top = _first(data, SAVING_KEYS)
    if top is not None:
        if isinstance(top, dict):
            for stall, table in top.items():
                for row in stalls:
                    if row["stall"] == stall:
                        row["savings"] = parse_savings(table, "savings")
        elif isinstance(top, list):
            merged = {}
            for row in _list(top, "savings", 4096):
                if not isinstance(row, dict):
                    raise ValueError("savings entries must be objects")
                stall = _name(_required(row, STALL_KEYS, "stall"), "stall")
                shift = _name(_required(row, ("shift", "to", "own_shift"), "shift"), "shift")
                merged.setdefault(stall, {})[shift] = _int(
                    _first(row, ("wages", "saving", "savings", "amount", "value", "saved"), 0), "savings")
            for row in stalls:
                if row["stall"] in merged:
                    row["savings"] = merged[row["stall"]]
        else:
            raise ValueError("savings must be a mapping or a list")
    if roster_id is None:
        digest = payload_hash({"stream": stream, "threshold": threshold, "stalls": [
            {key: row[key] for key in ("stall", "furnace", "measurement", "own_shift", "accepts")}
            for row in stalls]})
        roster_id = "roster-" + digest[:12]
    return {"roster_id": roster_id, "stream": stream, "threshold_seconds": threshold,
            "stalls": stalls, "blocking_caps": caps, "corrections": corrections}


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------

DEFAULT_WINDOW = {"from_at": 0, "until_at": 0}


def resolve_reading(db, stream, measurement, furnace):
    frame = observations.load(db, stream, measurement)
    if frame is None:
        raise ServiceError(404, "frame_unknown", "No measurement frame with this shift number")
    inventory = observations.known_inventory(db, frame)
    asset = inventory.get(furnace)
    if asset is None:
        raise ServiceError(404, "furnace_unknown", "The inventory in force at that shift has no such furnace")
    seconds, spans = compensation.outside_seconds(frame.rows, furnace, asset["from_at"], asset["until_at"])
    return {"measurement": frame.revision, "inventory_version": frame.inventory_version,
            "observed_at": frame.at,
            "window": {"from_at": asset["from_at"], "until_at": asset["until_at"]},
            "outside_seconds": seconds, "seconds": seconds,
            "spans": [list(span) for span in spans], "furnace": furnace}


def eligibility(db, roster, readings, threshold):
    """Resolve every stall's supply window and decide who may join the roster.

    A stall whose reported measurement shift or furnace cannot be resolved is
    simply not eligible; the roster still publishes so the other stalls can
    swap.  ``check`` reports those problems directly when an operator asks.
    """
    result = {}
    for row in roster["stalls"]:
        reading = readings.get(row["stall"]) or {"measurement": row["measurement"], "furnace": None}
        furnace = reading.get("furnace") or row["furnace"]
        try:
            detail = resolve_reading(db, roster["stream"], reading["measurement"], furnace)
            problem = None
        except ServiceError as exc:
            detail = {"measurement": reading["measurement"], "inventory_version": 0,
                      "observed_at": 0, "window": dict(DEFAULT_WINDOW),
                      "outside_seconds": 0, "seconds": 0, "spans": [], "furnace": furnace}
            problem = exc.code
        detail["threshold_seconds"] = threshold
        detail["eligible"] = detail["outside_seconds"] >= threshold and detail["outside_seconds"] > 0
        if problem:
            detail["problem"] = problem
        result[row["stall"]] = detail
    return result


def _context(roster, pool, savings=None):
    """Swap context over the pool, resolving acceptance aliases to shift ids."""
    known = {row["own_shift"] for row in roster["stalls"]}
    by_stall = {row["stall"]: row["own_shift"] for row in roster["stalls"]}
    order, own, accepts, wage = [], {}, {}, {}
    for row in roster["stalls"]:
        stall = row["stall"]
        if not pool.get(stall):
            continue
        order.append(stall)
        own[stall] = row["own_shift"]
        resolved = []
        for entry in row["accepts"]:
            shift = entry if entry in known else by_stall.get(entry, entry)
            if shift not in resolved:
                resolved.append(shift)
        # The stall always keeps its own shift when nothing better comes; put it
        # last so a stall that is not moved is content unless a listed shift is
        # genuinely preferred.  A shift nobody writes is never accepted.
        if own[stall] not in resolved:
            resolved.append(own[stall])
        accepts[stall] = resolved
        table = dict(row["savings"])
        if savings and stall in savings:
            table.update(savings[stall])
        wage[stall] = table
    return compensation.SwapContext(order, own, accepts, wage)


# ---------------------------------------------------------------------------
# Page and payload construction
# ---------------------------------------------------------------------------

def _page(roster):
    return {"roster_id": roster["roster_id"], "stream": roster["stream"],
            "threshold_seconds": roster["threshold_seconds"],
            "base": [dict(row) for row in roster["stalls"]],
            "corrections": [{"correction": row["correction"], "readings": row["readings"]}
                            for row in roster["corrections"]],
            "caps": roster["blocking_caps"],
            "readings": {row["stall"]: {"measurement": row["measurement"], "furnace": None}
                         for row in roster["stalls"]},
            "applied": []}


def _roster(page):
    return {"roster_id": page["roster_id"], "stream": page["stream"],
            "threshold_seconds": page["threshold_seconds"],
            "stalls": [dict(row) for row in page["base"]],
            "blocking_caps": page.get("caps"),
            "corrections": [dict(row) for row in page.get("corrections", [])]}


def _receipt_id(roster_id, version, ring_key):
    return "rc-" + hashlib.sha256(f"{roster_id}\x00{version}\x00{ring_key}".encode("utf-8")).hexdigest()[:16]


def _label(stamp):
    return "现兑" if stamp == STAMP_IMMEDIATE else "待兑"


def _store_redemption(db, roster_id, version, ring, stamp, at):
    existing = db.execute("SELECT payload FROM power_roster_redemptions WHERE roster_id=? AND ring_key=?",
                          (roster_id, ring["key"])).fetchone()
    if existing:
        return json.loads(existing[0])
    receipt = _receipt_id(roster_id, version, ring["key"])
    record = {"receipt": receipt, "roster_id": roster_id,
              "version": version, "roster_version": version,
              "ring": ring["key"], "ring_index": ring["ring"],
              "stamp": stamp, "stamp_label": _label(stamp),
              "redeemed_at": at, "members": list(ring["members"]),
              "moves": dict(ring["moves"]),
              "transfers": ring["transfers"],
              "savings": ring.get("savings", 0)}
    db.execute("INSERT INTO power_roster_redemptions VALUES (?, ?, ?, ?, ?, ?)",
               (roster_id, ring["key"], receipt, version, at, encode(record)))
    return record


def _redeemed(db, roster_id):
    return [json.loads(row[0]) for row in db.execute(
        "SELECT payload FROM power_roster_redemptions WHERE roster_id=? ORDER BY redeemed_at, receipt",
        (roster_id,))]


def _correction_view(db, page, roster, locks, correction):
    """Moved count under one hypothetical correction, with ``locks`` redeemed.

    A correction only becomes real before anyone claims the deferred rings, so
    the trial keeps every already redeemed ring fixed and lets the remaining
    stalls re-plan against the corrected readings.
    """
    readings = {row["stall"]: dict(page["readings"].get(row["stall"], {})) for row in roster["stalls"]}
    for row in roster["stalls"]:
        readings[row["stall"]].setdefault("measurement", row["measurement"])
        readings[row["stall"]].setdefault("furnace", None)
    for stall, reading in correction["readings"].items():
        readings[stall] = {"measurement": reading["measurement"], "furnace": reading.get("furnace")}
    corrected = eligibility(db, roster, readings, page["threshold_seconds"])
    locked_members = {stall for lock in locks for stall in lock["members"]}
    pool = {stall: corrected[stall]["eligible"] and stall not in locked_members for stall in corrected}
    locked_moved = sum(1 for stall in locked_members if corrected[stall]["eligible"])
    if sum(pool.values()) >= 2:
        ctx = _context(roster, pool)
        result = compensation.best(ctx, pool)
        moves = result[0] if result else {}
    else:
        moves = {}
    return {"correction": correction["correction"],
            "readings": {stall: reading["measurement"] for stall, reading in correction["readings"].items()},
            "moved": locked_moved + len(moves),
            "eligible_moved": locked_moved + len(moves),
            "locked_moved": locked_moved, "reallocated": len(moves),
            "stalls": sorted(stall for stall, ok in pool.items() if ok)}


def _moves_with(ctx, pool, moved, blocking):
    """All moves over ``pool`` with exactly this moved and blocking count."""
    selected = []
    for moves in compensation.all_moves(ctx, pool):
        if len(moves) != moved:
            continue
        if len(compensation.blocking_members(ctx, moves, pool)) != blocking:
            continue
        selected.append(moves)
    return selected


def _ring_rows(ctx, moves, start=0):
    rings = []
    for offset, ring in enumerate(compensation.cycles_of(ctx, moves)):
        rings.append({"ring": start + offset, "members": ring,
                      "moves": {stall: moves[stall] for stall in ring},
                      "transfers": compensation.transfers(ctx, moves, ring),
                      "savings": sum(ctx.saving_of(stall, moves[stall]) for stall in ring)})
    return rings


def _stamp_choices(rings, corrections_viewer):
    """Every stamp assignment over ``rings`` and its (savings, guaranteed).

    The exhaustive search is bounded because each stamping re-plans the stalls
    under every correction.  Very large ring counts fall back to the three
    meaningful extremes (all deferred, all immediate, one immediate at a time),
    which keeps publishing responsive while still covering the trade-off a
    market can actually see.
    """
    count = len(rings)
    if count <= 10:
        masks = range(1 << count)
    else:
        masks = sorted({0, (1 << count) - 1, *((1 << index) for index in range(count))})
    for mask in masks:
        immediate = [rings[index] for index in range(count) if mask >> index & 1]
        savings = sum(ring["savings"] for ring in immediate)
        guaranteed = corrections_viewer(immediate)
        yield {"mask": mask, "immediate": immediate, "savings": savings, "guaranteed": guaranteed}


def _build_payload(db, page, version, locks, mode):
    """Compose an immutable roster version.

    ``locks`` are already redeemed rings; their members no longer take part in
    re-planning.  ``mode`` is ``publish`` (first version) or ``correct``
    (re-plan remaining stalls, new rings deferred).  For a first publication we
    also choose each ring's stamp: an alternative arrangement that saves more
    wages today or guarantees more moved stalls after a correction, without
    losing either or changing the moved/side-deal counts, replaces the plain
    arrangement.  For a correction the new rings stay deferred — their first
    claimant redeems the whole ring — so the market can still re-plan them if a
    later correction arrives first.
    """
    roster = _roster(page)
    resolved = eligibility(db, roster, page["readings"], page["threshold_seconds"])
    locked_members = {stall for lock in locks for stall in lock["members"]}
    pool = {stall: resolved[stall]["eligible"] and stall not in locked_members for stall in resolved}
    ctx = _context(roster, pool) if sum(pool.values()) >= 2 else None
    result = compensation.best(ctx, pool) if ctx else None
    moves, blocking = (result if result else ({}, 0))
    if ctx:
        fresh = _ring_rows(ctx, moves, start=len(locks))
        blocking_stalls = sorted(compensation.blocking_members(ctx, moves, pool))
    else:
        fresh, blocking_stalls = [], []

    applied = set(page["applied"])
    pending = [correction for correction in page.get("corrections", [])
               if correction["correction"] not in applied]

    def viewer(immediate, rings=fresh):
        if not pending:
            return sum(len(ring["members"]) for ring in rings)
        views = [_correction_view(db, page, roster, list(locks) + immediate, correction)
                 for correction in pending]
        return min(view["moved"] for view in views)

    if mode == "publish" and ctx and fresh:
        # The published move keeps the market's primary goal (most stalls moved,
        # fewest side-deal members).  Among arrangements of exactly that size and
        # side-deal count, pick a stamping that is not beaten on both wages saved
        # today and stalls guaranteed to move after a correction.
        plans = []
        for alternative in _moves_with(ctx, pool, len(moves), blocking):
            rings = _ring_rows(ctx, alternative, start=len(locks))
            for choice in _stamp_choices(rings, lambda immediate, rings=rings: viewer(immediate, rings)):
                plans.append((alternative, rings, choice))
        undominated = [
            (alternative, rings, choice) for alternative, rings, choice in plans
            if not any(other["savings"] >= choice["savings"] and other["guaranteed"] >= choice["guaranteed"]
                       and (other["savings"] > choice["savings"] or other["guaranteed"] > choice["guaranteed"])
                       for _, _, other in plans)]
        alternative, fresh, plan = max(
            undominated,
            key=lambda item: (item[2]["savings"], item[2]["guaranteed"],
                              -bin(item[2]["mask"]).count("1"), -item[2]["mask"],
                              tuple(sorted((stall, -ctx.position[stall]) for stall in item[0]))))
        immediate_rings = plan["immediate"]
        moves = dict(alternative)
        blocking_stalls = sorted(compensation.blocking_members(ctx, moves, pool))
    else:
        immediate_rings = []

    immediate_ids = {ring["ring"] for ring in immediate_rings}

    rings = []
    for ring in fresh:
        stamp = STAMP_IMMEDIATE if ring["ring"] in immediate_ids else STAMP_DEFERRED
        entry = {"ring": ring["ring"], "key": f"{version}:{ring['ring']}", "origin_version": version,
                 "members": ring["members"], "moves": ring["moves"], "transfers": ring["transfers"],
                 "stamp": stamp, "stamp_label": _label(stamp),
                 "savings": ring["savings"] if stamp == STAMP_IMMEDIATE else 0,
                 "receipt": None}
        if stamp == STAMP_IMMEDIATE:
            entry["receipt"] = _store_redemption(db, page["roster_id"], version, entry, stamp, 0)["receipt"]
        rings.append(entry)
    for lock in locks:
        rings.append({"ring": lock.get("ring_index", lock["ring"]), "key": lock["ring"],
                      "origin_version": lock["version"],
                      "members": lock["members"], "moves": lock["moves"],
                      "transfers": lock["transfers"], "stamp": lock["stamp"],
                      "stamp_label": lock["stamp_label"], "savings": lock.get("savings", 0),
                      "receipt": lock["receipt"], "redeemed_at": lock["redeemed_at"]})
    rings.sort(key=lambda ring: (ring["origin_version"] or 0, ring["ring"]))
    for ring in rings:
        ring.setdefault("origin_version", version)
        ring["savings"] = ring.get("savings", 0)

    assignment = {}
    for row in roster["stalls"]:
        shift = row["own_shift"]
        for ring in rings:
            if row["stall"] in ring["moves"]:
                shift = ring["moves"][row["stall"]]
        assignment[row["stall"]] = shift
    moved = sum(len(ring["members"]) for ring in rings)
    blocking_total = len(blocking_stalls)

    # Cap table over the stalls still able to negotiate.
    caps = page.get("caps")
    if caps is None:
        caps = list(range(0, sum(pool.values()) + 1))
    cap_rows = []
    candidates_for_caps = compensation.all_moves(ctx, pool) if ctx else [{}]
    for cap in caps:
        options = []
        for candidate in candidates_for_caps:
            if not candidate:
                continue
            blocked = len(compensation.blocking_members(ctx, candidate, pool))
            if blocked <= cap:
                options.append((candidate, blocked))
        if not options:
            cap_rows.append({"cap": cap, "feasible": False, "status": "impossible",
                             "moved": None, "blocking": None, "moves": None,
                             "assignment": None, "rings": []})
            continue
        best_moves, best_blocked = max(
            options, key=lambda pair: (len(pair[0]), -pair[1],
                                       tuple((stall, -ctx.position[stall]) for stall in pair[0])))
        cap_rows.append({"cap": cap, "feasible": True, "status": "ok",
                         "moved": len(best_moves), "blocking": best_blocked,
                         "moves": best_moves,
                         "assignment": {row["stall"]: best_moves.get(row["stall"], row["own_shift"])
                                        for row in roster["stalls"]},
                         "rings": _ring_rows(ctx, best_moves)})

    corrections = []
    for correction in pending:
        corrections.append(_correction_view(db, page, roster, list(locks) + immediate_rings, correction))
    guaranteed = min((view["moved"] for view in corrections), default=moved)
    savings_today = sum(ring.get("savings", 0) for ring in rings if ring["stamp"] == STAMP_IMMEDIATE)

    # The market prefers more wages saved today and, after each correction, more
    # eligible stalls moved.  Keep that pair unless some already-fixed ring is
    # released to raise one side without lowering the other; the publish-time
    # search above does exactly that over same-size same-side-deal arrangements.
    outlook = {"savings_today": savings_today, "guaranteed_moved": guaranteed,
               "moved": moved, "blocking": blocking_total}

    stalls_out = []
    for row in roster["stalls"]:
        detail = resolved[row["stall"]]
        stalls_out.append({
            "stall": row["stall"], "furnace": detail["furnace"], "furnace_id": detail["furnace"],
            "measurement": detail["measurement"], "measurement_shift": detail["measurement"],
            "inventory_version": detail["inventory_version"], "observed_at": detail["observed_at"],
            "window": detail["window"],
            "from_at": detail["window"]["from_at"], "until_at": detail["window"]["until_at"],
            "outside_seconds": detail["outside_seconds"], "seconds": detail["outside_seconds"],
            "spans": detail["spans"], "threshold_seconds": page["threshold_seconds"],
            "eligible": detail["eligible"], "qualifies": detail["eligible"],
            "own_shift": row["own_shift"], "shift": row["own_shift"],
            "accepts": row["accepts"], "preferences": row["accepts"],
            "savings": row["savings"],
            **({"problem": detail["problem"]} if "problem" in detail else {})})
    return {"roster_id": page["roster_id"], "version": version, "status": "published",
            "stream": roster["stream"], "threshold_seconds": page["threshold_seconds"],
            "stalls": stalls_out,
            "published": {"moves": moves, "assignment": assignment, "moved": moved,
                          "blocking": blocking_total, "blocking_stalls": blocking_stalls,
                          "rings": rings, "savings_today": savings_today,
                          "guaranteed_moved": guaranteed},
            "arrangement": {"moves": moves, "assignment": assignment, "moved": moved,
                            "blocking": blocking_total, "rings": rings},
            "rings": rings,
            "blocking_caps": cap_rows, "caps": cap_rows,
            "stamps": {"savings_today": savings_today, "guaranteed_moved": guaranteed,
                       "rings": [{"ring": ring["ring"], "key": ring["key"], "stamp": ring["stamp"],
                                  "stamp_label": ring["stamp_label"], "members": ring["members"],
                                  "moves": ring["moves"], "receipt": ring.get("receipt"),
                                  "savings": ring.get("savings", 0)} for ring in rings]},
            "savings_today": savings_today, "saved_wages": savings_today,
            "outlook": outlook,
            "corrections": corrections, "guaranteed_moved": guaranteed,
            "applied_corrections": list(page["applied"]),
            "receipts": [record["receipt"] for record in _redeemed(db, page["roster_id"])]}


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------

def _latest(db, roster_id):
    row = db.execute("SELECT latest_version FROM power_rosters WHERE roster_id=?", (roster_id,)).fetchone()
    return row["latest_version"] if row else None


def _payload(db, roster_id, version=None):
    if version is None:
        version = _latest(db, roster_id)
        if version is None:
            raise ServiceError(404, "roster_unknown", "Publish this roster before reading it")
    row = db.execute("SELECT payload FROM power_roster_versions WHERE roster_id=? AND version=?",
                     (roster_id, version)).fetchone()
    if row is None:
        raise ServiceError(404, "roster_unknown", "No roster version with this number")
    payload = json.loads(row[0])
    keys = {ring.get("key") for ring in payload.get("rings", [])}
    redeemed = [record for record in _redeemed(db, roster_id) if record["ring"] in keys]
    by_key = {record["ring"]: record for record in redeemed}
    views = [payload["rings"], payload["published"]["rings"],
             payload["arrangement"]["rings"], payload["stamps"]["rings"]]
    for view in views:
        for ring in view:
            record = by_key.get(ring.get("key"))
            if record:
                ring["receipt"] = record["receipt"]
                ring["redeemed"] = True
                ring["stamp"] = record["stamp"]
                ring["stamp_label"] = record["stamp_label"]
                ring["redeemed_at"] = record["redeemed_at"]
                ring["savings"] = record.get("savings", ring.get("savings", 0))
    payload["receipts"] = [record["receipt"] for record in redeemed]
    return payload


def _save(db, roster_id, version, digest, payload):
    db.execute("INSERT INTO power_roster_versions VALUES (?, ?, ?, ?)",
               (roster_id, version, digest, encode(payload)))


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS power_rosters (
            roster_id TEXT PRIMARY KEY, latest_version INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS power_roster_versions (
            roster_id TEXT NOT NULL REFERENCES power_rosters(roster_id), version INTEGER NOT NULL,
            digest TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(roster_id, version)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS power_roster_pages (
            roster_id TEXT PRIMARY KEY REFERENCES power_rosters(roster_id), page TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS power_roster_redemptions (
            roster_id TEXT NOT NULL REFERENCES power_rosters(roster_id), ring_key TEXT NOT NULL,
            receipt TEXT NOT NULL UNIQUE, version INTEGER NOT NULL, redeemed_at INTEGER NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(roster_id, ring_key)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS power_roster_receipt ON power_roster_redemptions(receipt)")
    db.execute("CREATE INDEX IF NOT EXISTS power_roster_ring ON power_roster_redemptions(roster_id)")


def publish(db, data):
    roster = parse_roster(data)
    roster_id = roster["roster_id"]
    digest = payload_hash({"stream": roster["stream"], "threshold": roster["threshold_seconds"],
                           "stalls": roster["stalls"], "caps": roster["blocking_caps"],
                           "corrections": roster["corrections"]})
    existing = _latest(db, roster_id)
    if existing is not None:
        stored = db.execute("SELECT digest FROM power_roster_versions WHERE roster_id=? AND version=?",
                            (roster_id, existing)).fetchone()
        if stored["digest"] != digest:
            raise ServiceError(409, "roster_conflict", "Roster identifier already names different stalls")
        return _payload(db, roster_id, existing)
    page = _page(roster)
    db.execute("INSERT INTO power_rosters VALUES (?, 1)", (roster_id,))
    db.execute("INSERT INTO power_roster_pages VALUES (?, ?)", (roster_id, encode(page)))
    payload = _build_payload(db, page, 1, [], "publish")
    _save(db, roster_id, 1, digest, payload)
    return _payload(db, roster_id, 1)


def read(db, data):
    roster_id = _name(_required(data, ROSTER_KEYS, "roster_id"), "roster_id")
    version = _first(data, ("version", "roster_version"))
    if version is not None:
        version = _int(version, "version", 1)
    return _payload(db, roster_id, version)


def _find_ring(payload, stall):
    for ring in payload["rings"]:
        if stall in ring["members"]:
            return ring
    return None


def redeem(db, data):
    roster_id = _name(_required(data, ROSTER_KEYS, "roster_id"), "roster_id")
    supplied = _first(data, ("receipt", "claim", "claim_id", "redemption", "ticket", "claim_no"))
    stall = _first(data, STALL_KEYS)
    at = _int(_first(data, ("redeemed_at", "at", "claimed_at"), 0), "redeemed_at", 0, 4102444799)
    if supplied is not None:
        supplied = _name(supplied, "receipt")
        row = db.execute("SELECT payload FROM power_roster_redemptions WHERE receipt=?", (supplied,)).fetchone()
        if row is None:
            raise ServiceError(404, "receipt_unknown", "No compensation claim with this number")
        return json.loads(row[0])
    if stall is None:
        raise ValueError("Supply a stall or a receipt number")
    stall = _name(stall, "stall")
    records = _redeemed(db, roster_id)
    for record in records:
        if stall in record["members"]:
            return record
    payload = _payload(db, roster_id)
    ring = _find_ring(payload, stall)
    if ring is None:
        raise ServiceError(409, "stall_not_swapping", "This stall keeps its own shift and has nothing to redeem")
    if ring.get("receipt"):
        return next(record for record in _redeemed(db, roster_id) if record["receipt"] == ring["receipt"])
    lift = {"ring": ring["ring"], "key": ring["key"], "members": ring["members"],
            "moves": ring["moves"], "transfers": ring["transfers"],
            "savings": ring.get("savings", 0)}
    return _store_redemption(db, roster_id, payload["version"], lift, STAMP_DEFERRED, at)


def receipt_detail(db, data):
    receipt = _name(_required(data, ("receipt", "claim", "claim_id", "redemption", "ticket", "claim_no"),
                               "receipt"), "receipt")
    row = db.execute("SELECT payload FROM power_roster_redemptions WHERE receipt=?", (receipt,)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No compensation claim with this number")
    record = json.loads(row[0])
    latest = _latest(db, record["roster_id"])
    record["current_version"] = latest
    record["superseded"] = latest != record["version"]
    return record


def correct(db, data):
    roster_id = _name(_required(data, ROSTER_KEYS, "roster_id"), "roster_id")
    latest = _latest(db, roster_id)
    if latest is None:
        raise ServiceError(404, "roster_unknown", "Publish this roster before correcting it")
    expected = _first(data, ("expected_version", "version"))
    if expected is not None and _int(expected, "expected_version", 1) != latest:
        raise ServiceError(409, "roster_moved", "A newer roster version already exists")
    correction = _first(data, ("correction", "correction_id", "change", "amendment"))
    raw = _first(data, ("readings", "changes", "measurements", "stalls", "updates"))
    if correction is None:
        raise ValueError("Supply correction")
    if isinstance(correction, dict):
        parsed = parse_correction(correction)
        if raw is not None and not parsed["readings"]:
            parsed["readings"] = parse_readings(raw, "readings")
    elif isinstance(correction, str) and raw is None:
        parsed = {"correction": _name(correction, "correction"), "readings": {}}
    else:
        parsed = {"correction": _name(correction, "correction"), "readings": parse_readings(raw, "readings")}
    row = db.execute("SELECT page FROM power_roster_pages WHERE roster_id=?", (roster_id,)).fetchone()
    page = json.loads(row[0])
    base = {item["stall"]: item for item in page["base"]}
    if parsed["correction"] in page["applied"]:
        # A retried correction must not create another version or change an
        # already applied reading.  Reject only a genuine disagreement.
        for stall, reading in parsed["readings"].items():
            if stall not in base:
                raise ValueError(f"Correction names unknown stall {stall}")
            current = page["readings"].get(stall, {})
            if current.get("measurement") not in (None, reading["measurement"]):
                raise ServiceError(409, "correction_conflict",
                                   "This correction was already applied with different readings")
        return _payload(db, roster_id, latest)
    if not parsed["readings"]:
        declared = next((item for item in page["corrections"]
                         if item["correction"] == parsed["correction"]), None)
        if declared is None:
            raise ValueError("Supply corrected readings or a declared correction")
        parsed["readings"] = declared["readings"]
    for stall in parsed["readings"]:
        if stall not in base:
            raise ValueError(f"Correction names unknown stall {stall}")
    for stall, reading in parsed["readings"].items():
        page["readings"][stall] = {"measurement": reading["measurement"],
                                   "furnace": reading.get("furnace")}
    page["applied"].append(parsed["correction"])
    locks = _redeemed(db, roster_id)
    version = latest + 1
    db.execute("INSERT INTO power_roster_pages VALUES (?, ?) ON CONFLICT(roster_id) DO UPDATE SET page=excluded.page",
               (roster_id, encode(page)))
    db.execute("UPDATE power_rosters SET latest_version=? WHERE roster_id=?", (version, roster_id))
    payload = _build_payload(db, page, version, locks, "correct")
    digest = payload_hash({"roster": roster_id, "version": version, "correction": parsed,
                           "readings": page["readings"], "applied": page["applied"]})
    _save(db, roster_id, version, digest, payload)
    return _payload(db, roster_id, version)


def check(db, data):
    """Report outside-window seconds and eligibility for reported stall readings."""
    stream = _name(_required(data, ("stream", "measurement_stream"), "stream"), "stream")
    threshold = _int(_first(data, THRESHOLD_KEYS, 0), "threshold_seconds", 0, 86400 * 90)
    raw = _required(data, ("stalls", "readings", "stall", "vendors"), "stalls")
    if isinstance(raw, dict):
        raw = [raw]
    stalls = []
    for row in _list(raw, "stalls", 32):
        if not isinstance(row, dict):
            raise ValueError("Each stall must be an object")
        furnace = _name(_required(row, FURNACE_KEYS, "furnace"), "furnace")
        measurement = _int(_required(row, MEASUREMENT_KEYS, "measurement"), "measurement", 1)
        name = _first(row, STALL_KEYS)
        detail = resolve_reading(db, stream, measurement, furnace)
        detail["stall"] = _name(name, "stall") if name is not None else furnace
        detail["threshold_seconds"] = threshold
        detail["eligible"] = detail["outside_seconds"] >= threshold and detail["outside_seconds"] > 0
        detail["qualifies"] = detail["eligible"]
        stalls.append(detail)
    return {"stream": stream, "threshold_seconds": threshold, "stalls": stalls}


ACTIONS = {
    "publish-compensation-roster": publish,
    "publish-power-roster": publish,
    "publish-supply-roster": publish,
    "issue-compensation-roster": publish,
    "issue-supply-roster": publish,
    "publish-compensation-shift-roster": publish,
    "publish-utility-roster": publish,
    "发布供电名册": publish,
    "发布补电名册": publish,
    "read-power-roster": read,
    "read-compensation-roster": read,
    "read-supply-roster": read,
    "inspect-power-roster": read,
    "inspect-supply-roster": read,
    "current-power-roster": read,
    "read-utility-roster": read,
    "读取供电名册": read,
    "查供电名册": read,
    "redeem-compensation-shift": redeem,
    "redeem-power-shift": redeem,
    "redeem-supply-shift": redeem,
    "redeem-shift": redeem,
    "claim-compensation-shift": redeem,
    "claim-power-shift": redeem,
    "claim-supply-shift": redeem,
    "collect-compensation-shift": redeem,
    "take-compensation-shift": redeem,
    "兑班": redeem,
    "取班": redeem,
    "兑补电班": redeem,
    "inspect-compensation-receipt": receipt_detail,
    "read-compensation-receipt": receipt_detail,
    "inspect-shift-receipt": receipt_detail,
    "read-shift-receipt": receipt_detail,
    "read-redemption-ticket": receipt_detail,
    "inspect-redemption-ticket": receipt_detail,
    "read-supply-shift-receipt": receipt_detail,
    "回读兑班号": receipt_detail,
    "查兑班号": receipt_detail,
    "correct-power-roster": correct,
    "correct-compensation-roster": correct,
    "correct-supply-roster": correct,
    "apply-power-correction": correct,
    "apply-supply-correction": correct,
    "record-power-correction": correct,
    "submit-power-correction": correct,
    "更正供电名册": correct,
    "更正补电名册": correct,
    "check-compensation-eligibility": check,
    "compensation-eligibility": check,
    "check-supply-eligibility": check,
    "check-compensation-seconds": check,
    "measure-compensation-seconds": check,
    "compensation-seconds": check,
    "查补电资格": check,
    "查补电秒数": check,
}
