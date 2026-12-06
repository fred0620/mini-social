"""Key placement: which Redis node owns a key (DESIGN.md D4).

Consistent hashing with virtual nodes (DHT lecture p.12-15, p.29):
  - every physical node puts VNODES tokens on a ring of 2^64 positions
  - a key belongs to the node owning the first token clockwise from hash(key)
  - adding a node only takes over the arcs in front of its own tokens -> ~1/N of keys move, and only to the new node
  - many tokens per node even out the arc lengths (relative SD ~ 1/sqrt(VNODES), lecture p.21)

History: v1 used hash(key) mod N; tests/test_ring.py showed 75% of keys moving on 3 -> 4 nodes.

The hash must be stable across processes: md5, never Python's built-in hash() (salted per process).
Membership comes from config (DATA_NODES), never from "who is alive" (D5): a paused node keeps its keys.
"""
import bisect
import hashlib

VNODES = 128


def _h(s: str) -> int:
    return int.from_bytes(hashlib.md5(s.encode()).digest()[:8], "big")


class Ring:
    def __init__(self, nodes, vnodes: int = VNODES):
        self.nodes = list(nodes)
        tokens = sorted((_h(f"{node}#{i}"), node) for node in self.nodes for i in range(vnodes))
        self._points = [p for p, _ in tokens]
        self._owners = [n for _, n in tokens]

    def node_for(self, key: str) -> str:
        i = bisect.bisect_right(self._points, _h(key))
        return self._owners[i % len(self._points)]   # wrap around the ring
