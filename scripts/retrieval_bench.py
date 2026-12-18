# @scry.entry
# id: code.scry-retrieval-bench-harness~aa634d7b
# kind: code
# status: active
# weight: 0.5
# tags:
#   - "scry-bench"
#   - "benchmark"
#   - "topic:benchmark"
#   - "scope:scry"
#   - "retrieval"
#   - "topic:retrieval-quality"
# summary: >
#   One command that runs the retrieval benchmark's systems (sql_like, sql_fts, sql_marker,
#   scry_grep, grep_or, grep_and, the @gap variants, as_run) over a question file against any scry
#   project database, read-only, and writes the ranked run file plus a .meta.json with corpus counts.
#   With --corpus-root the grep systems read files from disk, as rg did in the pilot. Also: scry
#   benchmark harness, retrieval_bench.py, run file, corpus-root, grep baseline, benchmark runner,
#   scoped body_mode, frozen corpus run.
# rationale: >
#   The pilot's scripts were tied to the reflection checkout and a rg binary. The release gate needs a
#   run that takes only a database, questions and a corpus root, so the same command can score each
#   released version.
# applies: >
#   running the scry retrieval benchmark, scoring a release against the baseline, adding a system
# implements: ["design.scry-retrieval-benchmark~b3d1f3fb"]
# seeded_questions:
#   - "How do I run the scry retrieval benchmark?"
#   - "scry retrieval_bench.py usage"
#   - "benchmark run file format"
# @scry.entry.end
"""Run the scry retrieval benchmark systems over a question file.

Usage:
  python3 -I scripts/retrieval_bench.py --db PROJECT.db \
      --questions questions.jsonl --out runs.jsonl [--systems a,b,c]

Reads a scry project database read-only and a question file (one JSON
object per line with qid, text, optional context, terms, terms_gap,
as_run_ids). Writes one line per (question, system) to the run file:
  {"qid", "system", "terms", "results": [ranked corpus paths, top 200]}

The corpus is the set of files in the database's scry__file table. The
plain-search systems read file bodies from that table, so the database
alone fixes the corpus and the run needs no checkout and no rg binary.

Systems (all use the same term list, so differences are the system's own):
  sql_like    LIKE %term% over summary, ordered by terms matched, then weight
  sql_fts     FTS5 MATCH over scry__doc_fts, prefix terms ORed, bm25 order
  sql_marker  reciprocal-rank fusion of doc, tag and seeded-question FTS
  scry_grep   FTS5 MATCH over scry__file_fts bodies, bm25 order
  grep_or     case-insensitive substring match of each term over bodies; files
              ranked by distinct terms matched, then total hits (best case
              for plain grep)
  grep_and    files holding all of the first 3 terms, ranked by hits
  as_run      ranked paths of the question's as_run_ids (failure questions)
Each system also runs as NAME@gap on terms_gap when a question has one.
"""
import argparse
import fnmatch
import json
import os
import re
import sqlite3
import sys

TOP = 200
MAX_READ = 5_000_000
SYSTEMS = ["sql_like", "sql_fts", "sql_marker", "scry_grep", "grep_or", "grep_and"]
STOP = set("""a an and are as at be but by can for from has have how if in into is it its not of on or so
that the their then there this to was were what when where which while who why will with without
after before again also any been being both did does done each fix new now one only other own same
some such than them these they those too under until use used uses very via you your our out all
add build make made get got set see via per""".split())


def words(text):
    seen, out = set(), []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", text):
        wl = w.lower()
        if wl in STOP or wl in seen:
            continue
        seen.add(wl)
        out.append(wl)
    return out


def terms_for(db, text, context="", n=6):
    """Pick n query terms: subject words first, then rarest in the marker index.
    Words with no marker hit or more than 2500 are dropped."""
    subj = words(text)
    ctx = [w for w in words(context) if w not in subj]
    scored = []
    for rank, w in enumerate(subj + ctx):
        try:
            df = db.execute("select count(*) from scry__doc_fts where scry__doc_fts match ?",
                            (f'"{w}"*',)).fetchone()[0]
        except sqlite3.Error:
            continue
        if 1 <= df <= 2500:
            scored.append((0 if w in subj else 1, max(df, 8), rank, w))
    scored.sort()
    return [w for *_, w in scored[:n]]


