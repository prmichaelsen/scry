"""Tests for scripts/retrieval_bench.py on a tiny fixture database."""
import importlib.util
import json
import sqlite3
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "retrieval_bench", Path(__file__).resolve().parent.parent / "scripts" / "retrieval_bench.py")
rb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rb)

DOCS = [
    ("lesson.login~aaaa1111", "a.md", "Login codes live in state db", 0.9, "login codes counters restart"),
    ("lesson.other~bbbb2222", "b.md", "Unrelated note about colors", 0.5, "paint palette"),
    ("design.auth~cccc3333", "c.md", "Dashboard authentication design", 0.7, "login tokens"),
]


def make_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
    create table scry__doc(id text, current_path text, summary text, weight real);
    create virtual table scry__doc_fts using fts5(id, summary, rationale, applies, current_path);
    create virtual table scry__doc_tag_fts using fts5(tag, doc_id unindexed);
    create virtual table scry__doc_seeded_question_fts using fts5(question, doc_id unindexed);
    create table scry__file(path text, body text);
    create virtual table scry__file_fts using fts5(path, body);
    """)
    for id_, p, s, w, body in DOCS:
        db.execute("insert into scry__doc values (?,?,?,?)", (id_, p, s, w))
        db.execute("insert into scry__doc_fts values (?,?,?,?,?)", (id_, s, "", "", p))
        db.execute("insert into scry__file values (?,?)", (p, body))
        db.execute("insert into scry__file_fts values (?,?)", (p, body))
    db.execute("insert into scry__doc_tag_fts values ('login', 'lesson.login~aaaa1111')")
    db.commit()
    db.close()


def test_run_writes_one_record_per_system(tmp_path):
    dbp = tmp_path / "p.db"
    make_db(dbp)
    qp = tmp_path / "q.jsonl"
    qp.write_text(json.dumps({"qid": "T1", "text": "login codes", "terms": ["login", "codes"],
                              "as_run_ids": ["lesson.login~aaaa1111"]}) + "\n")
    out = tmp_path / "runs.jsonl"
    assert rb.main(["--db", str(dbp), "--questions", str(qp), "--out", str(out)]) == 0
    recs = [json.loads(l) for l in out.read_text().splitlines()]
    by = {r["system"]: r["results"] for r in recs}
    assert set(by) == set(rb.SYSTEMS) | {"as_run"}
    assert by["sql_like"][0] == "a.md"
    assert by["sql_fts"][0] == "a.md"
    assert by["scry_grep"][0] == "a.md"
    assert by["grep_or"][0] == "a.md" and "b.md" not in by["grep_or"]
    assert by["grep_and"] == ["a.md"]
    assert by["as_run"] == ["a.md"]


def test_gap_variant_and_term_fallback(tmp_path):
    dbp = tmp_path / "p.db"
    make_db(dbp)
    qp = tmp_path / "q.jsonl"
    qp.write_text(json.dumps({"qid": "T2", "text": "login codes",
                              "terms_gap": ["authentication tokens dashboard"]}) + "\n")
    out = tmp_path / "runs.jsonl"
    rb.main(["--db", str(dbp), "--questions", str(qp), "--out", str(out), "--systems", "sql_fts"])
    recs = [json.loads(l) for l in out.read_text().splitlines()]
    assert [r["system"] for r in recs] == ["sql_fts", "sql_fts@gap"]
    assert recs[0]["terms"]  # picked from the text
    assert recs[1]["results"][0] == "c.md"


def test_corpus_root_reads_disk_and_meta_written(tmp_path):
    """Under a scoped body_mode scry__file bodies are empty; with --corpus-root grep reads the disk."""
    dbp = tmp_path / "p.db"
    make_db(dbp)
    db = sqlite3.connect(dbp)
    db.execute("update scry__file set body=''")  # as a scoped body_mode leaves most rows
    db.commit()
    db.close()
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.md").write_text("Login codes counters")
    (root / "b.md").write_text("paint")
    (root / "c.md").write_text("login tokens")
    qp = tmp_path / "q.jsonl"
    qp.write_text(json.dumps({"qid": "T3", "text": "login", "terms": ["login", "codes"]}) + "\n")
    out = tmp_path / "runs.jsonl"
    rb.main(["--db", str(dbp), "--questions", str(qp), "--out", str(out), "--systems", "grep_or",
             "--corpus-root", str(root)])
    rec = json.loads(out.read_text().splitlines()[0])
    assert rec["results"] == ["a.md", "c.md"]
    meta = json.loads(Path(str(out) + ".meta.json").read_text())
    assert meta["scry_files"] == 3 and meta["scry_files_with_body"] == 0
    assert meta["grep_corpus_files"] == 3
    # without the root the grep system sees no bodies
    rb.main(["--db", str(dbp), "--questions", str(qp), "--out", str(out), "--systems", "grep_or"])
    assert json.loads(out.read_text().splitlines()[0])["results"] == []
