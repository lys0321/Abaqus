"""Geometry and elastic half-space estimates in N, mm and MPa."""
from math import hypot, pi, sqrt
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

Coordinate = Annotated[float, Field(ge=-12000, le=12000)]
GRID_COLUMNS, GRID_ROWS, GRID_PADDING_MM = 241, 131, 60.0


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Hole(RequestModel):
    hole_id: str = Field(pattern=r"^\d{1,3}$")
    x_mm: Coordinate
    y_mm: Coordinate


class RingRequest(RequestModel):
    L: float = Field(ge=1, le=5000)
    W: float = Field(ge=1, le=5000)
    off: float = Field(ge=0, le=1000)
    nx: int = Field(ge=1, le=255)
    ny: int = Field(ge=1, le=255)

    @property
    def candidate_count(self):
        return 2 * (self.nx + self.ny)

    @model_validator(mode="after")
    def validate_ring(self):
        if self.candidate_count > 512:
            raise ValueError("候选孔数最多为 512。")
        return self


class LayoutRequest(RingRequest):
    n: int = Field(ge=1, le=512)

    @model_validator(mode="after")
    def validate_counts(self):
        if self.n > self.candidate_count:
            raise ValueError("入选孔数不得超过候选孔数。")
        return self


BoltCount = Annotated[int, Field(ge=1, le=512)]


class LayoutStudyRequest(RingRequest):
    counts: list[BoltCount] = Field(min_length=1, max_length=12)
    bolt_diameter_mm: float = Field(ge=1, le=200)

    @model_validator(mode="after")
    def validate_study(self):
        if len(set(self.counts)) != len(self.counts) or max(self.counts) > self.candidate_count:
            raise ValueError("孔数不可重复，且不得超过候选孔数。")
        return self


class OmissionStudyRequest(RingRequest):
    hole_ids: list[BoltCount] = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def validate_selected_ids(self):
        if len(set(self.hole_ids)) != len(self.hole_ids) or max(self.hole_ids) > self.candidate_count:
            raise ValueError("入选孔号不可重复，且须位于当前候选孔范围内。")
        return self


def ring(request):
    x, y = request.L / 2 + request.off, request.W / 2 + request.off
    nx, ny = request.nx, request.ny
    return np.array([
        *((-x + 2 * x * (i / nx), -y) for i in range(nx)),
        *((x, -y + 2 * y * (i / ny)) for i in range(ny)),
        *((x - 2 * x * (i / nx), y) for i in range(nx)),
        *((-x, y - 2 * y * (i / ny)) for i in range(ny)),
    ], dtype=np.float64)


def stats(ids, points, arc, perimeter):
    locations = arc[ids]
    gaps = np.diff(np.r_[locations, perimeter + locations[0]])
    avg = perimeter / len(ids)
    x, y = points[ids].mean(axis=0)
    return {
        "max_gap_mm": float(gaps.max()),
        "cv": float(sqrt(((gaps / avg - 1) ** 2).mean())),
        "eccentricity_mm": hypot(x, y),
    }


def ring_arcs(points):
    return np.r_[0., np.cumsum(np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1))]


def omission_study(request: OmissionStudyRequest):
    points = ring(request)
    arc = ring_arcs(points)
    ids = sorted(request.hole_ids)
    selected = points[np.array(ids) - 1]
    locations = arc[np.array(ids) - 1]
    gaps = np.diff(np.r_[locations, arc[-1] + locations[0]])
    baseline_max = float(max(gaps))
    centroid = selected.mean(axis=0)
    count = len(ids)
    options = []
    if count > 1:
        for i, hole in enumerate(ids):
            incoming, outgoing = float(gaps[i - 1]), float(gaps[i])
            merged = incoming + outgoing
            # Removing one hole replaces its two adjacent gaps with their sum.
            shift = (centroid - selected[i]) / (count - 1)
            options.append({
                "hole_id": hole, "previous_hole_id": ids[i - 1], "next_hole_id": ids[(i + 1) % count],
                "incoming_gap_mm": incoming, "outgoing_gap_mm": outgoing, "merged_gap_mm": merged,
                "max_gap_mm": max(baseline_max, merged),
                "eccentricity_mm": hypot(*(centroid + shift)), "centroid_shift_mm": hypot(*shift),
            })
    return {"selected_count": count, "baseline_max_gap_mm": baseline_max,
            "baseline_eccentricity_mm": hypot(*centroid), "options": options}


