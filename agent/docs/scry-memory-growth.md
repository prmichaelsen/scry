# High memory use in a long-lived `scry` process

**Status: two ways to use too much memory or too many threads were found and
fixed. Neither is confirmed as the cause of the original observation.**

## Observation

A `scry` MCP server process was seen holding about 3 GB of resident memory
after roughly a day of running, with a small index. A fresh process uses about
55 MB. The version was not recorded and was probably older than 0.52. There was
one snapshot and no heap profile, so it is not known whether memory grew
steadily or jumped once.

## Reproduced on 0.52.14

| Test | 0.52.14 | With the fix |
|---|---|---|
| `scry_sql` join returning 1.44 million rows from a 1,200-row table | all rows returned, 445 MB more peak memory | stops at 10,000 rows, 3 MB more |
| Extra threads while 1,000 changed paths wait in one debouncer | 1,000 | 1 |

1. **Unlimited query results.** `run_query` read every row into memory. A join
   with a missing condition produces a huge result from a small index, and
   Python may not return the freed memory to the system.
2. **One timer thread per changed path.** A burst of file changes started a
   thread for each path. The watcher also queued changes to ignored files.

## Fixes

- `scry_sql` limits rows, result size and run time, and says when a result was
  cut off. This is a separate change from the watcher fix.
- The watcher uses one debounce thread per event kind and drops changes to
  ignored files.

## If it happens again

Before stopping the process, record the scry version, `VmRSS`, `VmHWM`,
`RssAnon`, the thread count, the index size and the recent queries. Two or more
readings over time show whether memory grows steadily or jumped once.
