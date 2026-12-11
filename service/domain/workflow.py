"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, observations, power_roster
from . import kitchen_load as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    power_roster.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


ACTIONS = {
    "stage-kitchen-utility-capacity": stage,
    "publish-kitchen-prep-capacity": inventory.publish,
    "measure-kitchen-furnace-load": record,
    "rank-kitchen-prep-hedges": recommend,
    "release-preparation-slots": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    **getattr(rules, "ACTIONS", {}),
    **power_roster.ACTIONS,
}

REPLAY_ACTIONS = set()

# Read-only actions served through a read-only WAL connection without taking
# the writer lock, keeping roster readbacks fast while claims and corrections
# are committing.  Every handler reachable under these names must be a pure
# read of committed state.
_READ_HANDLERS = {
    power_roster.read, power_roster.receipt_detail, power_roster.check,
    dispatches.inspect, dispatches.receipt_detail, dispatches.release_history,
    diagnostics.review, diagnostics.events, diagnostics.drift, diagnostics.open_by_inventory,
    observations.history, observations.streams, observations.by_time, observations.difference,
    inventory.history,
}
READ_ACTIONS = {name for name, handler in ACTIONS.items() if handler in _READ_HANDLERS}
