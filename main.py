# 0/1 Knapsack Blitz — exact solver, Python 3.13 stdlib only.
#
# Reads the batch from /input/<id>.in, writes one answer per case to
# /output/<id>.out. Exact on all four bounds the bounty guarantees:
#   (1) n*W small        -> packed SWAR DP over capacities
#   (2) n*total-value small -> packed SWAR DP over values (min weight)
#   (3) n <= 30          -> meet-in-the-middle, dominance-pruned
#   (4) everything fits  -> sum of values
# Plus an exact compressor for tiny capacities: for each weight w only the
# top floor(W/w) values can ever be used, lower-valued copies are dominated.
# No network, deterministic, no third-party code.

import os
from bisect import bisect_right

CAP_LIMIT = 2000000


def _prune(pairs):
    """Keep only Pareto-optimal (weight, value) pairs, sorted by weight with
    strictly increasing values. Input order does not matter."""
    pairs.sort(key=lambda p: (p[0], -p[1]))
    out = []
    mv = -1
    ap = out.append
    for w, v in pairs:
        if v > mv:
            ap((w, v))
            mv = v
    return out


def _subsets(items, W):
    """All dominance-pruned subset sums of items with total weight <= W."""
    cur = [(0, 0)]
    for wi, vi in items:
        add = [(w + wi, v + vi) for (w, v) in cur if w + wi <= W]
        if add:
            cur = _prune(cur + add)
    return cur


def _mitm(items, W):
    n = len(items)
    h = n // 2
    left = _subsets(items[:h], W)
    right = _subsets(items[h:], W)
    rw = [w for w, v in right]
    rv = [v for w, v in right]  # already a prefix max: pruned values rise
    best = 0
    br = bisect_right
    for w, v in left:
        j = br(rw, W - w) - 1
        if j >= 0:
            s = v + rv[j]
            if s > best:
                best = s
    return best


def _swar_max(a, b, guard, lane_bits, full):
    """Per-lane max of two packed ints. Lanes hold F-bit values, bit F is a
    guard bit (0 in both inputs). A guard in (a|guard)-b marks a >= b."""
    t = (a | guard) - b
    sel = ((t & guard) >> (lane_bits - 1)) * ((1 << lane_bits) - 1)
    return (a & sel) | (b & (full ^ sel))


def _swar_min(a, b, guard, lane_bits, full):
    """Per-lane min of two packed ints; same guard trick, roles swapped."""
    t = (b | guard) - a
    sel = ((t & guard) >> (lane_bits - 1)) * ((1 << lane_bits) - 1)
    return (a & sel) | (b & (full ^ sel))


def _cap_dp(items, W, tot_v):
    """DP over capacities, packed SWAR: one Python int holds all W+1 cells,
    each F+1 bits wide (F value bits + 1 guard). Per item a few C-speed
    big-int ops replace W Python-level cell updates."""
    fbits = tot_v.bit_length() + 1  # tot_v + one item's value still fits
    lane = fbits + 1
    lanes = W + 1
    full = (1 << (lane * lanes)) - 1
    rep = full // ((1 << lane) - 1)  # the value 1 in every lane
    guard = rep << fbits
    dp = 0
    for w, v in items:
        s = dp + v * rep
        s <<= w * lane  # low lanes stay 0: the item cannot fit below w
        # _swar_max re-masks to full, so no & full is needed here.
        dp = _swar_max(dp, s, guard, lane, full)
    return (dp >> (W * lane)) & ((1 << fbits) - 1)


def _val_dp(items, W, tot_v, tot_w):
    """DP over values: dp[v] = min weight achieving exactly value v (INF if
    impossible). Lane width is sized from the case's total weight: real
    weights are < 2**fbits - 2**41, INF sits above them with room for one
    added weight, so no lane ever carries into its guard."""
    fbits = (tot_w + (1 << 41)).bit_length()
    lane = fbits + 1
    lanes = tot_v + 1
    full = (1 << (lane * lanes)) - 1
    rep = full // ((1 << lane) - 1)
    guard = rep << fbits
    inf = (1 << fbits) - (1 << 41)
    infrep = inf * rep
    lowinf = {}  # value -> INF in lanes [0, value): cached, one per value
    dp = infrep - inf  # lane 0 = 0, every other lane INF
    for w, v in items:
        s = dp + w * rep
        s <<= v * lane
        li = lowinf.get(v)
        if li is None:
            li = infrep & ((1 << (v * lane)) - 1)
            lowinf[v] = li
        s |= li  # lanes below v: unachievable
        # _swar_min re-masks to full, so no & full is needed here.
        dp = _swar_min(dp, s, guard, lane, full)
    # Highest value lane whose min weight fits: guard marks dp[v] <= W.
    # After shifting the guard bits down, lane i's mark sits at bit i*lane,
    # so the highest set bit's position divided by the lane width is the
    # highest fitting value.
    t = ((W * rep) | guard) - dp
    good = (t & guard) >> fbits
    return (good.bit_length() - 1) // lane