def best_ring_layout(points, arc, count):
    perimeter = float(arc[-1])
    step = perimeter / count
    targets = (arc[:-1, None] + np.arange(count) * step) % perimeter
    after = np.searchsorted(arc[:-1], targets)
    before = (after - 1) % len(points)
    after %= len(points)
    db = np.abs(targets - arc[before])
    da = np.abs(targets - arc[after])
    db = np.minimum(db, perimeter - db)
    da = np.minimum(da, perimeter - da)
    candidates = np.where((db < da) | ((db == da) & (before < after)), before, after)

    best = None
    best_score = float("inf")
    for indices in candidates:
        if len(set(indices)) != count:
            continue
        ids = sorted(indices.tolist())
        metrics = stats(ids, points, arc, perimeter)
        score = metrics["cv"] + metrics["eccentricity_mm"] / step
        if score < best_score - 1e-12:
            best, best_score = ids, score
    if best is None:
        return [i * len(points) // count for i in range(count)], True
    return best, False


def optimize(request):
    points = ring(request)
    arc = ring_arcs(points)
    perimeter = float(arc[-1])
    step = perimeter / request.n
    best, fallback = best_ring_layout(points, arc, request.n)
    biased = best.copy()
    occupied = set(best)
    moved = None
    for k, index in enumerate(best):
        successor = (index + 1) % len(points)
        if successor not in occupied:
            biased[k] = successor
            moved = {"from": f"{index + 1:02d}", "to": f"{successor + 1:02d}"}
            break
    biased.sort()

    def describe(ids):
        return {
            "ids": [f"{i + 1:02d}" for i in ids],
            "holes": [
                {"hole_id": f"{i + 1:02d}", "x_mm": float(points[i, 0]), "y_mm": float(points[i, 1])}
                for i in ids
            ],
            **stats(ids, points, arc, perimeter),
        }

    initial = describe(best)
    return {
        "candidate_count": len(points), "perimeter_mm": perimeter,
        "initial": initial, "biased": describe(biased), "moved": moved,
        "score": initial["cv"] + initial["eccentricity_mm"] / step, "fallback": fallback,
    }


def layout_study(request: LayoutStudyRequest):
    points = ring(request)
    arc = ring_arcs(points)
    options = []
    for count in sorted(request.counts):
        ids, fallback = best_ring_layout(points, arc, count)
        clearance = None
        if count > 1:
            selected = points[ids]
            distance = selected[:, None] - selected
            matrix = np.hypot(distance[..., 0], distance[..., 1])
            np.fill_diagonal(matrix, np.inf)
            clearance = float(matrix.min()) - request.bolt_diameter_mm
        options.append({
            "count": count,
            **stats(ids, points, arc, float(arc[-1])),
            "net_clearance_mm": clearance,
            "fallback": fallback,
        })
    return {"options": options, "candidate_count": len(points)}


class StressGeometry(RequestModel):
    holes: list[Hole] = Field(min_length=1, max_length=512)
    ring_length_mm: float | None = Field(default=None, gt=0, le=12000)
    ring_width_mm: float | None = Field(default=None, gt=0, le=12000)

    @model_validator(mode="after")
    def validate_grid(self):
        if (self.ring_length_mm is None) != (self.ring_width_mm is None):
            raise ValueError("孔圈长宽应同时提供或同时省略。")
        if len({int(h.hole_id) for h in self.holes}) != len(self.holes):
            raise ValueError("孔号不可重复。")
        if self.ring_length_mm is not None and any(
            abs(h.x_mm) > self.ring_length_mm / 2 + 1e-6 or
            abs(h.y_mm) > self.ring_width_mm / 2 + 1e-6 for h in self.holes
        ):
            raise ValueError("存在孔位超出指定孔圈。")
        return self


class StressRequest(StressGeometry):
    force_kn: float = Field(gt=0, le=200)
    depth_mm: float = Field(ge=1, le=1000)


def point_load_field(x, y, holes, force_kn, depth):
    field = np.zeros(np.broadcast_shapes(np.shape(x), np.shape(y), np.shape(depth)))
    coefficient = 3 * force_kn * 1000 * depth**3 / (2 * pi)
    for hole in holes:
        q = (x - hole.x_mm)**2 + (y - hole.y_mm)**2 + depth**2
        field += coefficient / (q*q*np.sqrt(q))
    return field


def estimate(request):
    half_x = request.ring_length_mm / 2 if request.ring_length_mm is not None else max(abs(h.x_mm) for h in request.holes)
    half_y = request.ring_width_mm / 2 if request.ring_width_mm is not None else max(abs(h.y_mm) for h in request.holes)
    x = np.linspace(-half_x - GRID_PADDING_MM, half_x + GRID_PADDING_MM, GRID_COLUMNS)
    y = np.linspace(half_y + GRID_PADDING_MM, -half_y - GRID_PADDING_MM, GRID_ROWS)
    field = point_load_field(x[None, :], y[:, None], request.holes, request.force_kn, request.depth_mm)
    row, col = np.unravel_index(field.argmax(), field.shape)
    return {
        "peak_mpa": float(field[row, col]),
        "peak_position_mm": {"x": float(x[col]), "y": float(y[row])},
        "grid": {"columns": GRID_COLUMNS, "rows": GRID_ROWS, "padding_mm": GRID_PADDING_MM,
                 "x_mm": [float(x[0]), float(x[-1])], "y_mm": [float(y[-1]), float(y[0])]},
        "method": "boussinesq_elastic_halfspace",
    }


class StressPathRequest(StressRequest):
    start_mm: tuple[Coordinate, Coordinate]
    end_mm: tuple[Coordinate, Coordinate]

    @model_validator(mode="after")
    def validate_path(self):
        if hypot(self.end_mm[0] - self.start_mm[0], self.end_mm[1] - self.start_mm[1]) < 1e-6:
            raise ValueError("测线起点和终点须至少相距 0.000001 mm。")
        return self


def stress_path(request: StressPathRequest):
    ax, ay = request.start_mm
    bx, by = request.end_mm
    length = hypot(bx - ax, by - ay)
    x = np.linspace(ax, bx, 121)
    y = np.linspace(ay, by, 121)
    values = point_load_field(x, y, request.holes, request.force_kn, request.depth_mm)
    peak_index = int(values.argmax())
    return {
        "length_mm": length, "force_kn": request.force_kn, "depth_mm": request.depth_mm,
        "peak_index": peak_index, "peak_mpa": float(values[peak_index]),
        "samples": [{"distance_mm": float(s), "x_mm": float(u), "y_mm": float(v), "stress_mpa": float(value)}
                    for s, u, v, value in zip(np.linspace(0, length, 121), x, y, values)],
        "method": "boussinesq_elastic_halfspace",
    }


def sweep_stress(geometry: StressGeometry):
    forces, depths = (5, 10, 20), (25, 50, 100)
    cases = []
    for depth in depths:
        reference = estimate(StressRequest(**geometry.model_dump(), force_kn=forces[0], depth_mm=depth))
        for force in forces:
            cases.append({
                "force_kn": force, "depth_mm": depth,
                "peak_mpa": reference["peak_mpa"] * (force / forces[0]),
                "peak_position_mm": reference["peak_position_mm"],
            })
    return {"cases": cases, "grid": reference["grid"], "method": reference["method"]}


class StressSectionRequest(StressGeometry):
    force_kn: float = Field(gt=0, le=200)
    axis: Literal["x", "y"]
    slice_mm: Coordinate = 0


def stress_section(request: StressSectionRequest):
    """Resolve a vertical Boussinesq section with depth increasing from top to bottom."""
    columns, rows = 121, 61
    span = request.ring_length_mm if request.axis == "x" else request.ring_width_mm
    axis, fixed_axis = ("x_mm", "y_mm") if request.axis == "x" else ("y_mm", "x_mm")
    half_span = span / 2 if span is not None else max(abs(getattr(h, axis)) for h in request.holes)
    lateral = np.linspace(-half_span - GRID_PADDING_MM, half_span + GRID_PADDING_MM, columns)
    depths = np.linspace(10.0, 160.0, rows)[:, None]
    coefficient = 3 * request.force_kn * 1000 * depths**3 / (2 * pi)
    field = np.zeros((rows, columns))
    for hole in request.holes:
        q = (lateral - getattr(hole, axis))**2 + (request.slice_mm - getattr(hole, fixed_axis))**2 + depths**2
        field += coefficient / (q*q*np.sqrt(q))
    return {
        "axis": request.axis,
        "slice_mm": request.slice_mm,
        "lateral_mm": [float(lateral[0]), float(lateral[-1])],
        "depth_mm": [10.0, 160.0],
        "columns": columns,
        "rows": rows,
        "values_mpa": field.tolist(),
        "peak_mpa": float(field.max()),
        "method": "boussinesq_elastic_halfspace",
    }


class SimulationRequest(LayoutRequest):
    holes: list[Hole] = Field(min_length=1, max_length=512)
    pressure_mpa: float = Field(gt=0, le=50)
    force_kn: float = Field(gt=0, le=200)
    plate_thickness_mm: float = Field(default=500, ge=20, le=1500)
    flange_thickness_mm: float = Field(default=25, ge=5, le=200)
    flange_lip_mm: float = Field(default=25, ge=5, le=200)
    plate_edge_mm: float = Field(default=100, ge=10, le=1000)
    mesh_mm: float = Field(default=50, ge=10, le=250)
    concrete_e_mpa: float = Field(default=33000, gt=0, le=400000)
    concrete_nu: float = Field(default=0.2, ge=0, lt=0.5)
    flange_e_mpa: float = Field(default=200000, gt=0, le=400000)
    flange_nu: float = Field(default=0.3, ge=0, lt=0.5)

    @model_validator(mode="after")
    def validate_holes(self):
        candidates = ring(self)
        seen = set()
        if len(self.holes) != self.n:
            raise ValueError("实际孔位数必须等于 n。")
        for hole in self.holes:
            index = int(hole.hole_id) - 1
            if index in seen or not 0 <= index < len(candidates):
                raise ValueError("孔号重复或超出候选孔范围。")
            x, y = candidates[index]
            if abs(x - hole.x_mm) > 1e-5 or abs(y - hole.y_mm) > 1e-5:
                raise ValueError(f"孔 {hole.hole_id} 坐标与当前孔圈候选点不一致。")
            seen.add(index)
        return self
