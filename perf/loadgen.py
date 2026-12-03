"""Load generator for the Mini Social perf tool (closed-loop and open-loop, multi-process, aiohttp)."""
import asyncio
import json
import multiprocessing as mp
import os
import random
import time
import uuid

import aiohttp

# workload w1: operation mix (percent). Same mix for every student and for the TA.
MIX = [("post", 20), ("reply", 10), ("like", 8), ("unlike", 2), ("follow", 2), ("timeline", 50), ("postpage", 8)]
READ_OPS = {"timeline", "postpage"}
EXPECT = {"post": 201, "reply": 201, "like": 204, "unlike": 204, "follow": 204, "timeline": 200, "postpage": 200}
# high-load stage: read-heavy mix (the 1,000 rps check is about whether the system stays up under a high request rate, not about write capacity)
HL_MIX = [("post", 5), ("reply", 3), ("like", 3), ("follow", 1), ("timeline", 70), ("postpage", 18)]
CALIB_MIX = [("incr", 70), ("get", 30)]


# ---------------------------------------------------------------- seeding
async def _seed(base, token, n_users, posts_per_user, follows_per_user, seed=1):
    rnd = random.Random(seed)
    users = [f"pu{i}" for i in range(n_users)]
    conn = aiohttp.TCPConnector(limit=64)
    async with aiohttp.ClientSession(base, connector=conn, timeout=aiohttp.ClientTimeout(total=30)) as s:
        async def call(method, path, user=None, body=None, admin=False, tries=10):
            h = {}
            if user: h["X-User-Id"] = user
            if admin: h["X-Admin-Token"] = token
            for i in range(tries):
                try:
                    async with s.request(method, path, headers={**h, **({"Content-Type": "application/json"} if body is not None else {})}, data=None if body is None else json.dumps(body)) as r:
                        txt = await r.text()
                        if r.status == 503:
                            await asyncio.sleep(0.5); continue
                        return r.status, txt
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    await asyncio.sleep(0.5)
            raise RuntimeError(f"seeding failed: {method} {path}")
        st, txt = await call("POST", "/admin/reset", admin=True, tries=60)   # up to ~30 s: a system may answer /health before it accepts writes
        if st != 200: raise RuntimeError(f"/admin/reset -> {st} {txt[:100]}")
        st, txt = await call("POST", "/admin/users:bulk", body={"user_ids": users}, admin=True)
        if st != 200: raise RuntimeError(f"/admin/users:bulk -> {st} {txt[:100]}")
        sem = asyncio.Semaphore(32)
        post_ids = []

        async def mk_post(u, i):
            async with sem:
                st, txt = await call("POST", f"/users/{u}/posts", u, {"request_id": uuid.uuid4().hex, "text": f"seed {u} {i}"})
                if st != 201: raise RuntimeError(f"seed post -> {st}")
                post_ids.append(json.loads(txt)["post_id"])

        async def mk_follow(u, v):
            async with sem:
                st, _ = await call("PUT", f"/users/{u}/following/{v}", u)
                if st != 204: raise RuntimeError(f"seed follow -> {st}")
        await asyncio.gather(*[mk_post(u, i) for u in users for i in range(posts_per_user)])
        await asyncio.gather(*[mk_follow(u, v) for u in users
                               for v in rnd.sample([x for x in users if x != u], follows_per_user)])
    return users, post_ids


def seed(base, token, n_users=300, posts_per_user=5, follows_per_user=15):
    return asyncio.run(_seed(base, token, n_users, posts_per_user, follows_per_user))


# ---------------------------------------------------------------- workers
def _pick(rnd, mix):
    return rnd.choices([m[0] for m in mix], [m[1] for m in mix])[0]


async def _student_op(s, rnd, op, users, pool):
    u = rnd.choice(users)
    h = {"X-User-Id": u}
    if op in ("reply", "like", "unlike", "postpage") and not pool:
        op = "timeline"
    if op == "post":
        path, m, body = f"/users/{u}/posts", "POST", {"request_id": uuid.uuid4().hex, "text": "load " + uuid.uuid4().hex[:8]}
    elif op == "reply":
        path, m, body = f"/posts/{rnd.choice(pool)}/replies", "POST", {"request_id": uuid.uuid4().hex, "text": "re", "parent_reply_id": None}
    elif op == "like":
        path, m, body = f"/posts/{rnd.choice(pool)}/likes/{u}", "PUT", None
    elif op == "unlike":
        path, m, body = f"/posts/{rnd.choice(pool)}/likes/{u}", "DELETE", None
    elif op == "follow":
        v = rnd.choice(users)
        while v == u: v = rnd.choice(users)
        path, m, body = f"/users/{u}/following/{v}", "PUT", None
    elif op == "timeline":
        path, m, body = f"/users/{u}/timeline?limit=20", "GET", None
    else:
        path, m, body = f"/posts/{rnd.choice(pool)}", "GET", None
    async with s.request(m, path, headers={**h, **({"Content-Type": "application/json"} if body is not None else {})}, data=None if body is None else json.dumps(body)) as r:
        data = await r.read()
        status = r.status
    if op == "post" and status == 201 and len(pool) < 5000:
        try: pool.append(json.loads(data)["post_id"])
        except Exception: pass
    return op, status == EXPECT[op], status


