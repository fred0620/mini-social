# Official perf tool (workload w1)

Measures throughput, high-load (1,000 rps) and scale-out on YOUR computer and writes `results/loadtest.json` + `results/loadtest.log`.
At the Demo you run the short version live; if its r is more than 35 % below the r in your `loadtest.json`, or you scored very high, the TA reruns the full tool on the grading machine and if numbers then differ by more than 15 % the TA's value is used.

## Run
    pip install aiohttp pyyaml
    python perf/perf.py run                # full run (about 8-12 min plus image builds); needs docker compose
    python perf/perf.py run --quick        # 30 % durations, only to try the tool
    python perf/perf.py run --tag baseline # measure the code at git tag `baseline` (calibration + app=3 only) -> results/baseline_loadtest.json
    python perf/perf.py run --short        # Demo version, about 3 minutes (calibration + app=3 only) -> results/demo_loadtest.json, not graded
    python perf/perf.py score results/loadtest.json
    python perf/perf.py compare results/demo_loadtest.json results/loadtest.json --threshold 0.35

Before running: stop your own stack (`make down`), close other heavy programs, make sure nothing listens on ports 8080/8081, and give Docker at least 8 CPUs / 6 GB if you can.
The tool starts and stops its own compose projects (`ms_calib`, `ms_perf`), so it does `docker compose down -v` on your repo's stack: you start from empty data.

## What it does
1. Starts the calibration service (a trivial Redis counter, fixed resources) and measures it -> machine speed.
2. Starts your stack with `--scale app=3`, waits for /health (limit 300 s), seeds 300 users, 1,500 posts, a follow graph.
3. Throughput: 300 concurrent clients, 15 s warm-up + 45 s measured. Mix: 20 % post, 10 % reply, 10 % like/unlike, 2 % follow, 50 % timeline (limit 20), 8 % post page.
4. High-load: the data is reset and re-seeded, then a read-heavy mix (5 % post, 3 % reply, 3 % like, 1 % follow, 70 % timeline, 18 % post page), open loop at 1,000 rps with up to 1,000 connections for 30 s (5 s ramp ignored). Error rate must be <= 1 % (an error is a non-expected status, a timeout > 5 s, or a connection failure).
5. Starts your stack with `--scale app=1`, same workload, 15 s warm-up + 3 x 20 s windows; T1 = median of the three windows.
6. Measures calibration again; if it moved by more than 25 % the run is marked `noisy` -- rerun.

## Scores (indicative; the TA recomputes)
- r = T3 / T_calibration; throughput score = 6 x min(1, r / R_target), where R_target = 0.7 x the reference ratio (published with the tool).
- rho = T3 / max(T1, 0.25 x R_target x T_calibration); scale-out score = 5 x clamp((rho - 1) / 0.6, 0, 1).
- `--no-docker` runs (mode `external`) are for practice only and are not accepted for grading.
- Do not edit `results/loadtest.json`; it carries a digest and the TA compares it with a re-run. Forged results count as academic misconduct.

## Which file is for what
- `results/loadtest.json`: your final version, full run (graded for item 4). Run it with your `final` tag checked out and a clean working tree.
- `results/baseline_loadtest.json`: the `baseline` tag, same tool (`--tag baseline`); only its r and read p99 are used, for the improvement ratio in `docs/design.json`.
- `results/demo_loadtest.json`: produced at the Demo (`--short`); not graded, only a cross-check.
Run `--tag baseline` on the same machine and in the same session as the final run, so that r values are comparable.
