"""Key placement: which Redis node owns a key (DESIGN.md D4).

v1: hash(key) mod N. Simple, but when N changes almost every key moves (DHT lecture p.11).
The hash must be stable across processes: zlib.crc32, never Python's built-in hash() (salted per process).
Membership comes from config (DATA_NODES), never from "who is alive" (D5).
"""
import zlib


class Ring:
    def __init__(self, nodes):
        self.nodes = list(nodes)

    def node_for(self, key: str) -> str:
        return self.nodes[zlib.crc32(key.encode()) % len(self.nodes)]