def gap_terms(q):
    """Content words of terms_gap that share no 5-letter stem with the
    question's own words; at most 8."""
    own = {w[:5] for w in re.findall(r"[a-z0-9]+", (q["text"] + " " + " ".join(q.get("terms", []))).lower())
           if len(w) > 3}
    out = []
    for t in q.get("terms_gap", []):
        for w in re.findall(r"[a-z0-9]+", t.lower()):
            if len(w) > 3 and w not in STOP and w[:5] not in own and w not in out:
                out.append(w)
    return out[:8]


def q_or(ts):
    return " OR ".join('"%s"*' % t.replace('"', "") for t in ts)


def path_of(db, doc_ids):
    out = []
    for d in doc_ids:
        r = db.execute("select current_path from scry__doc where id=?", (d,)).fetchone()
        if r and r[0]:
            out.append(r[0])
    return out


def sys_sql_like(db, ts, ctx):
    score = " + ".join("(summary LIKE ?)" for _ in ts)
    where = " OR ".join("summary LIKE ?" for _ in ts)
    args = [f"%{t}%" for t in ts]
    sql = (f"select current_path from scry__doc where current_path is not null and ({where}) "
           f"order by ({score}) desc, weight desc limit {TOP}")
    return [r[0] for r in db.execute(sql, args + args)]


def sys_sql_fts(db, ts, ctx):
    sql = ("select d.current_path from scry__doc_fts f join scry__doc d on d.id=f.id "
           "where scry__doc_fts match ? and d.current_path is not null "
           "order by bm25(scry__doc_fts, 5.0, 10.0, 2.0, 5.0, 1.0) limit ?")
    return [r[0] for r in db.execute(sql, (q_or(ts), TOP))]


def sys_sql_marker(db, ts, ctx):
    m = q_or(ts)
    lists = [
        sys_sql_fts(db, ts, ctx),
        path_of(db, [r[0] for r in db.execute(
            "select doc_id from scry__doc_tag_fts where scry__doc_tag_fts match ? "
            "order by bm25(scry__doc_tag_fts) limit ?", (m, TOP))]),
        path_of(db, [r[0] for r in db.execute(
            "select doc_id from scry__doc_seeded_question_fts where scry__doc_seeded_question_fts match ? "
            "order by bm25(scry__doc_seeded_question_fts) limit ?", (m, TOP))]),
    ]
    score = {}
    for lst in lists:
        for i, p in enumerate(dict.fromkeys(lst)):
            score[p] = score.get(p, 0) + 1.0 / (60 + i)
    return [p for p, _ in sorted(score.items(), key=lambda x: -x[1])][:TOP]


def sys_scry_grep(db, ts, ctx):
    sql = ("select path from scry__file_fts where scry__file_fts match ? "
           "order by bm25(scry__file_fts, 1.0, 1.0) limit ?")
    return [r[0] for r in db.execute(sql, (q_or(ts), TOP))]


class Bodies:
    """File bodies of the corpus, lowercased, loaded once; per-term hit counts cached."""

    def __init__(self, db, exclude=(), root=None):
        """With root, read each corpus file from disk (what plain grep sees). Without it,
        use the bodies stored in scry__file, which a scoped body_mode leaves empty for
        most files, so the grep systems then see only the files scry also has bodies for."""
        self.files = []
        for p, b in db.execute("select path, body from scry__file"):
            if any(fnmatch.fnmatch(p, g) or fnmatch.fnmatch(p.rsplit("/", 1)[-1], g) for g in exclude):
                continue
            if root:
                try:
                    with open(os.path.join(root, p), "rb") as fh:
                        b = fh.read(MAX_READ).decode("utf-8", "ignore")
                except OSError:
                    b = ""
            self.files.append((p, (b or "").lower()))
        self.paths = {p for p, _ in self.files}
        self._cache = {}

    def counts(self, term):
        t = term.lower()
        if t not in self._cache:
            # matching lines per file, like `rg -c`
            self._cache[t] = {p: sum(1 for ln in b.splitlines() if t in ln)
                              for p, b in self.files if t in b}
        return self._cache[t]


