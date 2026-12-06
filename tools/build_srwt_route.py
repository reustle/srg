#!/usr/bin/env python3
"""Rebuild the SRWT guide from cached OSM geometry. Requires shapely, pyproj, networkx."""
import json
import math
import heapq
from pathlib import Path

import networkx as nx
from pyproj import Transformer
from shapely.geometry import LineString, Point, mapping
from shapely.ops import polygonize, transform, unary_union, substring

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
PROJECT = Transformer.from_crs(4326, 32618, always_xy=True).transform
UNPROJECT = Transformer.from_crs(32618, 4326, always_xy=True).transform


def read(name):
    return json.loads((DATA / name).read_text())


def water_geometry(payload):
    nodes = {e["id"]: PROJECT(e["lon"], e["lat"]) for e in payload["elements"] if e["type"] == "node"}
    ways = {e["id"]: LineString([nodes[n] for n in e["nodes"]]) for e in payload["elements"] if e["type"] == "way"}
    water, islands = [], []
    for relation in payload["elements"]:
        if relation["type"] != "relation" or relation.get("tags", {}).get("water") != "river":
            continue
        rings = {}
        for role in ["outer", "inner"]:
            edges = [ways[m["ref"]] for m in relation["members"] if m["type"] == "way" and m["role"] == role]
            rings[role] = unary_union(list(polygonize(edges)))
        water.append(rings["outer"].difference(rings["inner"]))
        islands.append(rings["inner"])
    return unary_union(water), unary_union(islands)


def avoid_islands(line, water, islands):
    """Route local island crossings on a 3m water-only grid with bank clearance."""
    for island in islands.geoms:
        crossing = line.intersection(island)
        if crossing.length < 0.01:
            continue
        pieces = list(crossing.geoms) if hasattr(crossing, "geoms") else [crossing]
        distances = [line.project(Point(c)) for piece in pieces for c in piece.coords]
        start = max(0, min(distances) - 60)
        end = min(line.length, max(distances) + 60)
        while start > 0 and not water.contains(line.interpolate(start)):
            start = max(0, start - 3)
        while end < line.length and not water.contains(line.interpolate(end)):
            end = min(line.length, end + 3)
        a, b = line.interpolate(start), line.interpolate(end)
        local_water = water.intersection(island.buffer(250).envelope)
        step = 3
        origin = (a.x, a.y)

        def point(cell):
            return Point(origin[0] + step * cell[0], origin[1] + step * cell[1])

        goal = (round((b.x-a.x)/step), round((b.y-a.y)/step))
        queue = [(a.distance(b), 0, (0, 0))]
        costs, previous = {(0, 0): 0}, {}
        found = None
        while queue:
            _, cost, cell = heapq.heappop(queue)
            if cost > costs[cell]:
                continue
            p = point(cell)
            if p.distance(b) <= 6 and local_water.covers(LineString([p, b])):
                found = cell
                break
            for dx, dy in [(1,0),(-1,0),(0,1),(0,-1),(1,1),(1,-1),(-1,1),(-1,-1)]:
                neighbor = (cell[0]+dx, cell[1]+dy)
                q = point(neighbor)
                segment = LineString([p, q])
                if not local_water.covers(segment):
                    continue
                clearance = q.distance(water.boundary)
                new_cost = cost + segment.length * (1 + 12 / max(1, clearance))
                if new_cost < costs.get(neighbor, math.inf):
                    costs[neighbor] = new_cost
                    previous[neighbor] = cell
                    heapq.heappush(queue, (new_cost+q.distance(b), new_cost, neighbor))
        if found is None:
            raise ValueError(f"No water-only detour found around island {UNPROJECT(island.centroid.x, island.centroid.y)}, endpoints in water {water.covers(a)}, {water.covers(b)}")
        cells = [found]
        while cells[-1] != (0,0):
            cells.append(previous[cells[-1]])
        detour = [point(c).coords[0] for c in reversed(cells)] + [b.coords[0]]
        line = LineString(list(substring(line, 0, start).coords) + detour + list(substring(line, end, line.length).coords))
    return line


def main():
    original = read("srwt/srg-original.geojson")
    river = next(f for f in original["features"] if f["geometry"]["type"] == "LineString")
    payload = read("srwt/osm-network.json")
    nodes = {e["id"]: PROJECT(e["lon"], e["lat"]) for e in payload["elements"] if e["type"] == "node"}
    graph = nx.Graph()
    for way in payload["elements"]:
        if way["type"] != "way" or way.get("tags", {}).get("waterway") not in ("river", "stream"):
            continue
        for a, b in zip(way["nodes"], way["nodes"][1:]):
            graph.add_edge(a, b, weight=Point(nodes[a]).distance(Point(nodes[b])))
    component = max(nx.connected_components(graph), key=len)
    endpoints = [PROJECT(*river["geometry"]["coordinates"][i]) for i in (0, -1)]
    ends = [min(component, key=lambda n: Point(nodes[n]).distance(Point(p))) for p in endpoints]
    path = nx.shortest_path(graph, *ends, weight="weight")
    line = LineString([nodes[n] for n in path])
    water, islands = water_geometry(read("srwt/osm-water.json"))
    line = avoid_islands(line, water, islands)

    # Round only locally verified corners. Every replacement must remain in
    # mapped water, avoid island holes, and stay within five metres of the source.
    coordinates = [c for i, c in enumerate(line.coords) if i == 0 or c != line.coords[i-1]]
    rounded = [coordinates[0]]
    for index in range(1, len(coordinates) - 1):
        a, b, c = map(Point, coordinates[index - 1:index + 2])
        radius = min(12, a.distance(b) / 4, b.distance(c) / 4)
        before = LineString([b, a]).interpolate(radius)
        after = LineString([b, c]).interpolate(radius)
        curve = []
        for step in range(9):
            t = step / 8
            curve.append(((1-t)**2 * before.x + 2*(1-t)*t*b.x + t*t*after.x,
                          (1-t)**2 * before.y + 2*(1-t)*t*b.y + t*t*after.y))
        candidate = LineString(curve)
        local = LineString([a, b, c])
        if water.covers(candidate) and local.buffer(5).covers(candidate):
            rounded.extend(curve)
        else:
            rounded.append(tuple(b.coords[0]))
    rounded.append(coordinates[-1])
    result = LineString(rounded).segmentize(20)
    assert result.intersection(islands).length < 0.1
    assert result.is_simple, "Route self-intersects"
    river["geometry"] = mapping(transform(UNPROJECT, result))
    river["properties"].update({
        "source": "https://www.openstreetmap.org/relation/4264719",
        "attribution": "© OpenStreetMap contributors, ODbL 1.0",
        "geometry_method": "Connected OSM river channel with water-only island detours; water-constrained corner rounding up to 5m; samples at most 20m apart",
        "guide_only": True,
        "water_polygon_coverage_percent": round(100 * result.intersection(water).length / result.length, 1),
    })
    (DATA / "srwt.geojson").write_text(json.dumps(original, separators=(",", ":")) + "\n")
    print(json.dumps({
        "source_vertices": len(path), "guide_vertices": len(result.coords),
        "miles": round(result.length / 1609.344, 2),
        "mapped_water_coverage_percent": round(100 * result.intersection(water).length / result.length, 1),
        "mapped_island_crossing_metres": round(result.intersection(islands).length, 2),
        "endpoint_snap_metres": [round(Point(nodes[n]).distance(Point(p)), 1) for n, p in zip(ends, endpoints)],
    }, indent=2))


if __name__ == "__main__":
    main()
