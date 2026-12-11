"""Pure rules for compensation power: outside-window seconds and shift swaps.

Nothing here touches SQLite.  Persistence lives in
:mod:`service.domain.power_roster`; keeping the arithmetic and matching rules
separate makes them easy to test and to reuse from diagnostics.

Vocabulary
----------
stall
    A vendor stand.  Each stall owns exactly one compensation shift for the
    period and names the shifts it is willing to accept, best first.  A shift
    nobody lists is simply never accepted.
window
    A furnace supply window ``[from_at, until_at)`` from the inventory version
    that a measurement frame was recorded against.
outside seconds
    Distinct seconds in which a furnace fired with positive power while the
    furnace was outside its supply window.  A second counts once per furnace no
    matter how many pots fire in it, and zero-power rows never contribute.  A
    minute split across several rows therefore still yields sixty seconds.
move
    ``{stall: shift}`` for the stalls taking part in a swap.  Every moved stall
    hands over the shift it owns and receives another moved stall's shift, so a
    move is a derangement.  Stalls absent from a move keep their own shift.
ring
    One disjoint cycle of stalls inside a move.
blocking member
    A stall lying on a directed cycle of the *side-deal* graph: an edge
    ``stall -> donor`` means the stall strictly prefers the shift the donor
    originally owns to the shift the stall holds under the published move.  A
    cycle is exactly a ring a group of stalls could agree on after publication,
    each bringing the shift they originally owned.  Each distinct stall counts
    once even when it lies on several cycles.
"""


def merge_spans(spans):
    """Sorted, non-overlapping ``[start, end)`` spans covering the union."""
    merged = []
    for start, end in sorted(spans):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def outside_spans(start, end, window_start, window_end):
    """Parts of ``[start, end)`` that fall outside ``[window_start, window_end)``."""
    spans = []
    if start < window_start:
        spans.append((start, min(end, window_start)))
    if end > window_end:
        spans.append((max(start, window_end), end))
    return [(low, high) for low, high in spans if low < high]


def outside_seconds(rows, furnace, window_start, window_end):
    """Distinct positive-power seconds outside the window, plus merged spans.

    ``rows`` are measurement records with ``bench``, ``start_at``, ``end_at``
    and ``kw``.  The union of outside spans means splitting the same minute
    across rows cannot inflate the total and concurrent pots add no seconds.
    """
    spans = []
    for row in rows:
        if row.get("bench") != furnace or row.get("kw", 0) <= 0:
            continue
        spans.extend(outside_spans(row["start_at"], row["end_at"], window_start, window_end))
    merged = merge_spans(spans)
    return sum(high - low for low, high in merged), merged


class SwapContext:
    """Stalls, owned shifts, ordered acceptance lists and reported savings."""

    def __init__(self, order, own, accepts, savings=None):
        self.order = list(order)
        self.position = {stall: index for index, stall in enumerate(self.order)}
        self.own = dict(own)
        self.owner = {shift: stall for stall, shift in self.own.items()}
        if len(self.owner) != len(self.own):
            raise ValueError("Every stall must own a distinct shift")
        self.accepts = {stall: list(accepts.get(stall, ())) for stall in self.order}
        self.rank = {stall: {shift: position for position, shift in enumerate(self.accepts[stall])}
                     for stall in self.order}
        savings = savings or {}
        self.savings = {}
        for stall in self.order:
            table = {shift: int(savings.get(stall, {}).get(shift, 0)) for shift in self.accepts[stall]}
            self.savings[stall] = table

    def assignment(self, moves):
        return {stall: moves.get(stall, self.own[stall]) for stall in self.order}

    def rank_of(self, stall, shift):
        return self.rank[stall].get(shift)

    def saving_of(self, stall, shift):
        return self.savings[stall].get(shift, 0)

    def ring_savings(self, ring):
        return sum(self.saving_of(stall, ring["moves"][stall]) for stall in ring["members"])


