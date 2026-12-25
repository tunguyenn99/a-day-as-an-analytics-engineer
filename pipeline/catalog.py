"""Documentation coverage from dbt artifacts (manifest.json + catalog.json).

Counts, per resource type, how many nodes and warehouse columns have a
description. The catalog gives the real column list, so a column that exists in
the table but is missing from YAML counts as undocumented.
"""

import json
from pathlib import Path

RESOURCE_TYPES = ("model", "snapshot", "source")


def coverage(manifest: dict, catalog: dict) -> list[dict]:
    tests_by_node: dict[str, int] = {}
    for node in manifest["nodes"].values():
        if node["resource_type"] == "test":
            for parent in node.get("depends_on", {}).get("nodes", []):
                tests_by_node[parent] = tests_by_node.get(parent, 0) + 1

    nodes = {**manifest["nodes"], **manifest.get("sources", {})}
    tables = {**catalog.get("nodes", {}), **catalog.get("sources", {})}
    rows = []
    for resource_type in RESOURCE_TYPES:
        selected = {
            uid: node
            for uid, node in nodes.items()
            if node["resource_type"] == resource_type
            and node.get("package_name") == manifest["metadata"].get("project_name")
        }
        row = {
            "resource_type": resource_type,
            "total": len(selected),
            "documented": 0,
            "columns_total": 0,
            "columns_documented": 0,
            "tests": 0,
        }
        for uid, node in selected.items():
            row["documented"] += bool(node.get("description", "").strip())
            row["tests"] += tests_by_node.get(uid, 0)
            declared = {
                name.lower(): column.get("description", "").strip()
                for name, column in node.get("columns", {}).items()
            }
            actual = tables.get(uid, {}).get("columns") or declared
            for name in actual:
                row["columns_total"] += 1
                row["columns_documented"] += bool(declared.get(name.lower()))
        rows.append(row)
    return rows


def load(target: Path) -> list[dict]:
    manifest = json.loads((target / "manifest.json").read_text())
    catalog = json.loads((target / "catalog.json").read_text())
    return coverage(manifest, catalog)


def store(conn, rows: list[dict]) -> None:
    (captured_at,) = conn.execute("select now()").fetchone()
    for r in rows:
        conn.execute(
            """insert into ops.catalog_coverage
               (captured_at, resource_type, total, documented,
                columns_total, columns_documented, tests)
               values (%s, %s, %s, %s, %s, %s, %s)""",
            (
                captured_at,
                r["resource_type"],
                r["total"],
                r["documented"],
                r["columns_total"],
                r["columns_documented"],
                r["tests"],
            ),
        )
