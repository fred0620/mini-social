#!/usr/bin/env python3
"""Mini Social official perf tool.

  python perf/perf.py run                      full run with docker (calibration, app=3, 1000 rps, app=1) -> results/loadtest.json
  python perf/perf.py run --no-docker --base-url http://localhost:8080 --calib-url http://localhost:8081
                                               measure an already running system (practice only; not accepted for grading)
  python perf/perf.py score results/loadtest.json            recompute indicative scores from a results file
  python perf/perf.py run --short                            Demo: about 3 minutes, calibration + app=3 only -> results/demo_loadtest.json
  python perf/perf.py run --tag baseline                     measure the baseline tag -> results/baseline_loadtest.json (needed by docs/design.json)
  python perf/perf.py compare results/demo_loadtest.json results/loadtest.json --threshold 0.35
  python perf/perf.py compare student.json ta.json           TA: compare a student's numbers with the TA's rerun

Env: ADMIN_TOKEN (optional; the tool generates one for docker runs).  Needs: python3.10+, aiohttp, docker compose (full run).
Do not run anything else heavy while the tool runs: close browsers, IDE builds, other containers.
"""
import argparse, hashlib, json, os, platform, resource, secrets, shutil, statistics, subprocess, sys, time, urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
CFG = json.load(open(os.path.join(HERE, "config.json")))
LOG = None


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if LOG: LOG.write(line + "\n"); LOG.flush()


