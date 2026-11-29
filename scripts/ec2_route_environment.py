"""Compare bounded walking candidates against one completed 1 m surface raster."""

from math import asin, ceil, degrees

from ec2_blocks import point_blocks, read_points
from ec2_format import INTERVAL, LAYERS, SLOT_PATTERN, WORLD, time_of, utc
from ec2_geo import raster_cell
from ec2_pedestrian import PedestrianError, distance
from ec2_snapshot_catalog import completed_slots, in_rollover_grace
from solar import solar_position


MAX_SAMPLE_BLOCKS = 24
MAX_SAMPLING_LENGTH_M = 3_000
SAMPLE_INTERVAL_M = 8
MIN_COVERAGE = .8
LOW_DIRECT_SUN_W_M2 = 50
SOLAR_SCALE_W_M2 = 1000
WIND_SCALE_MM_S = 500
EMPTY_OBSERVATION = dict.fromkeys(LAYERS)


def sample_cells(line, length):
    """Draw at most one sample per 8 m interval at midpoints along the geometry."""
    segments = [(left, right, distance(left, right)) for left, right in zip(line, line[1:])]
    measured = sum(part[2] for part in segments)
    if measured == 0:
        return [raster_cell(*line[0])]
    count = max(1, ceil(length / SAMPLE_INTERVAL_M))
    index, traversed = 0, 0.0
    cells = []
    for step in range(count):
        midpoint = (step + .5) * measured / count
        left, right, span = segments[index]
        while midpoint >= traversed + span:
            index += 1
            traversed += span
            left, right, span = segments[index]
        fraction = (midpoint - traversed) / span
        cell = raster_cell(*(a + (b - a) * fraction for a, b in zip(left, right)))
        cells.append(cell)
    return cells


def inside(cell):
    return 0 <= cell[0] < WORLD and 0 <= cell[1] < WORLD


def summarize(values, daylight):
    valid = {name: [sample[name] for sample in values if sample[name] is not None] for name in LAYERS}
    n = len(values)
    solar, wind, uv = (valid[name] for name in ("solar", "wind", "uv"))
    metrics = {
        "sample_count": n,
        "coverage_fraction": {name: round(len(series) / n, 3) for name, series in valid.items()},
        "mean_direct_solar_w_m2": mean(solar),
        "mean_relative_uv_percent": mean(uv) if daylight else None,
        "mean_vertical_wind_mm_s": mean(wind),
        "mean_absolute_vertical_wind_mm_s": mean(wind, absolute=True),
        "low_direct_sun_fraction": (round(sum(value <= LOW_DIRECT_SUN_W_M2 for value in solar) / len(solar), 3)
                                    if daylight and solar else None),
    }
    coverage = {name for name, series in valid.items() if len(series) >= n * MIN_COVERAGE}
    # Missing cells are conservatively scored as the maximum penalty while the
    # published descriptive means reflect only valid observations.
    penalty = {
        "solar": normalized(solar, n, SOLAR_SCALE_W_M2),
        "wind": normalized(wind, n, WIND_SCALE_MM_S),
    }
    return metrics, coverage, penalty


def mean(values, absolute=False):
    return round(sum(map(abs, values) if absolute else values) / len(values), 2) if values else None


def normalized(values, total, scale):
    return (sum(min(abs(value) / scale, 1) for value in values) + total - len(values)) / total


def score(route, penalty, objectives):
    solar = 1.4 * penalty["solar"] if "solar" in objectives else 0
    wind = .35 * penalty["wind"] if "wind" in objectives else 0
    return route.length * (1 + solar + wind)