async def _calib_op(s, rnd, op, users, pool):
    k = rnd.randrange(100)
    if op == "incr":
        async with s.post(f"/count/{k}") as r:
            await r.read(); return "incr", r.status == 200, r.status
    async with s.get(f"/count/{k}") as r:
        await r.read(); return "get", r.status == 200, r.status


async def _run(cfg):
    rnd = random.Random(cfg["seed"])
    users, pool = cfg["users"], list(cfg["pool"])
    mix, opfn = (CALIB_MIX, _calib_op) if cfg["kind"] == "calib" else ((HL_MIX if cfg.get("mix") == "highload" else MIX), _student_op)
    t0, total = cfg["t0"], cfg["total"]
    deadline = t0 + total
    recs = []   # (t_end_rel, latency, op, ok)
    lag = [0]
    conn = aiohttp.TCPConnector(limit=cfg["conns"], force_close=False)
    async with aiohttp.ClientSession(cfg["base"], connector=conn,
                                     timeout=aiohttp.ClientTimeout(total=cfg["timeout"])) as s:
        async def one(op, started):
            try:
                op, ok, tag = await opfn(s, rnd, op, users, pool)
            except Exception as e:
                ok, tag = False, type(e).__name__
            now = time.time()
            recs.append((now - t0, now - started, op, ok, tag))

        while time.time() < t0:
            await asyncio.sleep(0.01)
        if cfg["mode"] == "closed":
            async def worker():
                while time.time() < deadline:
                    await one(_pick(rnd, mix), time.time())
            await asyncio.gather(*[worker() for _ in range(cfg["workers"])])
        else:
            interval = 1.0 / cfg["rate"]
            tasks, i = set(), 0
            while True:
                target = t0 + i * interval
                if target >= deadline: break
                d = target - time.time()
                if d > 0: await asyncio.sleep(d)
                elif -d > 1.0: lag[0] += 1
                t = asyncio.create_task(one(_pick(rnd, mix), target)); tasks.add(t); t.add_done_callback(tasks.discard)
                i += 1
            if tasks:
                await asyncio.wait(tasks, timeout=cfg["timeout"] + 1)
    return {"recs": recs, "lag": lag[0]}


def _proc(q, cfg):
    try:
        q.put(asyncio.run(_run(cfg)))
    except Exception as e:  # report failure instead of hanging the parent
        q.put({"recs": [], "lag": 0, "error": repr(e)})


# ---------------------------------------------------------------- driver
def pct(vals, p):
    if not vals: return None
    v = sorted(vals)
    return v[min(len(v) - 1, int(len(v) * p))]


def run_stage(kind, mode, base, users, pool, total, warmup, concurrency=300, rate=1000, conns=None,
              procs=None, timeout=5.0, windows=None, seed=7, mix=None):
    """Run one stage, return summary over [warmup, total).  kind: 'student' | 'calib'.
    mode 'closed': `concurrency` workers; mode 'open': `rate` req/s with at most `conns` connections."""
    procs = procs or max(1, min(4, os.cpu_count() or 1))
    conns = conns or concurrency
    t0 = time.time() + 1.5
    q = mp.Queue()
    ps = []
    for i in range(procs):
        cfg = dict(kind=kind, mode=mode, base=base, users=users, pool=pool, total=total, t0=t0, seed=seed * 100 + i,
                   workers=max(1, concurrency // procs), rate=rate / procs, conns=max(1, conns // procs), timeout=timeout, mix=mix)
        p = mp.Process(target=_proc, args=(q, cfg)); p.start(); ps.append(p)
    outs = [q.get() for _ in ps]
    for p in ps: p.join()
    errs = [o["error"] for o in outs if o.get("error")]
    if errs: raise RuntimeError("load generator process failed: " + errs[0])
    recs = [r for o in outs for r in o["recs"]]
    n_sec = int(total) + 1
    ok_s, err_s = [0] * n_sec, [0] * n_sec
    for t, lat, op, ok, tag in recs:
        i = int(t)
        if 0 <= i < n_sec:
            (ok_s if ok else err_s)[i] += 1
    meas = int(total - warmup)
    w0 = int(warmup)
    ok_w, err_w = sum(ok_s[w0:w0 + meas]), sum(err_s[w0:w0 + meas])
    rd = [lat for t, lat, op, ok, tag in recs if warmup <= t < total and ok and op in READ_OPS]
    wr = [lat for t, lat, op, ok, tag in recs if warmup <= t < total and ok and op not in READ_OPS]
    out = {
        "mode": mode, "warmup_s": warmup, "measure_s": meas, "throughput": ok_w / meas,
        "error_rate": err_w / max(1, ok_w + err_w), "ok": ok_w, "errors": err_w,
        "read_p99_ms": None if not rd else pct(rd, 0.99) * 1000, "write_p99_ms": None if not wr else pct(wr, 0.99) * 1000,
        "all_p99_ms": None if not (rd + wr) else pct(rd + wr, 0.99) * 1000,
        "error_tags": {str(k): v for k, v in __import__("collections").Counter(
            tag for t, lat, op, ok, tag in recs if not ok and warmup <= t < total).items()},
        "client_lag_events": sum(o["lag"] for o in outs), "per_second_ok": ok_s[w0:w0 + meas],
        "per_second_err": err_s[w0:w0 + meas],
    }
    if windows:
        k = meas // windows
        out["window_throughputs"] = [sum(ok_s[w0 + j * k:w0 + (j + 1) * k]) / k for j in range(windows)]
    return out
