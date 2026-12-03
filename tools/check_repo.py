#!/usr/bin/env python3
"""check_repo: static checks for a Mini Social submission (students run it; TA runs it at pre-check and grading).

Usage:  python tools/check_repo.py [repo_dir] [--scale-app N] [--docker] [--strict]
  --scale-app N  number of `app` replicas assumed for the resource budget (default 3, what the grader uses)
  --docker       also run `docker compose config -q` and check that each image has linux/amd64 + linux/arm64
                 (needs docker and network; skipped silently if docker is missing)
  --strict       treat WARN as FAIL
Output: PASS / WARN / FAIL lines, last line is JSON. Exit 0 = no FAIL.
Requires: python3, PyYAML (pip install pyyaml).
"""
import json, os, re, subprocess, sys
import yaml

MAX_CPUS, MAX_MEM_MB = 6.0, 4096.0
ROLES = {"app", "worker", "data", "other"}
res = {"pass": 0, "warn": 0, "fail": 0}


def say(kind, msg):
    res[kind.lower()] += 1
    print(f"{kind} {msg}")


def ok(c, msg, hint="", level="FAIL"):
    say("PASS" if c else level, msg + ("" if c or not hint else f"  -- {hint}"))
    return c


def labels(svc):
    l = svc.get("labels") or {}
    if isinstance(l, list):
        l = dict(x.split("=", 1) if "=" in x else (x, "") for x in l)
    return {str(k): str(v) for k, v in l.items()}


def env_map(svc):
    e = svc.get("environment") or {}
    if isinstance(e, list):
        return dict(x.split("=", 1) if "=" in x else (x, None) for x in e)
    return e


