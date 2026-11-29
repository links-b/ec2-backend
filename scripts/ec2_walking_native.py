"""Load the packaged zero-copy Rust search for walking routes and exploration."""

import ctypes as c
from importlib.util import find_spec
import os
from pathlib import Path
from time import monotonic

import numpy as np


class Boundary(c.Structure):
    _fields_ = [("node", c.c_int32), ("cost", c.c_double)]


class Request(c.Structure):
    _fields_ = [
        ("nodes", c.c_void_p), ("node_count", c.c_size_t),
        ("adjacency", c.c_void_p), ("adjacency_count", c.c_size_t), ("offsets", c.c_void_p),
        ("starts", c.POINTER(Boundary)), ("start_count", c.c_size_t),
        ("ends", c.POINTER(Boundary)), ("end_count", c.c_size_t),
        ("target", c.c_double * 2), ("metres", c.c_double * 2),
        ("cost_limit", c.c_double), ("expansion_limit", c.c_size_t), ("budget_ns", c.c_uint64),
    ]


Segment = (c.c_int32 * 2) * 2


class Explore(c.Structure):
    _fields_ = [
        ("nodes", c.c_void_p), ("node_count", c.c_size_t),
        ("adjacency", c.c_void_p), ("adjacency_count", c.c_size_t), ("offsets", c.c_void_p),
        ("blocked", c.POINTER(Segment)), ("blocked_count", c.c_size_t),
        ("start", c.c_int32), ("end", c.c_int32), ("metres", c.c_double * 2),
        ("cost_limit", c.c_double), ("stop_after", c.c_double), ("expansion_limit", c.c_size_t),
        ("budget_ns", c.c_uint64), ("expansions", c.c_size_t),
    ]


class Output(c.Structure):
    _fields_ = [
        ("path", c.POINTER(c.c_int32)), ("capacity", c.c_size_t),
        ("count", c.c_size_t), ("cost", c.c_double),
    ]


class SearchLimit(Exception):
    pass


def load():
    path = os.environ.get("TOKYO_WALKING_NATIVE_LIBRARY")
    if path is None:
        package = find_spec("tokyo_walking_native")
        if package is None:
            return None, None
        path = str(Path(package.origin).with_name("search.so"))
    library = c.CDLL(path)
    astar, explore = library.tokyo_walking_astar, library.tokyo_walking_explore
    astar.argtypes = [c.POINTER(Request), c.POINTER(Output)]
    explore.argtypes = [c.POINTER(Explore), c.POINTER(Output)]
    astar.restype = explore.restype = c.c_int
    return astar, explore


ASTAR, EXPLORE = load()


def remaining_ns(deadline):
    return int(min(max(0, (deadline - monotonic()) * 1e9), 2**63 - 1))


class WalkingSearch:
    def __init__(self, nodes, adjacency, offsets):
        if (nodes.ndim != 2 or nodes.shape[1] != 2 or adjacency.ndim != 1
                or offsets.shape != (len(nodes) + 1,)):
            raise ValueError("Invalid native walking graph layout")
        if not all(np.issubdtype(array.dtype, np.integer) for array in (nodes, adjacency, offsets)):
            raise ValueError("Invalid native walking graph dtypes")
        # Production arrays already use this layout and remain shared read-only
        # memory maps. Older graphs or fixtures may store wider integer types.
        self.nodes = np.require(nodes, dtype=np.int32, requirements=["C", "A"])
        self.adjacency = np.require(adjacency, dtype=np.int32, requirements=["C", "A"])
        self.offsets = np.require(offsets, dtype=np.uint64, requirements=["C", "A"])

    def search(self, starts, ends, target, metres, cost_limit, deadline, expansions, capacity):
        first = (Boundary * len(starts))(*(Boundary(node, value[0]) for node, value in starts.items()))
        last = (Boundary * len(ends))(*(Boundary(node, value[0]) for node, value in ends.items()))
        path = (c.c_int32 * capacity)()
        output = Output(path, capacity)
        request = Request(
            self.nodes.ctypes.data, len(self.nodes), self.adjacency.ctypes.data, len(self.adjacency),
            self.offsets.ctypes.data, first, len(first), last, len(last),
            (c.c_double * 2)(*target), (c.c_double * 2)(*metres), cost_limit,
            expansions, remaining_ns(deadline),
        )
        # CDLL releases the GIL while Rust traverses the graph. Each call owns
        # its frontier and path buffer, allowing concurrent requests.
        status = ASTAR(c.byref(request), c.byref(output))
        if status == 0:
            return None
        if status == 1:
            return path[:output.count], output.cost
        if status == 2:
            raise SearchLimit
        raise ValueError("Invalid native walking graph")

    def explore(self, start, end, blocked, metres, cost_limit, stop_after, deadline, expansions, capacity):
        point = c.c_int32 * 2
        blocked_segments = (Segment * len(blocked))(*(Segment(point(*a), point(*b)) for a, b in blocked))
        path = (c.c_int32 * capacity)()
        output = Output(path, capacity)
        request = Explore(
            self.nodes.ctypes.data, len(self.nodes), self.adjacency.ctypes.data, len(self.adjacency),
            self.offsets.ctypes.data, blocked_segments, len(blocked_segments), start, end,
            (c.c_double * 2)(*metres), cost_limit, float("inf") if stop_after is None else stop_after,
            expansions, remaining_ns(deadline),
        )
        status = EXPLORE(c.byref(request), c.byref(output))
        if status == 0:
            return None, request.expansions, False
        if status == 1:
            return (path[:output.count][::-1], output.cost), request.expansions, False
        if status == 2:
            return None, request.expansions, True
        raise ValueError("Invalid native walking graph")