def sh(cmd, env=None, cwd=None, check=True, timeout=None):
    log("$ " + " ".join(cmd))
    r = subprocess.run(cmd, env={**os.environ, **(env or {})}, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if LOG and (r.stdout or r.stderr): LOG.write((r.stdout + r.stderr)[-4000:] + "\n")
    if check and r.returncode != 0:
        raise SystemExit(f"command failed ({r.returncode}): {' '.join(cmd)}\n{r.stderr[-800:]}")
    return r


def wait_http(url, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200: return time.time() - t0
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit(f"timeout waiting for {url} ({timeout}s)")


def machine_info():
    info = {"os": platform.platform(), "machine": platform.machine(), "cpus": os.cpu_count(), "python": platform.python_version()}
    r = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True)
    info["docker"] = r.stdout.strip() if r.returncode == 0 else None
    r = subprocess.run(["docker", "info", "--format", "{{.NCPU}} cpus {{.MemTotal}} bytes"], capture_output=True, text=True)
    info["docker_vm"] = r.stdout.strip() if r.returncode == 0 else None
    try: info["loadavg"] = os.getloadavg()
    except Exception: pass
    return info


def git_info(repo):
    def g(*a):
        r = subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    return {"commit": g("rev-parse", "HEAD"), "dirty": bool(g("status", "--porcelain", "--", ".", ":(exclude)results", ":(exclude,glob)**/__pycache__/**")), "tags": (g("tag", "--points-at", "HEAD") or "").split()}   # results/ and __pycache__ (the tool's own outputs) do not count


def digest(obj):
    d = {k: v for k, v in obj.items() if k != "digest"}
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------- stages
def kfac(quick):
    return quick if isinstance(quick, float) else (0.3 if quick else 1)


def calibrate(url, label, quick):
    import loadgen
    D = CFG["durations"]
    k = kfac(quick)
    log(f"calibration ({label}): {url}")
    res = loadgen.run_stage("calib", "closed", url, [], [], total=(D["calib_warmup"] + D["calib_measure"]) * k,
                            warmup=D["calib_warmup"] * k, concurrency=300)
    log(f"  calibration T = {res['throughput']:.0f} req/s, errors {res['error_rate']:.3%}")
    return res


def student_stage(base, token, scale_label, quick, windows=None, measure=None):
    import loadgen
    D = CFG["durations"]
    k = kfac(quick)
    log(f"seeding ({scale_label})")
    users, pool = loadgen.seed(base, token)
    warm, meas = D["warmup"] * k, (measure or D["measure"]) * k
    log(f"throughput stage ({scale_label}): 300 concurrent, warmup {warm:.0f}s + measure {meas:.0f}s")
    res = loadgen.run_stage("student", "closed", base, users, pool, total=warm + meas, warmup=warm, concurrency=300,
                            windows=windows)
    log(f"  T = {res['throughput']:.0f} req/s, errors {res['error_rate']:.3%}, read p99 {res['read_p99_ms']}, write p99 {res['write_p99_ms']}")
    return res, users, pool


def highload_stage(base, token, quick):
    """Re-seed first: the throughput stage leaves a lot of data behind and a write-heavy mix would slow every system down; the 1,000 rps check uses fresh data and a read-heavy mix."""
    import loadgen
    D = CFG["durations"]
    k = kfac(quick)
    log("high-load stage: re-seeding, then 1000 rps (read-heavy mix), up to 1000 connections")
    users, pool = loadgen.seed(base, token)
    res = loadgen.run_stage("student", "open", base, users, pool, total=D["highload_total"] * k,
                            warmup=D["highload_warmup"] * k, rate=1000, conns=1000, mix="highload")
    log(f"  achieved {res['throughput']:.0f} rps, errors {res['error_rate']:.3%}, p99 {res['all_p99_ms']} ms, client lag events {res['client_lag_events']}")
    return res


# ---------------------------------------------------------------- scoring (indicative; TA recomputes)
def derive(res):
    R = CFG["reference_ratio"]
    T3 = res["throughput"]["T"]
    Tc = res["calibration"]["mean"]
    out = {"r": T3 / Tc if Tc else None, "R_target": None, "throughput_score": None, "scale_out_score": None,
           "rho": None, "highload_ok": (res["high_load"]["error_rate"] <= CFG["highload_max_error_rate"]) if res.get("high_load") else None}
    if R:
        out["R_target"] = CFG["target_fraction"] * R
        out["throughput_score"] = round(6 * min(1.0, out["r"] / out["R_target"]), 2) if out["highload_ok"] is not False else None
    so = res.get("scale_out")
    if so and so.get("T1") is not None:
        floor = CFG["scale_out_floor_fraction"] * out["R_target"] * Tc if out["R_target"] else 0
        out["rho"] = T3 / max(so["T1"], floor, 1e-9)
        full = CFG["scale_out_full_rho"]
        span = full - 1
        out["scale_out_score"] = round(5 * max(0.0, min(1.0, (out["rho"] - 1) / span)), 2)
    return out


def cmd_run(a):
    global LOG
    repo = os.path.abspath(a.project_dir)
    results_dir = os.path.join(repo, "results")
    os.makedirs(results_dir, exist_ok=True)
    label = "demo" if a.short else (a.tag or "final")
    default_out = {"demo": "demo_loadtest.json", "baseline": "baseline_loadtest.json"}.get(label, "loadtest.json" if not a.tag else f"{a.tag}_loadtest.json")
    out_path = os.path.abspath(a.out) if a.out else os.path.join(results_dir, default_out)
    run_dir, wt = repo, None
    if a.tag:
        import tempfile
        wt = tempfile.mkdtemp(prefix="ms_perf_wt_")
        r = subprocess.run(["git", "-C", repo, "worktree", "add", "--detach", wt, a.tag], capture_output=True, text=True)
        if r.returncode: raise SystemExit(f"git tag '{a.tag}' not found: {r.stderr.strip()}")
        run_dir = wt
    try:
        return _run(a, repo, run_dir, results_dir, out_path, label)
    finally:
        if wt: subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", wt], capture_output=True)


def _run(a, repo, run_dir, results_dir, out_path, label):
    global LOG
    partial = a.short or bool(a.tag)           # calibration + app=3 throughput only; no high-load, no scale-out
    if a.short and not a.quick: a.quick = 0.6   # "short" = 60% durations (about 3 minutes in total)
    os.makedirs(results_dir, exist_ok=True)
    LOG = open(os.path.splitext(out_path)[0] + ".log", "w")
    try: resource.setrlimit(resource.RLIMIT_NOFILE, (min(resource.getrlimit(resource.RLIMIT_NOFILE)[1], 20000),) * 2)
    except Exception: pass
    res = {"tool_version": CFG["tool_version"], "workload_version": CFG["workload_version"],
           "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "mode": "external" if a.no_docker else "docker",
           "git": git_info(run_dir), "machine": machine_info(), "quick": a.quick, "label": label, "tag": a.tag, "partial": partial}
    token = os.environ.get("ADMIN_TOKEN") or secrets.token_hex(8)
    calib = []
    if a.no_docker:
        base, cbase = a.base_url, a.calib_url
        calib.append(calibrate(cbase, "before", a.quick))
        s3, users, pool = student_stage(base, os.environ.get("ADMIN_TOKEN", token), "external", a.quick)
        hl = None if partial else highload_stage(base, os.environ.get("ADMIN_TOKEN", token), a.quick)
        calib.append(calibrate(cbase, "after", a.quick))
        s1 = None
    else:
        if not shutil.which("docker"): raise SystemExit("docker not found")
        import socket
        for port in (8080, 8081):   # the tool starts its own stacks on these ports; fail fast instead of after calibration
            s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try: s.bind(("0.0.0.0", port))
            except OSError: raise SystemExit(f"port {port} is in use. Stop your own stack first (`make down` / `docker compose down`), then rerun; "
                                             "the perf tool starts and measures its own copy of your stack.")
            finally: s.close()
        if not os.path.exists(os.path.join(run_dir, "docker-compose.yml")): raise SystemExit("docker-compose.yml not found in " + run_dir)
        cdir = os.path.join(HERE, "calibration")
        cp = ["docker", "compose", "-p", "ms_calib"]
        sp = ["docker", "compose", "-p", "ms_perf"]
        env = {"ADMIN_TOKEN": token}
        sh(cp + ["down", "-v", "--remove-orphans"], cwd=cdir, check=False)
        sh(sp + ["down", "-v", "--remove-orphans"], cwd=run_dir, env=env, check=False)
        try:
            sh(cp + ["up", "-d", "--build"], cwd=cdir, timeout=900)
            wait_http("http://localhost:8081/health", 120)
            calib.append(calibrate("http://localhost:8081", "before", a.quick))
            sh(cp + ["down", "-v"], cwd=cdir)
            # ---- app=3 (main test)
            sh(sp + ["up", "-d", "--build", "--scale", "app=3"], cwd=run_dir, env=env, timeout=1800)
            res["startup_s"] = round(wait_http("http://localhost:8080/health", 300), 1)
            s3, users, pool = student_stage("http://localhost:8080", token, "app=3", a.quick)
            hl = None if partial else highload_stage("http://localhost:8080", token, a.quick)
            sh(sp + ["down", "-v"], cwd=run_dir, env=env)
            # ---- app=1 (scale-out reference)
            s1 = None
            if not (a.skip_scale_out or partial):
                sh(sp + ["up", "-d", "--scale", "app=1"], cwd=run_dir, env=env, timeout=900)
                wait_http("http://localhost:8080/health", 300)
                s1, _, _ = student_stage("http://localhost:8080", token, "app=1", a.quick, windows=3,
                                         measure=CFG["durations"]["app1_measure"])
                sh(sp + ["down", "-v"], cwd=run_dir, env=env)
            sh(cp + ["up", "-d"], cwd=cdir)
            wait_http("http://localhost:8081/health", 120)
            calib.append(calibrate("http://localhost:8081", "after", a.quick))
        finally:
            sh(cp + ["down", "-v"], cwd=cdir, check=False)
            sh(sp + ["down", "-v"], cwd=run_dir, env=env, check=False)
    Ts = [c["throughput"] for c in calib]
    res["calibration"] = {"before": Ts[0], "after": Ts[-1], "mean": statistics.mean(Ts),
                          "drift": abs(Ts[0] - Ts[-1]) / max(Ts), "noisy": abs(Ts[0] - Ts[-1]) / max(Ts) > 0.25}
    if res["calibration"]["noisy"]:
        log("WARNING: calibration changed by >25% during the run (machine was busy). Rerun with nothing else running.")
    res["throughput"] = {"app": 3 if not a.no_docker else None, "T": s3["throughput"], "error_rate": s3["error_rate"],
                         "read_p99_ms": s3["read_p99_ms"], "write_p99_ms": s3["write_p99_ms"], "per_second_ok": s3["per_second_ok"]}
    res["high_load"] = None if hl is None else {"target_rps": 1000, "connections": 1000, "achieved_rps": hl["throughput"], "error_rate": hl["error_rate"],
                        "p99_ms": hl["all_p99_ms"], "client_lag_events": hl["client_lag_events"]}
    if s1:
        res["scale_out"] = {"T3": s3["throughput"], "T1": statistics.median(s1["window_throughputs"]),
                            "windows_T1": s1["window_throughputs"], "error_rate_T1": s1["error_rate"]}
    res["derived"] = derive(res)
    res["log"] = os.path.relpath(os.path.splitext(out_path)[0] + ".log", repo)
    res["digest"] = digest(res)
    path = out_path
    json.dump(res, open(path, "w"), indent=1)
    log(f"wrote {path}")
    print_summary(res)


def print_summary(res):
    d = res["derived"]
    print("\n=== summary ===")
    print(f"mode: {res['mode']}   commit: {res['git']['commit']} dirty={res['git']['dirty']}")
    print(f"calibration T = {res['calibration']['mean']:.0f} req/s (drift {res['calibration']['drift']:.0%})")
    print(f"throughput T3 = {res['throughput']['T']:.0f} req/s  -> r = {d['r']:.3f}   error {res['throughput']['error_rate']:.2%}")
    if res.get("high_load"): print(f"high-load: {res['high_load']['achieved_rps']:.0f} rps, error {res['high_load']['error_rate']:.2%} (limit 1%)  {'OK' if d['highload_ok'] else 'FAIL'}")
    else: print("high-load: not run in this mode")
    if res.get("scale_out"): print(f"scale-out: T1 = {res['scale_out']['T1']:.0f}  rho = {d['rho']:.2f}")
    if res.get("label") in ("demo", "baseline"): print(f"label: {res['label']} (r only; not a graded result)")
    elif d["throughput_score"] is None: print("score: reference ratio not configured yet (or high-load failed); the TA computes the final score")
    else: print(f"indicative score: throughput {d['throughput_score']}/6, scale-out {d['scale_out_score']}/5")


def cmd_score(a):
    res = json.load(open(a.file))
    if digest(res) != res.get("digest"): print("WARNING: digest mismatch (file was edited)")
    res["derived"] = derive(res)
    print_summary(res)


def cmd_compare(a):
    thr = a.threshold
    s, t = json.load(open(a.student)), json.load(open(a.ta))
    ds, dt = derive(s), derive(t)
    rows = [("r (throughput ratio)", ds["r"], dt["r"]), ("rho (scale-out)", ds["rho"], dt["rho"])]
    bad = False
    for name, x, y in rows:
        if x is None or y is None: print(f"{name}: n/a"); continue
        diff = abs(x - y) / y
        flag = diff > thr
        bad |= flag
        print(f"{name}: student {x:.3f} vs TA {y:.3f}  diff {diff:.0%}  {f'>{thr:.0%} => follow-up' if flag else 'ok'}")
    print("digest valid (student):", digest(s) == s.get("digest"), "| mode:", s.get("mode"), "| commit:", s["git"]["commit"])
    sys.exit(1 if bad else 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("--project-dir", default=".")
    r.add_argument("--no-docker", action="store_true"); r.add_argument("--base-url", default="http://localhost:8080")
    r.add_argument("--calib-url", default="http://localhost:8081"); r.add_argument("--skip-scale-out", action="store_true")
    r.add_argument("--quick", action="store_true", help="30%% durations, for trying the tool (not for grading)")
    r.add_argument("--short", action="store_true", help="Demo mode: calibration + app=3 throughput only, about 3 minutes -> results/demo_loadtest.json (not graded)")
    r.add_argument("--tag", help="measure the code at this git tag in a temporary worktree (calibration + app=3 only), e.g. --tag baseline -> results/baseline_loadtest.json")
    r.add_argument("--out", help="output file (default depends on the mode)")
    r.set_defaults(f=cmd_run)
    s = sub.add_parser("score"); s.add_argument("file"); s.set_defaults(f=cmd_score)
    c = sub.add_parser("compare"); c.add_argument("student"); c.add_argument("ta"); c.add_argument("--threshold", type=float, default=0.15, help="relative difference that is flagged (0.15 for a full rerun, 0.35 for the Demo short run)")
    c.set_defaults(f=cmd_compare)
    a = ap.parse_args(); a.f(a)


if __name__ == "__main__":
    main()