def _pareto(items, W):
    """Fallback: dominance-pruned frontier built item by item. Exact, and
    fast when the frontier stays small; only reached if no bound applies."""
    cur = [(0, 0)]
    for wi, vi in items:
        add = [(w + wi, v + vi) for (w, v) in cur if w + wi <= W]
        if add:
            cur = _prune(cur + add)
    best = 0
    for w, v in cur:
        if v > best:
            best = v
    return best


def _compress(items, W):
    """Exact reduction for small W: for weight w, a feasible set holds at
    most W//w copies, and the best-valued copies dominate the rest. Sort by
    (weight, value) ascending and keep the top W//w of each weight group."""
    items.sort()
    out = []
    n = len(items)
    i = 0
    while i < n:
        w = items[i][0]
        j = i
        while j < n and items[j][0] == w:
            j += 1
        k = W // w
        if j - i > k:
            out.extend(items[j - k:j])
        else:
            out.extend(items[i:j])
        i = j
    return out


def _solve_case(items, W, tot_w, tot_v):
    n = len(items)
    if n == 0:
        return 0
    if tot_w <= W:
        return tot_v
    # Tiny-capacity compressor: exact, and it collapses the n=20000/W=60
    # class from ~20k items to ~280 before any DP runs.
    if W <= 512 and n >= 50:
        items = _compress(items, W)
        n = len(items)
        tot_w = 0
        tot_v = 0
        for w, v in items:
            tot_w += w
            tot_v += v
        if tot_w <= W:
            return tot_v
    if n <= 30:
        # Meet-in-the-middle, unless a capacity DP is plainly cheaper.
        if n * W <= CAP_LIMIT and n * W < (1 << (n // 2)):
            return _cap_dp(items, W, tot_v)
        return _mitm(items, W)
    cap_ok = n * W <= CAP_LIMIT
    val_ok = n * tot_v <= CAP_LIMIT
    if cap_ok and (not val_ok or n * W <= n * tot_v):
        return _cap_dp(items, W, tot_v)
    if val_ok:
        return _val_dp(items, W, tot_v, tot_w)
    if cap_ok:
        return _cap_dp(items, W, tot_v)
    return _pareto(items, W)


def solve_bytes(data):
    nums = list(map(int, data.split()))
    t = nums[0]
    idx = 1
    out = []
    for _ in range(t):
        n = nums[idx]
        W = nums[idx + 1]
        idx += 2
        end = idx + 2 * n
        ws = nums[idx:end:2]
        vs = nums[idx + 1:end:2]
        idx = end
        if sum(ws) <= W:
            # Every item fits: the answer is the sum of all values. The
            # slice + sum run in C, which is what makes the 15,000-item
            # all-fit classes fast.
            out.append(str(sum(vs)))
            continue
        items = []
        tot_w = 0
        tot_v = 0
        ap = items.append
        for w, v in zip(ws, vs):
            if w <= W and v > 0:
                ap((w, v))
                tot_w += w
                tot_v += v
        out.append(str(_solve_case(items, W, tot_w, tot_v)))
    return ("\n".join(out) + "\n").encode()


def main():
    names = os.listdir("/input")
    name = names[0]
    cid = name[:-3] if name.endswith(".in") else name
    with open("/input/" + name, "rb") as f:
        data = f.read()
    res = solve_bytes(data)
    os.makedirs("/output", exist_ok=True)
    fd = os.open("/output/" + cid + ".out",
                 os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    os.write(fd, res)
    os.close(fd)
    os._exit(0)  # fast exit: output already written, skip interpreter teardown


if __name__ == "__main__":
    main()