def grep_hits(bodies, ts):
    hits = {}
    for t in ts:
        for p, n in bodies.counts(t).items():
            d = hits.setdefault(p, [0, 0])
            d[0] += 1
            d[1] += n
    return hits


def sys_grep_or(db, ts, ctx):
    hits = grep_hits(ctx, ts)
    return [p for p, _ in sorted(hits.items(), key=lambda x: (-x[1][0], -x[1][1], x[0]))][:TOP]


def sys_grep_and(db, ts, ctx):
    k3 = ts[:3]
    hits = grep_hits(ctx, ts)
    both = [p for p in hits if all(p in ctx.counts(t) for t in k3)]
    return sorted(both, key=lambda p: (-hits[p][1], p))[:TOP]


FUNCS = {"sql_like": sys_sql_like, "sql_fts": sys_sql_fts, "sql_marker": sys_sql_marker,
         "scry_grep": sys_scry_grep, "grep_or": sys_grep_or, "grep_and": sys_grep_and}


def run_question(db, bodies, q, systems, plan_terms, gap):
    """Return a list of run records for one question."""
    out = []
    variants = [("", plan_terms)]
    if len(gap) >= 2:
        variants.append(("@gap", gap))
    for suffix, ts in variants:
        if not ts:
            continue
        for name in systems:
            try:
                res = FUNCS[name](db, ts, bodies)
            except sqlite3.Error as e:
                print(f"{q['qid']} {name}{suffix}: {e}", file=sys.stderr)
                res = []
            out.append({"qid": q["qid"], "system": name + suffix, "terms": ts, "results": res})
    if q.get("as_run_ids"):
        out.append({"qid": q["qid"], "system": "as_run", "terms": plan_terms,
                    "results": path_of(db, q["as_run_ids"])})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="scry project database (opened read-only)")
    ap.add_argument("--questions", required=True, help="questions JSONL")
    ap.add_argument("--out", required=True, help="run file to write (JSONL)")
    ap.add_argument("--corpus-root", help="directory the database's paths are relative to; when given, "
                    "the grep systems read files from disk instead of scry__file bodies")
    ap.add_argument("--grep-exclude", default="*.jsonl,*/node_modules/*,*/.git/*",
                    help="comma list of globs the grep_or and grep_and systems skip (rg in the pilot "
                         "skipped jsonl, node_modules and .git); scry_grep is not affected")
    ap.add_argument("--systems", default=",".join(SYSTEMS), help="comma list; default all")
    args = ap.parse_args(argv)
    systems = [s for s in args.systems.split(",") if s]
    bad = [s for s in systems if s not in FUNCS]
    if bad:
        ap.error(f"unknown systems: {bad}; choose from {SYSTEMS}")
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    bodies = Bodies(db, [g for g in args.grep_exclude.split(',') if g], args.corpus_root)
    qs = [json.loads(l) for l in open(args.questions) if l.strip()]
    with open(args.out, "w") as fo:
        for q in qs:
            plan = q.get("terms") or terms_for(db, q["text"], q.get("context", ""))
            for rec in run_question(db, bodies, q, systems, plan, gap_terms(q)):
                fo.write(json.dumps(rec) + "\n")
            print(q["qid"], plan, file=sys.stderr)
    meta = {"db": os.path.abspath(args.db), "questions": os.path.abspath(args.questions),
            "systems": systems, "corpus_root": args.corpus_root, "grep_exclude": args.grep_exclude,
            "scry_files": db.execute("select count(*) from scry__file").fetchone()[0],
            "scry_files_with_body": db.execute(
                "select count(*) from scry__file where length(coalesce(body,''))>0").fetchone()[0],
            "grep_corpus_files": len(bodies.files), "questions_run": len(qs)}
    with open(args.out + ".meta.json", "w") as fm:
        json.dump(meta, fm, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
