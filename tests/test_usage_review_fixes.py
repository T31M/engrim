"""Fixes from a real-store usage review: minder budget, cross-project capture, cross-project minder,
summary length warning."""
import io
import json
from contextlib import closing

import pytest

import engrim.cli as cli
from engrim import mcp_server


@pytest.fixture
def store(tmp_path):
    db = str(tmp_path / "memory.db")
    with closing(cli.connect(db)) as conn:
        yield conn, db


def _log(conn, project, ts, content, role="assistant"):
    conn.execute("INSERT INTO log(ts, project, session, role, content) VALUES(?,?,?,?,?)",
                 (ts, project, "s1", role, content))
    conn.commit()


def _assist(db, project, prompt, capsys, monkeypatch, *extra):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"prompt": prompt})))
    cli.main(["--db", db, "assist", "-p", project, *extra])
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]


# --------------------------------------------------------------------------- 1. minder budget

def test_long_record_does_not_block_shorter_relevant_ones(store, capsys, monkeypatch):
    conn, db = store
    long = "billing postgres decision " + "with a very long explanation " * 60
    cli.add_memory(conn, project="/p", type="decision", summary=long)
    cli.add_memory(conn, project="/p", type="fact", summary="billing postgres runs on version 16")
    ctx = _assist(db, "/p", "billing postgres question", capsys, monkeypatch, "-b", "600")
    assert "version 16" in ctx
    assert all(len(line) <= cli._MINDER_LINE_CAP + 1 for line in ctx.splitlines())


# --------------------------------------------------------------------------- 2. cross-project capture

DECISION = "We decided to deprecate ingest ALB port 8443 after checking the access logs."


def test_record_written_in_another_project_after_the_turn_counts_as_captured(store):
    conn, _db = store
    _log(conn, "/home", "2026-01-01T10:00:00Z", DECISION)
    cli.add_memory(conn, project="/repo", type="decision",
                   summary="deprecate ingest ALB port 8443 after checking the access logs")
    assert cli._is_captured(conn, "/home", DECISION, None, since="2026-01-01T10:00:00Z")
    assert not cli._is_captured(conn, "/home", DECISION, None)   # no turn time: project-only, as before


def test_record_written_earlier_in_the_same_session_counts(store):
    """Reply text is logged after the tool call that ran `engrim add`, so the record is older than
    the turn. Records written since the session started must still count."""
    conn, _db = store
    _log(conn, "/home", "2025-06-01T09:00:00Z", "first prompt of the session", role="user")
    rid = cli.add_memory(conn, project="/repo", type="decision",
                         summary="deprecate ingest ALB port 8443 after checking the access logs")
    conn.execute("UPDATE memories SET ts='2025-06-01T09:30:00+00:00' WHERE id=?", (rid,))
    conn.commit()
    _log(conn, "/home", "2025-06-01T09:31:00Z", DECISION)
    assert cli._is_captured(conn, "/home", DECISION, None, since="2025-06-01T09:31:00Z")


def test_older_record_in_another_project_is_not_evidence(store):
    conn, _db = store
    rid = cli.add_memory(conn, project="/repo", type="decision",
                         summary="deprecate ingest ALB port 8443 after checking the access logs")
    conn.execute("UPDATE memories SET ts='2025-06-01T00:00:00+00:00' WHERE id=?", (rid,))
    conn.commit()
    assert not cli._is_captured(conn, "/home", DECISION, None, since="2026-01-01T10:00:00Z")


def test_review_and_count_clear_after_a_cross_project_capture(store, capsys):
    conn, db = store
    cli.add_memory(conn, project="/home", type="fact", summary="seed so the home project has a floor")
    conn.execute("UPDATE memories SET ts='2025-01-01T00:00:00+00:00'")
    conn.commit()
    _log(conn, "/home", "2026-01-01T10:00:00Z", DECISION)
    assert cli._uncaptured_count(conn, "/home") == 1           # also primes the count cache
    cli.add_memory(conn, project="/repo", type="decision",
                   summary="deprecate ingest ALB port 8443 after checking the access logs")
    assert cli._uncaptured_count(conn, "/home") == 0           # cache must see the other project's write
    cli.main(["--db", db, "review", "-p", "/home"])
    assert "appear to be in curated memory" in capsys.readouterr().out
    out = json.loads(mcp_server._tool_review(conn, {"project": "/home"}))
    assert out["uncaptured"] == []


# --------------------------------------------------------------------------- 3. cross-project minder

def test_cross_project_minder_is_opt_in_and_labelled(store, capsys, monkeypatch):
    conn, db = store
    cli.add_memory(conn, project="/home", type="fact", summary="unrelated note about office plants")
    cli.add_memory(conn, project="/work/ingestion-service", type="fact",
                   summary="ingest ALB listener port exists for customer Alpiq per Jira ticket")
    prompt = "why does the ingest ALB listener port exist for Alpiq"
    off = _assist(db, "/home", prompt, capsys, monkeypatch)
    assert "Alpiq per Jira" not in off
    on = _assist(db, "/home", prompt, capsys, monkeypatch, "--cross-project", "2")
    assert "Alpiq per Jira" in on
    assert "ingestion-service" in on


def test_cross_project_hits_are_not_crowded_out_by_in_project_ones(store, capsys, monkeypatch):
    conn, db = store
    for i in range(5):
        cli.add_memory(conn, project="/home", type="fact",
                       summary=f"ingest note {i} " + "padding words " * 25)
    cli.add_memory(conn, project="/work/ingestion-service", type="fact",
                   summary="ingest ALB listener port exists for customer Alpiq per Jira ticket")
    ctx = _assist(db, "/home", "why does the ingest ALB listener port exist for Alpiq",
                  capsys, monkeypatch, "-b", "800", "--cross-project", "1")
    assert "Alpiq per Jira" in ctx
    body = ctx.split("\n[engrim · auto-curate]")[0]
    assert len(body) <= 800 + len("Possibly-relevant project memory (engrim), pulled for this "
                                  "message - use if helpful:\n")


def test_cross_project_minder_skips_weak_matches(store, capsys, monkeypatch):
    conn, db = store
    cli.add_memory(conn, project="/home", type="fact", summary="seed")
    cli.add_memory(conn, project="/other", type="fact", summary="listener for the kitchen radio")
    ctx = _assist(db, "/home", "why does the ingest ALB listener port exist for Alpiq",
                  capsys, monkeypatch, "--cross-project", "2")
    assert "kitchen radio" not in ctx


# --------------------------------------------------------------------------- 4. summary length warning

def test_cli_add_warns_on_long_summary(store, capsys):
    _conn, db = store
    cli.main(["--db", db, "add", "-p", "/p", "-t", "fact", "-s", "x" * 250])
    err = capsys.readouterr().err
    assert "250" in err and "-d" in err
    cli.main(["--db", db, "add", "-p", "/p", "-t", "fact", "-s", "a short and sweet summary"])
    assert capsys.readouterr().err == ""


def test_mcp_add_warns_on_long_summary(store):
    conn, _db = store
    out = json.loads(mcp_server._tool_add(conn, {"type": "fact", "summary": "y" * 250, "project": "/p"}))
    assert "warning" in out and "250" in out["warning"]
    out = json.loads(mcp_server._tool_add(conn, {"type": "fact", "summary": "short one", "project": "/p"}))
    assert "warning" not in out