def _fill(members, position, used, moves, ctx, out):
    if position == len(members):
        out.append(dict(moves))
        return
    stall = members[position]
    for donor in members:
        if donor == stall or donor in used:
            continue
        if ctx.own[donor] not in ctx.rank[stall]:
            continue
        used.add(donor)
        moves[stall] = ctx.own[donor]
        _fill(members, position + 1, used, moves, ctx, out)
        del moves[stall]
        used.remove(donor)


def all_moves(ctx, pool):
    """Every derangement over every ``pool`` subset of at least two stalls."""
    members = [stall for stall in ctx.order if pool.get(stall)]
    results = []
    for mask in range(1, 1 << len(members)):
        chosen = [members[bit] for bit in range(len(members)) if mask >> bit & 1]
        if len(chosen) < 2:
            continue
        _fill(chosen, 0, set(), {}, ctx, results)
    return results


def _prefers(ctx, published, stall, donor, infinity):
    offered = ctx.rank_of(stall, ctx.own[donor])
    if offered is None:
        return False
    current = ctx.rank_of(stall, published[stall])
    return current is None or offered < current


def blocking_members(ctx, moves, pool, eligible=None):
    """Distinct stalls lying on at least one side-deal cycle.

    Only stalls in ``pool`` are compared; ``eligible`` defaults to the pool.
    The graph uses each donor's original shift against the published move.
    """
    eligible = pool if eligible is None else eligible
    members = [stall for stall in ctx.order if pool.get(stall)]
    published = ctx.assignment(moves)
    size = len(ctx.order)
    reach = [[False] * size for _ in range(size)]
    infinity = 1 << 60
    for stall in members:
        if not eligible.get(stall):
            continue
        row = reach[ctx.position[stall]]
        for donor in ctx.order:
            if donor == stall or not pool.get(donor) or not eligible.get(donor):
                continue
            if _prefers(ctx, published, stall, donor, infinity):
                row[ctx.position[donor]] = True
    for pivot in range(size):
        pivot_row = reach[pivot]
        for source in range(size):
            if reach[source][pivot]:
                row = reach[source]
                for target in range(size):
                    if pivot_row[target]:
                        row[target] = True
    return {ctx.order[index] for index in range(size) if reach[index][index]}


def cycles_of(ctx, moves):
    """Decompose a move into rings, each ordered from its earliest stall."""
    successor = {stall: ctx.owner[shift] for stall, shift in moves.items()}
    seen, cycles = set(), []
    for stall in ctx.order:
        if stall not in moves or stall in seen:
            continue
        ring, cursor = [], stall
        while cursor not in seen:
            seen.add(cursor)
            ring.append(cursor)
            cursor = successor[cursor]
        start = min(range(len(ring)), key=lambda index: ctx.position[ring[index]])
        cycles.append(ring[start:] + ring[:start])
    cycles.sort(key=lambda ring: ctx.position[ring[0]])
    return cycles


def transfers(ctx, moves, ring):
    """Who hands over which shift and who receives it inside one ring."""
    receiver = {shift: stall for stall, shift in moves.items()}
    rows = [{"stall": stall, "gives": ctx.own[stall], "receives": moves[stall],
             "recipient": receiver.get(ctx.own[stall], stall)} for stall in ring]
    rows.sort(key=lambda row: ctx.position[row["stall"]])
    return rows


def canonical(moves):
    return tuple(sorted(moves.items()))


def best(ctx, pool, cap=None, eligible=None):
    """Maximise moved stalls, then minimise blocking members, then canonical.

    ``cap`` bounds the blocking membership; ``None`` leaves it free.  Returns
    ``(moves, blocking)`` or ``None`` when no move with at least one ring meets
    the cap.
    """
    chosen = None
    for moves in all_moves(ctx, pool):
        blocked = len(blocking_members(ctx, moves, pool, eligible))
        if cap is not None and blocked > cap:
            continue
        key = (len(moves), -blocked)
        if chosen is None or key > chosen[0] or (key == chosen[0] and canonical(moves) < canonical(chosen[1])):
            chosen = (key, moves, blocked)
    if chosen is None:
        return None
    return chosen[1], chosen[2]
