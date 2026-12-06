# AI collaboration log (handout §7.1 item 6)

## Main ways AI was used
- Claude (claude.ai, with access to the project folder): discussing design options against the handout and lecture notes,
  drafting `DESIGN.md`, writing first versions of the app (`app/`), the Lua scripts and the tests. Every design decision was
  discussed and chosen by me; AI-written code is checked by tests before it is kept.

## Cases where AI-generated code was wrong, caught by tests, and fixed

### 1. Timeline pagination stopped after the second page (off-by-one)
- **Symptom**: following `next_cursor` returned only 2 pages; e.g. 43 posts read with `limit=7` gave 14 items and then
  `next_cursor: null`.
- **Root cause**: the AI-written fan-out-on-read merge fetched `limit + 1` items per source to detect "there is a next
  page". The range query is inclusive of the cursor's score, so from page 2 on the cursor item itself came back and was
  filtered out, leaving exactly `limit` items and no signal that more existed.
- **Fix**: fetch `limit + 2` per source (at most one item per source can equal the cursor, because ts is strictly
  increasing per author). Commit: `fix: timeline pagination ...` (see git log).
- **Caught by**: first noticed by the official public suite (`pagination: no missing, newest first`); reproduced by our own
  `tests/run.py::check_pagination` (fails on 3 seeds before the fix, passes after).

### 2.

### 3.
