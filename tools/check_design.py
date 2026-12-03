#!/usr/bin/env python3
"""Check a student's fixed-format design report (docs/design.json). Stdlib only; the student copy is tools/check_design.py.
  python3 report_check.py REPO_DIR [--json] [--summary]
Exit code 0 = no errors, 1 = errors. Auto points (TA rubric 3.2): decisions <=2, guarantees <=1.5, evaluation <=1.5; ai_usage is required but not scored (the other half is scored by the TA at the Demo)."""
import json, os, re, subprocess, sys

TOPICS = ["timeline", "counter", "ordering", "partition", "cache", "fault"]
OPS = ["post", "reply", "like", "follow", "read_timeline", "read_post"]
CONS = ["strong", "read_your_writes", "eventual"]
LEVELS = ["app_instance", "data_node", "host", "az"]
TOL_NUM = 0.05


def git(repo, *args):
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=30)
        return r.returncode == 0, r.stdout.strip()
    except Exception:
        return None, ""


def find_key(o, keys):
    if isinstance(o, dict):
        for k in keys:
            if k in o and isinstance(o[k], (int, float)): return float(o[k])
        for v in o.values():
            x = find_key(v, keys)
            if x is not None: return x
    elif isinstance(o, list):
        for v in o:
            x = find_key(v, keys)
            if x is not None: return x
    return None


def test_exists(repo, ref):
    if not isinstance(ref, str) or "::" not in ref: return False
    f, name = ref.split("::", 1)
    p = os.path.normpath(os.path.join(repo, f))
    if not f.startswith("tests/") or not p.startswith(os.path.normpath(repo)) or not os.path.isfile(p): return False
    try: return name.strip() != "" and name.strip() in open(p, encoding="utf-8", errors="ignore").read()
    except Exception: return False


def s(x): return x.strip() if isinstance(x, str) else ""