class RouteEnvironment:
    def __init__(self, root):
        self.root = root

    def slot(self, requested):
        stamp = None
        if requested is not None:
            try:
                if not SLOT_PATTERN.fullmatch(requested):
                    raise ValueError
                stamp = time_of(requested)
                if stamp % INTERVAL:
                    raise ValueError
            except ValueError as exc:
                raise PedestrianError(400, "invalid_snapshot") from exc
        visible = completed_slots(self.root)
        if visible:
            if requested is None:
                return visible[0]
            if requested in visible or in_rollover_grace(self.root, stamp, time_of(visible[0])):
                return requested
        raise PedestrianError(404, "snapshot_unavailable")

    def select(self, graph, start, end, baseline, profile, slot):
        x = (start[0] + end[0]) / 2
        y = (start[1] + end[1]) / 2
        solar_up = solar_position(utc(time_of(slot)), y, x)[1]
        daylight = solar_up > 0
        report = {
            "slot_utc": slot, "sampling_model": "ground_projection", "daylight": daylight,
            "sun_elevation_deg": round(degrees(asin(solar_up)), 3), "wind_height_agl_m": 10,
            "sample_spacing_m": SAMPLE_INTERVAL_M, "candidate_count_evaluated": 0, "candidate_search_limited": False,
            "shortest_distance_m": round(baseline.length, 1), "objectives_compared": [],
            "selected_alternative": False, "selection_state": "sample_budget_exceeded", "metrics": None,
        }
        if baseline.length > MAX_SAMPLING_LENGTH_M:
            return baseline, report
        # Wind magnitude is still comparable at night when this profile is requested.
        alternatives, limited = (graph.alternatives(end, baseline)
                                 if daylight or profile == "shade_wind" else ([], False))
        available, cells_by_route, blocks = [], [], set()
        for route in (baseline, *alternatives):
            if route.length > MAX_SAMPLING_LENGTH_M:
                limited = True
                continue
            cells = sample_cells(route.line, route.length)
            route_blocks = point_blocks(cell for cell in set(cells) if inside(cell))
            if len(blocks | route_blocks.keys()) > MAX_SAMPLE_BLOCKS:
                limited = True
                continue
            blocks.update(route_blocks)
            available.append(route)
            cells_by_route.append(cells)
        report["candidate_search_limited"] = limited
        if not available or available[0] is not baseline:
            return baseline, report

        distinct = dict.fromkeys(cell for cells in cells_by_route for cell in cells if inside(cell))
        groups = point_blocks(distinct)
        if groups:
            try:
                values = read_points(self.root / slot, groups, len(distinct))
            except FileNotFoundError as exc:
                raise PedestrianError(404, "snapshot_unavailable") from exc
            distinct.update(zip(distinct, values, strict=True))
        statistics = [
            summarize([distinct.get(cell, EMPTY_OBSERVATION) for cell in cells], daylight) for cells in cells_by_route
        ]
        metrics, coverage, _ = statistics[0]
        report.update(candidate_count_evaluated=len(available), metrics=metrics)

        requested = ({"solar"} if daylight else set()) | ({"wind"} if profile == "shade_wind" else set())
        objectives = requested & coverage
        eligible = [(index, entry) for index, entry in enumerate(statistics) if objectives <= entry[1]]
        if not requested:
            report["selection_state"] = "no_daylight"
        elif not objectives or len(available) > 1 and len(eligible) < 2:
            report["selection_state"] = "insufficient_data"
        elif len(available) == 1:
            report["selection_state"] = "no_comparable_alternative"
        else:
            if profile == "shade":
                # Better data coverage alone must not select a sunnier route.
                shortest_solar = metrics["mean_direct_solar_w_m2"]
                eligible = [(index, entry) for index, entry in eligible
                            if index == 0 or entry[0]["mean_direct_solar_w_m2"] < shortest_solar]
            selected, entry = min(eligible, key=lambda item: (
                score(available[item[0]], item[1][2], objectives), available[item[0]].length, item[0],
            ))
            report.update(objectives_compared=sorted(objectives), selected_alternative=selected != 0,
                          selection_state="compared", metrics=entry[0], shortest_metrics=metrics)
            return available[selected], report
        return baseline, report