def parse_cpus(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_mem_mb(v):
    if v is None:
        return None
    m = re.fullmatch(r"\s*([\d.]+)\s*([kKmMgG]?)[bB]?\s*", str(v))
    if not m:
        return None
    n, u = float(m.group(1)), m.group(2).lower()
    return n * {"": 1 / 1048576, "k": 1 / 1024, "m": 1, "g": 1024}[u]


def port_published(p):
    """return (host_port or None, container_port) for short/long syntax"""
    if isinstance(p, dict):
        return (str(p.get("published")) if p.get("published") else None), str(p.get("target"))
    parts = str(p).split("/")[0].split(":")
    if len(parts) == 1:
        return None, parts[0]
    return parts[-2], parts[-1]


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = sys.argv[1:]
    root = args[0] if args else "."
    scale = 3
    if "--scale-app" in flags:
        scale = int(flags[flags.index("--scale-app") + 1])
        args = [a for a in args if a != str(scale)] or args
        root = args[0] if args else "."
    path = next((os.path.join(root, n) for n in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
                 if os.path.exists(os.path.join(root, n))), None)
    if not ok(path is not None, "compose file exists (docker-compose.yml at repo root)"):
        return finish(flags)
    try:
        doc = yaml.safe_load(open(path))
    except Exception as e:
        ok(False, "compose file parses as YAML", str(e))
        return finish(flags)
    ok(True, "compose file parses as YAML")
    svcs = (doc or {}).get("services") or {}
    ok(bool(svcs), "has services")
    top_vols = set((doc.get("volumes") or {}).keys())

    # ---- app
    app = svcs.get("app")
    if ok(app is not None, "service named `app` exists (grader uses --scale app=N)"):
        ok("build" in app or "image" in app, "app has build or image")
        ok("container_name" not in app, "app has no container_name", "container_name blocks --scale")
        ok(not app.get("ports"), "app publishes no host ports", "only `entry` may publish; use expose")
        ok(labels(app).get("role") == "app", "app has label role=app")
        tok = env_map(app).get("ADMIN_TOKEN", "<missing>")
        ok(tok != "<missing>" or "env_file" in app, "app receives ADMIN_TOKEN")
        ok(tok in ("<missing>", None) or re.fullmatch(r"\$\{?ADMIN_TOKEN\}?", str(tok)) is not None or tok is None,
           "ADMIN_TOKEN is passed through, not hard-coded", "use ADMIN_TOKEN: ${ADMIN_TOKEN}")

    # ---- entry
    entries = [n for n, s in svcs.items() if labels(s).get("entry") == "true"]
    if ok(len(entries) == 1, "exactly one service has label entry=true", f"found {entries}"):
        pp = [port_published(p) for p in (svcs[entries[0]].get("ports") or [])]
        ok(any(h == "8080" for h, _ in pp), "entry publishes host port 8080", f"ports: {pp}")

    # ---- host ports / dangerous options
    for n, s in svcs.items():
        if n in entries:
            continue
        ok(not s.get("ports"), f"{n}: no host ports", "only entry may publish ports; use expose/internal network")
    for n, s in svcs.items():
        ok(not s.get("privileged"), f"{n}: not privileged")
        ok(s.get("network_mode") != "host", f"{n}: not network_mode host")
        vols = [str(v.get("source", "") if isinstance(v, dict) else v) for v in (s.get("volumes") or [])]
        ok(not any("docker.sock" in v for v in vols), f"{n}: does not mount docker.sock")
        ok(s.get("pid") != "host" and not s.get("cap_add"), f"{n}: no pid=host / cap_add")

    # ---- roles
    bad = [n for n, s in svcs.items() if labels(s).get("role") not in ROLES]
    ok(not bad, "every service has role label in {app,worker,data,other}", f"missing/invalid: {bad}")
    data = [n for n, s in svcs.items() if labels(s).get("role") == "data"]
    ok(len(data) >= 3, "at least 3 services with role=data", f"found {len(data)}")

    # ---- volumes: data must use named volumes
    for n in data:
        vs = svcs[n].get("volumes") or []
        named = []
        for v in vs:
            src = v.get("source") if isinstance(v, dict) else str(v).split(":")[0]
            if src and not src.startswith((".", "/", "~")):
                named.append(src)
        ok(bool(named), f"{n}: uses a named volume for its data", "bind mounts / no volume lose data or break fault tests", "WARN")
        ok(all(v in top_vols for v in named), f"{n}: named volumes declared in top-level `volumes:`")

    # ---- resource budget
    tc = tm = 0.0
    complete = True
    for n, s in svcs.items():
        lim = ((s.get("deploy") or {}).get("resources") or {}).get("limits") or {}
        c, m = parse_cpus(lim.get("cpus")), parse_mem_mb(lim.get("memory"))
        if c is None or m is None:
            complete = False
            ok(False, f"{n}: deploy.resources.limits has cpus and memory", "required for every service")
            continue
        reps = scale if n == "app" else int((s.get("deploy") or {}).get("replicas", 1) or 1)
        tc += c * reps
        tm += m * reps
    if complete:
        ok(True, "every service has cpu and memory limits")
    ok(tc <= MAX_CPUS + 1e-9, f"total cpu limit {tc:.2f} <= {MAX_CPUS} (app x{scale})")
    ok(tm <= MAX_MEM_MB + 1e-9, f"total memory limit {tm:.0f} MB <= {MAX_MEM_MB:.0f} (app x{scale})")

    # ---- restart policy (G5)
    for n, s in svcs.items():
        ok(s.get("restart") in ("unless-stopped", "always", "on-failure"), f"{n}: has restart policy",
           "restarts a container that crashes on its own (the grader restarts the containers it kills)", "WARN")

    # ---- repo layout
    ok(os.path.isdir(os.path.join(root, ".git")), "repo is a git repository", "submission records commit SHAs")
    ex = lambda *p: os.path.exists(os.path.join(root, *p))
    ok(ex("docs", "design.pdf"), "docs/design.pdf present", "graded design report (handout 7.1); required at code freeze", "WARN")
    ok(ex("docs", "design.json"), "docs/design.json present", "fixed-format design report (handout v9 7.1); check it with tools/check_design.py", "WARN")
    ok(ex("docs", "ai_log.md"), "docs/ai_log.md present", "AI collaboration log (handout 7.1 item 6)", "WARN")
    ok(ex("results", "baseline_loadtest.json"), "results/baseline_loadtest.json present", "perf tool run on the baseline tag (handout v9 9); required at code freeze", "WARN")
    ok(ex("tests", "Dockerfile"), "tests/Dockerfile present", "your tests run as a container (handout 7.2)", "WARN")
    mk = open(os.path.join(root, "Makefile")).read() if ex("Makefile") else ""
    ok(all(re.search(rf"^{t}\s*:", mk, re.M) for t in ("up", "down", "chaos")), "Makefile has up / down / chaos targets", "handout 9", "WARN")
    ok(ex("results", "loadtest.json"), "results/loadtest.json present", "produced by the perf tool (from 12/1); required at code freeze", "WARN")
    ok(not ex("SUBMISSION.txt"), "SUBMISSION.txt is not committed", "upload it to NTU COOL instead (a commit cannot contain its own SHA; handout 9)", "WARN")
    ok(not any(ex(n) for n in ("docker-compose.override.yml", "docker-compose.override.yaml", "compose.override.yml", "compose.override.yaml")),
       "no compose override file", "docker compose merges it automatically, also on the grading machine; use --docker to check the merged result", "WARN")
    ok(not os.path.exists(os.path.join(root, ".env")), ".env is not committed", "do not ship secrets; ADMIN_TOKEN is injected", "WARN")
    big = []
    for d, ds, fs in os.walk(root):
        ds[:] = [x for x in ds if x not in (".git", "node_modules", "__pycache__", ".venv")]
        for f in fs:
            p = os.path.join(d, f)
            if os.path.getsize(p) > 20 * 1024 * 1024:
                big.append(p)
    ok(not big, "no file larger than 20 MB", str(big[:3]), "WARN")

    # ---- optional docker checks
    if "--docker" in flags:
        try:
            r = subprocess.run(["docker", "compose", "-f", path, "config", "-q"], capture_output=True, text=True,
                               env={**os.environ, "ADMIN_TOKEN": os.environ.get("ADMIN_TOKEN", "x")})
            ok(r.returncode == 0, "docker compose config is valid", r.stderr.strip()[:200])
            for msg in host_access_findings(root):   # same rules as the grader's safety gate (merged config incl. override files)
                ok(False, "safety: " + msg, "the grader refuses to start a stack that can reach the host")
            for n, s in svcs.items():
                img = s.get("image")
                if not img or "build" in s:
                    continue
                r = subprocess.run(["docker", "buildx", "imagetools", "inspect", img], capture_output=True, text=True, timeout=60)
                plat = r.stdout
                good = r.returncode == 0 and "linux/amd64" in plat and "linux/arm64" in plat
                ok(good, f"{n}: image {img} is multi-arch (amd64 + arm64)", (r.stderr.strip() or "missing platform")[:120])
        except FileNotFoundError:
            say("WARN", "docker not found; skipped --docker checks")
    return finish(flags)


def host_access_findings(repo):
    """Same rules as the grader's safety gate, on the merged config (`docker compose config`, incl. override files)."""
    root = os.path.realpath(repo)
    inside = lambda p: os.path.commonpath([os.path.realpath(str(p)), root]) == root
    r = subprocess.run(["docker", "compose", "config", "--no-env-resolution", "--format", "json"], cwd=repo, capture_output=True, text=True,
                       env={**os.environ, "ADMIN_TOKEN": os.environ.get("ADMIN_TOKEN", "x")}, timeout=120)
    if r.returncode: return ["cannot resolve compose config: " + r.stderr.strip()[:150]]
    out = []
    for n, s in (json.loads(r.stdout).get("services") or {}).items():
        if s.get("privileged"): out.append(f"{n}: privileged")
        for k in ("network_mode", "pid", "ipc", "uts", "userns_mode", "cgroup"):
            if str(s.get(k, "")).lower() == "host": out.append(f"{n}: {k}: host")
        for k in ("cap_add", "devices", "device_cgroup_rules", "cgroup_parent"):
            if s.get(k): out.append(f"{n}: {k}")
        for so in s.get("security_opt") or []:
            if any(x in str(so).lower() for x in ("unconfined", "label:disable", "label=disable", "systempaths")): out.append(f"{n}: security_opt {so}")
        for v in s.get("volumes") or []:
            src = str(v.get("source", ""))
            if "docker.sock" in src or "docker.sock" in str(v.get("target", "")): out.append(f"{n}: mounts docker.sock")
            elif v.get("type") == "bind" and not inside(src): out.append(f"{n}: bind mount from outside the repo: {src}")
        for ef in s.get("env_file") or []:
            p = ef.get("path") if isinstance(ef, dict) else ef
            if p and not inside(p): out.append(f"{n}: env_file outside the repo: {p}")
        b = s.get("build") if isinstance(s.get("build"), dict) else {}
        if b and "://" not in str(b.get("context", ".")) and not inside(b.get("context", ".")): out.append(f"{n}: build context outside the repo")
        for k in ("ssh", "secrets", "privileged", "entitlements"):
            if b.get(k): out.append(f"{n}: build.{k}")
        if str(b.get("network", "")).lower() == "host": out.append(f"{n}: build.network host")
    return out


def finish(flags):
    print(json.dumps(res))
    bad = res["fail"] + (res["warn"] if "--strict" in flags else 0)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