def check(repo):
    err, warn = [], []
    res = {"errors": err, "warnings": warn, "auto": {"decisions": 0.0, "guarantees": 0.0, "evaluation": 0.0, "total": 0.0}, "facts": {}}
    path = os.path.join(repo, "docs", "design.json")
    if not os.path.isfile(path):
        err.append("docs/design.json not found"); return res
    try: d = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        err.append(f"design.json is not valid JSON: {e}"); return res
    in_git, _ = git(repo, "rev-parse", "--git-dir")

    # ---- decisions
    ok_topics = set()
    for i, x in enumerate(d.get("decisions") or []):
        tag = f"decisions[{i}]"
        if not isinstance(x, dict): err.append(f"{tag}: not an object"); continue
        t = s(x.get("topic")); probs = []
        if t not in TOPICS: probs.append(f"topic must be one of {TOPICS}")
        opts = x.get("options")
        if not (isinstance(opts, list) and len([o for o in opts if s(o)]) >= 2): probs.append("options needs >= 2 non-empty entries")
        elif s(x.get("chosen")) not in [s(o) for o in opts]: probs.append("chosen must equal one of options")
        if not s(x.get("tradeoff")): probs.append("tradeoff is empty")
        elif len(x["tradeoff"]) > 200: warn.append(f"{tag}: tradeoff longer than 200 chars")
        if not test_exists(repo, x.get("test")): probs.append(f"test {x.get('test')!r} not found in tests/ (format tests/file::name)")
        f = x.get("failure") if isinstance(x.get("failure"), dict) else {}
        for k in ("symptom", "root_cause"):
            if not s(f.get(k)): probs.append(f"failure.{k} is empty")
        sha = s(f.get("fix_commit"))
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha): probs.append("failure.fix_commit must be a commit SHA")
        elif in_git:
            ok, _ = git(repo, "cat-file", "-e", sha + "^{commit}")
            if not ok: probs.append(f"fix_commit {sha} not in repo history")
        elif in_git is None: pass
        if probs:
            err.append(f"{tag} ({t or '?'}): " + "; ".join(probs))
        elif t in TOPICS: ok_topics.add(t)
    for t in TOPICS:
        if t not in ok_topics: err.append(f"topic '{t}': no fully valid decision")
    res["auto"]["decisions"] = round(2.0 * len(ok_topics) / len(TOPICS), 2)
    res["facts"]["topics_ok"] = sorted(ok_topics)

    # ---- guarantees
    g = {x.get("operation"): x for x in (d.get("guarantees") or []) if isinstance(x, dict)}
    ok_ops = 0
    for op in OPS:
        x = g.get(op)
        if not x: err.append(f"guarantees: operation '{op}' missing"); continue
        probs = []
        if x.get("consistency") not in CONS: probs.append(f"consistency must be one of {CONS}")
        if x.get("consistency") == "eventual" and not (isinstance(x.get("max_staleness_s"), (int, float)) and x["max_staleness_s"] > 0): probs.append("eventual needs max_staleness_s > 0")
        if not s(x.get("mechanism")): probs.append("mechanism is empty")
        if not test_exists(repo, x.get("verified_by")): probs.append(f"verified_by {x.get('verified_by')!r} not found in tests/")
        if probs: err.append(f"guarantees[{op}]: " + "; ".join(probs))
        else: ok_ops += 1
    fs = d.get("fault_scope")
    claims = []
    if not (isinstance(fs, dict) and all(isinstance(fs.get(k), bool) for k in LEVELS)):
        err.append(f"fault_scope must have boolean {LEVELS}")
    else:
        claims = [k for k in ("host", "az") if fs.get(k)]
        if claims: err.append(f"fault_scope claims {claims}: a single-host compose cannot claim this (handout 7.1)")
    res["auto"]["guarantees"] = round(max(0.0, 1.5 * ok_ops / len(OPS) - (0.5 if claims else 0.0)), 2)
    res["facts"]["fault_scope"] = fs

    # ---- evaluation
    ev = d.get("evaluation") if isinstance(d.get("evaluation"), dict) else {}
    if not ev: err.append("evaluation missing")
    checks = 0
    for key, tag in (("baseline_tag", "baseline"), ("final_tag", "final")):
        if ev.get(key) != tag: err.append(f"evaluation.{key} must be '{tag}'")
        elif in_git:
            ok, _ = git(repo, "rev-parse", "--verify", "-q", f"refs/tags/{tag}")
            if ok: checks += 1
            else: err.append(f"git tag '{tag}' not found")
        else: checks += 1
    for k in ("bottleneck", "improvement", "guarantee_impact"):
        if not s(ev.get(k)): err.append(f"evaluation.{k} is empty")
    nums = {}
    for side in ("before", "after"):
        o = ev.get(side) if isinstance(ev.get(side), dict) else {}
        ok = all(isinstance(o.get(k), (int, float)) and o[k] >= 0 for k in ("throughput_r", "read_p99_ms", "cost_usd_month"))
        if not ok: err.append(f"evaluation.{side} needs numeric throughput_r, read_p99_ms, cost_usd_month")
        nums[side] = o.get("throughput_r") if ok else None
    if nums["before"] and nums["after"]:
        checks += 1
        ratio = nums["after"] / nums["before"]; res["facts"]["improvement_ratio"] = round(ratio, 3)
        if ratio < 1: warn.append(f"after/before = {ratio:.2f} < 1: the 'improvement' made throughput worse")
        if ratio > 10: warn.append(f"after/before = {ratio:.1f} is unusually large; TA will look at baseline fairness")
    for side, fn in (("after", "loadtest.json"), ("before", "baseline_loadtest.json")):
        p = os.path.join(repo, "results", fn)
        if not os.path.isfile(p): err.append(f"results/{fn} missing"); continue
        try:
            lj = json.load(open(p, encoding="utf-8"))
            v = (lj.get("derived") or {}).get("r") if isinstance(lj, dict) else None
            if v is None: v = find_key(lj, ["throughput_r", "r"])
        except Exception: v = None
        if v is None: warn.append(f"cannot read throughput r from results/{fn}"); continue
        if not nums[side]: continue
        if abs(nums[side] - v) <= TOL_NUM * max(v, 1e-9): checks += 1
        else: err.append(f"evaluation.{side}.throughput_r={nums[side]} differs from results/{fn} ({v:g}) by more than 5%")
    res["auto"]["evaluation"] = round(1.5 * min(checks, 5) / 5, 2)
    # ---- ai_usage (required, not scored): which AI tools were used and for what; write "未使用" if none
    ai = d.get("ai_usage")
    if not (isinstance(ai, str) and ai.strip()): err.append("ai_usage is required (which AI tools you used and for what; write 未使用 if none)")
    elif ai.strip().startswith("用了哪些 AI 工具、各用在哪裡"): err.append("ai_usage still contains the template hint; replace it with your own description (or 未使用)")
    elif len(ai) > 600: warn.append("ai_usage is longer than 600 characters")
    res["auto"]["total"] = round(sum(res["auto"][k] for k in ("decisions", "guarantees", "evaluation")), 2)
    return res


def summary(res, name=""):
    a = res["auto"]
    L = [f"# 設計報告檢查摘要 {name}".rstrip(), f"自動分數：決策表 {a['decisions']}/2　guarantee 表 {a['guarantees']}/1.5　架構評估 {a['evaluation']}/1.5　合計 {a['total']}/5",
         "事實：" + json.dumps(res["facts"], ensure_ascii=False)]
    if res["errors"]: L += ["", "## 問題"] + [f"- {e}" for e in res["errors"]]
    if res["warnings"]: L += ["", "## 提醒"] + [f"- {w}" for w in res["warnings"]]
    if not (res["errors"] or res["warnings"]): L += ["", "無問題。"]
    return "\n".join(L)


if __name__ == "__main__":
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    if len(args) != 1: print(__doc__); sys.exit(2)
    r = check(args[0])
    print(json.dumps(r, ensure_ascii=False, indent=1) if "--json" in sys.argv else summary(r))
    sys.exit(1 if r["errors"] else 0)
