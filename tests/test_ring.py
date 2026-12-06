"""Unit test for key placement (DESIGN.md D4). Runs on the host, no Docker needed:
    python3 tests/test_ring.py
Last stdout line is JSON; exit code 0 = passed, 1 = failed.

Checks:
  test_deterministic           two app instances built from the same config map every key to the same node
  test_balance_three_nodes     with 3 nodes, every node owns 1/3 of the keys within +-15%
  test_add_node_moves_few_keys 3 -> 4 nodes: about 1/4 of keys move (<= 35%), and only to the new node
                               (monotonicity, DHT lecture p.15)
"""
import json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from ring import Ring  # noqa: E402

NODES3 = ["data-1", "data-2", "data-3"]
NODES4 = NODES3 + ["data-4"]
KEYS = [f"u{i:05d}" for i in range(30000)]   # user ids are the partition keys (D7)


def test_deterministic():
    a, b = Ring(NODES3), Ring(NODES3)
    bad = sum(a.node_for(k) != b.node_for(k) for k in KEYS)
    return bad == 0, f"{bad} keys mapped differently by two instances"


def test_balance_three_nodes():
    r = Ring(NODES3)
    counts = {n: 0 for n in NODES3}
    for k in KEYS:
        counts[r.node_for(k)] += 1
    shares = {n: c / len(KEYS) for n, c in counts.items()}
    worst = max(abs(s - 1 / 3) / (1 / 3) for s in shares.values())
    return worst <= 0.15, "shares " + ", ".join(f"{n}={s:.1%}" for n, s in shares.items()) + f" (worst deviation {worst:.1%})"


def test_add_node_moves_few_keys():
    r3, r4 = Ring(NODES3), Ring(NODES4)
    moved = [k for k in KEYS if r3.node_for(k) != r4.node_for(k)]
    frac = len(moved) / len(KEYS)
    not_to_new = sum(r4.node_for(k) != "data-4" for k in moved)
    ok = frac <= 0.35 and not_to_new == 0
    return ok, f"{frac:.1%} of keys moved (expect ~25%); {not_to_new} moved between old nodes (expect 0)"


if __name__ == "__main__":
    tests = [test_deterministic, test_balance_three_nodes, test_add_node_moves_few_keys]
    fails = 0
    for t in tests:
        ok, detail = t()
        fails += not ok
        print(("PASS " if ok else "FAIL ") + f"{t.__name__}: {detail}")
    print(json.dumps({"ring": {"passed": fails == 0, "violations": fails}}))
    sys.exit(0 if fails == 0 else 1)
