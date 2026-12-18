"""`engrim recall --all`: one ranked search across every project, each hit labelled with its project."""
import json
from contextlib import closing

import pytest

import engrim.cli as cli
from engrim import mcp_server


@pytest.fixture
def store(tmp_path):
    db = str(tmp_path / "memory.db")
    with closing(cli.connect(db)) as conn:
        cli.add_memory(conn, project="/home", type="fact", summary="office plants need weekly water")
        cli.add_memory(conn, project="/work/ingestion-service", type="decision",
                       summary="deprecate ingest ALB port 8443 listener for Alpiq")
        cli.add_memory(conn, project="/work/infra", type="fact",
                       summary="ingest ALB access logs land in the prod log bucket")
        yield conn, db


def _recall(db, capsys, *args):
    cli.main(["--db", db, "recall", *args])
    return capsys.readouterr()


def test_default_recall_stays_in_the_current_project(store, capsys):
    _conn, db = store
    out = _recall(db, capsys, "-p", "/home", "-q", "ingest ALB Alpiq").out
    assert "8443" not in out


def test_all_finds_records_in_other_projects_and_labels_them(store, capsys):
    _conn, db = store
    out = _recall(db, capsys, "--all", "-q", "ingest ALB Alpiq").out
    assert "deprecate ingest ALB port 8443" in out
    assert "ingestion-service" in out
    assert "/work/infra" in out or "infra" in out
    assert "project=all" in out


def test_all_honours_filters(store, capsys):
    _conn, db = store
    out = _recall(db, capsys, "--all", "-q", "ingest ALB", "-t", "decision").out
    assert "8443" in out
    assert "access logs" not in out


def test_all_json_carries_each_record_project(store, capsys):
    _conn, db = store
    recs = json.loads(_recall(db, capsys, "--all", "-q", "ingest ALB", "--json").out)
    assert {r["project"] for r in recs} >= {"/work/ingestion-service", "/work/infra"}


def test_all_and_project_are_mutually_exclusive(store, capsys):
    _conn, db = store
    with pytest.raises(SystemExit):
        cli.main(["--db", db, "recall", "--all", "-p", "/home", "-q", "ALB"])


def test_all_searches_every_transcript_log(store, capsys):
    conn, db = store
    conn.execute("INSERT INTO log(ts, project, session, role, content) VALUES(?,?,?,?,?)",
                 ("2026-12-01T10:00:00Z", "/work/infra", "s1", "assistant", "rotated the zebra cert"))
    conn.commit()
    out = _recall(db, capsys, "--all", "-q", "zebra", "--log").out
    assert "rotated the zebra cert" in out


def test_mcp_recall_all_projects(store):
    conn, _db = store
    out = json.loads(mcp_server._tool_recall(conn, {"query": "ingest ALB Alpiq", "all_projects": True}))
    assert out["project"] == "all"
    assert any(r["project"] == "/work/ingestion-service" for r in out["records"])
    out = json.loads(mcp_server._tool_recall(conn, {"query": "ingest ALB Alpiq", "project": "/home"}))
    assert not any(r["project"] == "/work/ingestion-service" for r in out["records"])


def test_mcp_schema_exposes_all_projects():
    schema = next(t for t in mcp_server.TOOLS if t["name"] == "engrim_recall")["inputSchema"]
    assert schema["properties"]["all_projects"]["type"] == "boolean"
