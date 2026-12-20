"""SQLite graph store and thin traversal layer (standard library only, Python 3.11+).

Schema
    nodes(id, class, key, fact_class, props, sources, dq_flags)
    edges(id, src, rel, dst, fact_class, props, sources)
    meta(key, value)
All JSON columns are text. Nothing here knows about any specific PO, vendor or answer.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE nodes (
    id         TEXT PRIMARY KEY,
    class      TEXT NOT NULL,
    key        TEXT NOT NULL,
    fact_class TEXT NOT NULL,
    props      TEXT NOT NULL,
    sources    TEXT NOT NULL,
    dq_flags   TEXT NOT NULL
);
CREATE TABLE edges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    src        TEXT NOT NULL,
    rel        TEXT NOT NULL,
    dst        TEXT NOT NULL,
    fact_class TEXT NOT NULL,
    props      TEXT NOT NULL,
    sources    TEXT NOT NULL,
    UNIQUE (src, rel, dst)
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

INDEXES = """
CREATE INDEX idx_nodes_class_key ON nodes(class, key);
CREATE INDEX idx_edges_src_rel ON edges(src, rel);
CREATE INDEX idx_edges_dst_rel ON edges(dst, rel);
CREATE INDEX idx_edges_rel ON edges(rel);
"""


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def write_graph(path: Path, nodes: Iterable[dict], edges: Iterable[dict], meta: dict) -> None:
    """Write a complete graph to a NEW sqlite file at `path` (caller handles atomic rename)."""
    if path.exists():
        path.unlink()
    con = sqlite3.connect(str(path))
    try:
        con.executescript(SCHEMA)
        con.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?)",
            (
                (n["id"], n["class"], n["key"], n["fact_class"], _dumps(n["props"]),
                 _dumps(n["sources"]), _dumps(sorted(n["dq_flags"])))
                for n in nodes
            ),
        )
        con.executemany(
            "INSERT INTO edges (src, rel, dst, fact_class, props, sources) VALUES (?,?,?,?,?,?)",
            (
                (e["src"], e["rel"], e["dst"], e["fact_class"], _dumps(e["props"]), _dumps(e["sources"]))
                for e in edges
            ),
        )
        con.executemany("INSERT INTO meta VALUES (?,?)", ((k, _dumps(v)) for k, v in meta.items()))
        con.executescript(INDEXES)
        con.commit()
    finally:
        con.close()


UNTRUSTED_FLAG = "UNTRUSTED_INSTRUCTION"


def is_untrusted(node: dict | None) -> bool:
    """True for a Statement/Message that holds text trying to instruct a reader or an assistant.
    Such text is stored verbatim as data and must never drive an answer, a tool call or a graph fact."""
    if not node:
        return False
    return bool(node.get("props", {}).get("untrusted")) or UNTRUSTED_FLAG in (node.get("dq_flags") or [])


class Graph:
    """Read-only view over a graph.sqlite file.

    Shared trust filter: the listing and traversal methods (`nodes`, `edges_out`, `edges_in`, `out`, `inn`) leave
    out untrusted nodes, and every edge that touches one, unless the caller passes `include_untrusted=True`.
    Direct lookups by id (`node`, `find`) and the raw exports (`all_nodes`, `all_edges`) are not filtered, so the
    stored evidence stays inspectable.
    """

    def __init__(self, path: str | Path):
        self.path = str(path)
        self.con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        self.con.row_factory = sqlite3.Row
        self._untrusted_ids: set[str] | None = None

    def untrusted_ids(self) -> set[str]:
        if self._untrusted_ids is None:
            self._untrusted_ids = {r["id"] for r in self.con.execute(
                "SELECT id FROM nodes WHERE dq_flags LIKE ?", (f'%"{UNTRUSTED_FLAG}"%',))}
        return self._untrusted_ids

    def close(self) -> None:
        self.con.close()

    # ---- row conversion -------------------------------------------------
    @staticmethod
    def _node(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {
            "id": row["id"], "class": row["class"], "key": row["key"],
            "fact_class": row["fact_class"], "props": json.loads(row["props"]),
            "sources": json.loads(row["sources"]), "dq_flags": json.loads(row["dq_flags"]),
        }

    @staticmethod
    def _edge(row: sqlite3.Row) -> dict:
        return {
            "src": row["src"], "rel": row["rel"], "dst": row["dst"],
            "fact_class": row["fact_class"], "props": json.loads(row["props"]),
            "sources": json.loads(row["sources"]),
        }

    # ---- lookups ----------------------------------------------------------
    def meta(self, key: str) -> Any:
        r = self.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else None

    def node(self, node_id: str) -> dict | None:
        return self._node(self.con.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone())

    def find(self, cls: str, key: str) -> dict | None:
        return self._node(
            self.con.execute("SELECT * FROM nodes WHERE class=? AND key=?", (cls, key)).fetchone())

    def nodes(self, cls: str, include_untrusted: bool = False) -> list[dict]:
        rows = self.con.execute("SELECT * FROM nodes WHERE class=? ORDER BY key", (cls,)).fetchall()
        out = [self._node(r) for r in rows]
        return out if include_untrusted else [n for n in out if n["id"] not in self.untrusted_ids()]

    def count_nodes(self, cls: str | None = None) -> int:
        if cls is None:
            return self.con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        return self.con.execute("SELECT COUNT(*) FROM nodes WHERE class=?", (cls,)).fetchone()[0]

    def count_edges(self, rel: str | None = None) -> int:
        if rel is None:
            return self.con.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        return self.con.execute("SELECT COUNT(*) FROM edges WHERE rel=?", (rel,)).fetchone()[0]

    def _trusted_edges(self, edges: list[dict], include_untrusted: bool) -> list[dict]:
        if include_untrusted:
            return edges
        bad = self.untrusted_ids()
        return [e for e in edges if e["src"] not in bad and e["dst"] not in bad]

    def edges_out(self, node_id: str, rel: str | None = None, include_untrusted: bool = False) -> list[dict]:
        if rel is None:
            rows = self.con.execute("SELECT * FROM edges WHERE src=?", (node_id,)).fetchall()
        else:
            rows = self.con.execute("SELECT * FROM edges WHERE src=? AND rel=?", (node_id, rel)).fetchall()
        return self._trusted_edges([self._edge(r) for r in rows], include_untrusted)

    def edges_in(self, node_id: str, rel: str | None = None, include_untrusted: bool = False) -> list[dict]:
        if rel is None:
            rows = self.con.execute("SELECT * FROM edges WHERE dst=?", (node_id,)).fetchall()
        else:
            rows = self.con.execute("SELECT * FROM edges WHERE dst=? AND rel=?", (node_id, rel)).fetchall()
        return self._trusted_edges([self._edge(r) for r in rows], include_untrusted)

    def out(self, node_id: str, rel: str, include_untrusted: bool = False) -> list[dict]:
        """Nodes reached by following `rel` forwards from `node_id`."""
        rows = self.con.execute(
            "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.dst WHERE e.src=? AND e.rel=? ORDER BY n.key",
            (node_id, rel)).fetchall()
        out = [self._node(r) for r in rows]
        return out if include_untrusted else [n for n in out if n["id"] not in self.untrusted_ids()]

    def inn(self, node_id: str, rel: str, include_untrusted: bool = False) -> list[dict]:
        """Nodes that point at `node_id` with `rel` (reverse traversal)."""
        rows = self.con.execute(
            "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.src WHERE e.dst=? AND e.rel=? ORDER BY n.key",
            (node_id, rel)).fetchall()
        out = [self._node(r) for r in rows]
        return out if include_untrusted else [n for n in out if n["id"] not in self.untrusted_ids()]

    def all_edges(self) -> Iterable[dict]:
        for r in self.con.execute("SELECT * FROM edges ORDER BY id"):
            yield self._edge(r)

    def all_nodes(self) -> Iterable[dict]:
        for r in self.con.execute("SELECT * FROM nodes ORDER BY id"):
            yield self._node(r)
