<!-- @scry.entry
id: lesson.scry-new-subdir-file-missed~79fdc326
kind: lesson
summary: >
  A marked file written into a directory created after the daemon started was never indexed: the inotify
  observer adds a watch on a new directory only after it reads the create event, so a file written in
  between (git checkout, mkdir -p then write) produced no event, and the periodic sweep only walked the
  exclude_dirs paths, never the watched trees. Seen 2026-12-19 on reflection: docs/setup/gemini-live.md
  unindexed for two hours until scry_surface. Fixed in 0.52.12: the observer lists a new directory after
  watching it, and the periodic sweep also walks watched top-level dirs. Also: new subdirectory not
  indexed, file missing from index, create then write race, IN_CREATE watch added late, git checkout new
  dir, _add_new_subdir_watch, _walk_new_dir, periodic sweep roots, _sweep_roots, watch gap, lost event,
  scry_surface fixes it, docs/setup.
status: active
weight: 0.8
tags: ["scope:scry", "scry", "topic:watcher", "watcher", "topic:inotify", "inotify", "topic:sweep", "sweep", "new-subdir", "race"]
rationale: >
  Prevents re-introducing a watch-then-list gap: any recursive inotify tree must add the watch on a new
  directory first and list its contents second, and a periodic sweep must cover watched trees too, because
  a watcher with no backstop turns one lost event into a permanent hole.
applies: changing the inotify observer, adding recursive watches, changing which paths the periodic sweep walks, debugging a marked file that scry_surface indexes but the daemon did not
seeded_questions:
  - "Why was a marked file in a new directory not indexed?"
  - "Why does scry_surface index a file the daemon missed?"
  - "Which paths does the periodic sweep walk?"
  - "scry new subdirectory not indexed race"
  - "inotify watch added after create event, files missed"
@scry.entry.end -->

# Lesson: a file in a new directory could go unindexed for good

Reported 2026-12-19 by the originator: `pattern.gemini-live-setup-gcloud~9aa78056`
did not load. Its file, `docs/setup/gemini-live.md` (in a directory created by
commit 5658c1dad), had no `scry__doc` row two hours after the commit, while the
rest of `docs/` was indexed. `scry_surface(path="docs/setup")` indexed it at once.

## Causes (confirmed by reproduction)

1. **Watch added after the event.** `SingleFdInotifyObserver` registers a watch on
   a new directory when it reads the parent's `IN_CREATE`. A file written into the
   directory between the create and the `inotify_add_watch` call raises no event
   (there was no watch to raise it), and nothing listed the directory afterwards.
   `git checkout`, `mkdir -p` followed by a write, and a moved-in tree all do this.
   The test `test_new_subdir_file_written_before_watch_is_added` forces the order
   and failed before the fix; the natural-timing test failed about one run in two.
2. **No backstop.** With `exclude_dirs` set (as on reflection) the periodic rescan
   is `sweep()`, which walked only the excluded paths and the track trees. Watched
   trees such as `docs/` were never re-walked, so a lost event stayed lost until a
   restart's catch-up scan or a manual `scry_surface`.

The 60 s rescan interval was not the problem: the rescan never looked at `docs/`.

## Fix (scry 0.52.12)

- `_add_new_subdir_watch` now calls `_walk_new_dir`: watch the directory, then
  list it and report each file to the handler, adding each subdirectory's watch
  before listing it.
- `ScryWatcher._sweep_roots()` adds every non-dot top-level directory to the sweep
  roots, and `sweep()` drops a root nested under another root so no file is
  stat'ed twice. On reflection the watched tree is about 7.5k files and takes
  about 0.16 s to stat.

## Rule

Add the watch, then list. And keep a stat-only backstop over everything the
watcher claims to cover, not only what it excludes.
