"""Rank complete public-kitchen preparation alternatives under doorway and load budgets."""
from collections import defaultdict

from . import compensation, diagnostics as diag, inventory as fields

REQUIRED = ("batches", "begin", "finish", "minimum_categories", "deadline")
OPTIONAL = ("limit",)


def asset(data):
    fields.fields(data, ("id", "zone", "categories", "peak_kw", "from_at", "until_at", "readiness", "wash_seconds"))
    start, end = fields.interval(data, "from_at", "until_at")
    return {"id": fields.token(data["id"], "id"), "zone": fields.token(data["zone"], "zone"),
            "categories": fields.tags(data["categories"], "categories", 10), "peak_kw": fields.number(data["peak_kw"], "peak_kw", 1, 90),
            "from_at": start, "until_at": end, "readiness": fields.number(data["readiness"], "readiness", 1, 10),
            "wash_seconds": fields.number(data["wash_seconds"], "wash_seconds", 0, 1200)}


def measurement(data):
    fields.fields(data, ("event", "bench", "start_at", "end_at", "kw", "category"))
    left, right = fields.interval(data)
    return {"event": fields.token(data["event"], "event"), "bench": fields.token(data["bench"], "bench"),
            "category": fields.token(data["category"], "category").lower(), "start_at": left, "end_at": right,
            "kw": fields.number(data["kw"], "kw", 0, 180)}


def load_curve(rows, start, end):
    events = defaultdict(int)
    events.update({start: 0, end: 0})
    for row in rows:
        low, high = max(start, row["start_at"]), min(end, row["end_at"])
        if low < high:
            events[low] += row["kw"]
            events[high] -= row["kw"]
    level = 0
    timeline = sorted(events)
    for point, nxt in zip(timeline, timeline[1:]):
        level += events[point]
        yield point, nxt, level


def analyze(catalog, rows):
    issues, grouped = [], defaultdict(list)
    for row in rows:
        bench = catalog.get(row["bench"])
        event = row["event"]
        if not bench:
            issues.append(diag.finding("unknown_bench", event, 1, {"bench": row["bench"]}))
            continue
        grouped[bench["id"]].append(row)
        if row["category"] not in bench["categories"]:
            issues.append(diag.finding("category_scope", event, 1, {"bench": bench["id"], "category": row["category"]}))
    # Supply-window breaches are counted in distinct firing seconds per furnace:
    # a minute split across several rows still owes sixty seconds, concurrent
    # pots in one second owe one, and zero-power rows owe nothing.
    for key, data in sorted(grouped.items()):
        bench = catalog[key]
        seconds, spans = compensation.outside_seconds(data, key, bench["from_at"], bench["until_at"])
        if seconds:
            issues.append(diag.finding("utility_window", key, seconds,
                                       {"bench": key, "from_at": bench["from_at"], "until_at": bench["until_at"],
                                        "seconds": seconds, "intervals": [list(span) for span in spans]}))
    for key, data in sorted(grouped.items()):
        limit = catalog[key]["peak_kw"]
        low, high = min(row["start_at"] for row in data), max(row["end_at"] for row in data)
        spikes = [(a, b, level) for a, b, level in load_curve(data, low, high) if level > limit]
        if spikes:
            residual = sum((b - a) * (level - limit) for a, b, level in spikes)
            issues.append(diag.finding("furnace_overload_kw_seconds", key, residual, {"limit": limit, "intervals": spikes}))
        for left in data:
            for right in data:
                if left["category"] == right["category"] or left["end_at"] > right["start_at"]:
                    continue
                gap = right["start_at"] - left["end_at"]
                wash = catalog[key]["wash_seconds"]
                if gap < wash:
                    label = f'{left["event"]}+{right["event"]}'
                    issues.append(diag.finding("category_change_buffer", label, wash - gap, {"bench": key, "buffer": wash}))
    return issues


def query(data):
    start, end = fields.interval(data, "begin", "finish")
    raw = data["batches"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise ValueError("Schedule 1–5 preparation batches")
    batches = {}
    for row in raw:
        fields.fields(row, ("batch", "category", "kw", "seconds"))
        name = fields.token(row["batch"], "batch")
        if name in batches:
            raise ValueError("Batch numbers must be distinct")
        batches[name] = {"category": fields.token(row["category"], "category").lower(),
                         "kw": fields.number(row["kw"], "kw", 1, 90), "seconds": fields.number(row["seconds"], "seconds", 60, 7200)}
    deadline = fields.timestamp(data["deadline"], "deadline")
    if deadline < start:
        raise ValueError("Preparation deadline must follow the requested starting time")
    return {"batches": batches, "begin": start, "finish": min(end, deadline), "dispatch_deadline": deadline,
            "minimum_categories": fields.number(data["minimum_categories"], "minimum_categories", 1, len(batches)),
            "limit": fields.number(data.get("limit", 3), "limit", 1, 8)}


def fit(bench, running, item, request, at):
    first, last = max(at, request["begin"], bench["from_at"]), min(bench["until_at"], request["finish"])
    if first >= last or item["kw"] > bench["peak_kw"] or item["category"] not in bench["categories"]:
        return None
    buffer = bench["wash_seconds"]
    points = {first, *(row["end_at"] + (buffer if row["category"] != item["category"] else 0) for row in running)}
    for candidate in sorted(point for point in points if point >= first):
        end = candidate + item["seconds"]
        if end > last:
            break
        if any(item["category"] != row["category"] and candidate < row["end_at"] + buffer and row["start_at"] < end + buffer for row in running):
            continue
        headroom = min((bench["peak_kw"] - used - item["kw"] for _, _, used in load_curve(running, candidate, end)), default=0)
        if headroom >= 0:
            return candidate, end, headroom
    return None


def rank(catalog, rows, request, at):
    distinct = {item["category"] for item in request["batches"].values()}
    if len(distinct) < request["minimum_categories"]:
        return []
    running = defaultdict(list)
    for row in rows:
        running[row["bench"]].append(row)
    batches = sorted(request["batches"].items(), key=lambda item: (-item[1]["kw"], -item[1]["seconds"], item[0]))
    candidates = [((), ())]
    for key, item in batches:
        expanded = []
        for _, chosen in candidates:
            for bench in catalog.values():
                live = running[bench["id"]] + [old for old in chosen if old["bench"] == bench["id"]]
                fit_span = fit(bench, live, item, request, at)
                if fit_span is None:
                    continue
                left, right, reserve = fit_span
                new = {"bench": bench["id"], "zone": bench["zone"], "batch": key, "kw": item["kw"], "category": item["category"],
                       "start_at": left, "end_at": right, "headroom": reserve, "readiness": bench["readiness"]}
                all_items = (*chosen, new)
                zones = len({option["zone"] for option in all_items})
                objective = (max(option["end_at"] for option in all_items), -zones, -min(option["headroom"] for option in all_items),
                             -sum(option["readiness"] for option in all_items), tuple(option["bench"] for option in all_items))
                expanded.append((objective, all_items))
        candidates = sorted(expanded, key=lambda option: option[0])[:64]
    plans = []
    for score, allocation in candidates[:request["limit"]]:
        ordered = sorted(allocation, key=lambda option: option["batch"])
        identity = "+".join(item["bench"] for item in ordered)
        plans.append({"id": identity, "allocation": ordered, "finish_at": score[0], "category_count": len(distinct),
                      "separate_zones": -score[1], "release_until": min(item["start_at"] for item in allocation)})
    return plans
