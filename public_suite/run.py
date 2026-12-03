#!/usr/bin/env python3
"""Mini Social public suite (students may run it locally).
Usage: BASE_URL=http://localhost:8080 ADMIN_TOKEN=xxx python run.py
Last stdout line is a JSON summary. Exit code 0 = all passed.
This is a small subset of the hidden grader: S1 API specification smoke test, and light G1-G4 checks."""
import json, os, sys, time, uuid, base64
from concurrent.futures import ThreadPoolExecutor
import httpx

BASE = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
TOKEN = os.environ.get("ADMIN_TOKEN", "")
RUN = uuid.uuid4().hex[:6]
C = httpx.Client(base_url=BASE, timeout=20, limits=httpx.Limits(max_connections=64))
results = {}   # group -> [passed, failed]
cur = ["S1"]


def check(name, cond, detail=""):
    r = results.setdefault(cur[0], [0, 0])
    r[0 if cond else 1] += 1
    print(("PASS " if cond else "FAIL ") + f"[{cur[0]}] {name}" + ("" if cond else f"  -- {detail}"))
    return cond


def call(method, path, user=None, body=None, admin=False, retry=True, **kw):
    hdr = {}
    if user is not None: hdr["X-User-Id"] = user
    if admin: hdr["X-Admin-Token"] = TOKEN
    for i in range(8 if retry else 1):
        try:
            r = C.request(method, path, headers={**hdr, **({"Content-Type": "application/json"} if body is not None else {})}, content=None if body is None else (body if isinstance(body, str) else json.dumps(body)), **kw)
            if r.status_code == 503 and retry:
                time.sleep(0.5); continue
            return r
        except httpx.HTTPError:
            if not retry: raise
            time.sleep(0.5)
    raise RuntimeError("service unavailable")


def code(r):
    try: return r.json().get("code")
    except Exception: return None


def U(n): return f"u{RUN}_{n}"
def rid(): return uuid.uuid4().hex


def mkusers(*names):
    r = call("POST", "/admin/users:bulk", body={"user_ids": list(names)}, admin=True)
    assert r.status_code == 200, r.text


def post(u, text="hello", request_id=None):
    return call("POST", f"/users/{u}/posts", u, {"request_id": request_id or rid(), "text": text})


def timeline_all(u, limit=20, maxpages=1000):
    items, cur_ = [], None
    for _ in range(maxpages):
        q = {"limit": limit}
        if cur_: q["cursor"] = cur_
        r = call("GET", f"/users/{u}/timeline", u, params=q)
        assert r.status_code == 200, r.text
        j = r.json(); items += j["items"]; cur_ = j["next_cursor"]
        if not cur_: break
    return items


def key(i): return i.get("post_id") if i["type"] == "post" and "reply_id" not in i else i.get("reply_id")


def s1():
    cur[0] = "S1"
    r = call("GET", "/health"); check("health 200", r.status_code == 200 and r.json() == {"status": "ok"})
    a, b, c = U("a"), U("b"), U("c")
    check("admin without token 403", call("POST", "/admin/users:bulk", body={"user_ids": [a]}).status_code == 403)
    mkusers(a, b, c); mkusers(a)  # idempotent
    r = post(a, "hi"); j = r.json()
    check("create post 201 + fields", r.status_code == 201 and set(j) >= {"post_id", "author", "author_seq"} and j["author"] == a, r.text)
    rq = rid(); r1 = post(a, "same", rq); r2 = post(a, "same", rq)
    check("same request_id replays same response", r1.status_code == 201 and r1.json() == r2.json())
    check("same request_id different text 409 CONFLICT", (x := post(a, "other", rq)).status_code == 409 and code(x) == "CONFLICT")
    check("empty text 400", post(a, "").status_code == 400)
    check("281 chars 400", post(a, "x" * 281).status_code == 400)
    check("280 code points ok (emoji)", post(a, "😀" * 280).status_code == 201)
    check("missing request_id 400", call("POST", f"/users/{a}/posts", a, {"text": "x"}).status_code == 400)
    check("malformed json 400", call("POST", f"/users/{a}/posts", a, "{oops").status_code == 400)
    check("header mismatch 403", call("POST", f"/users/{a}/posts", b, {"request_id": rid(), "text": "x"}).status_code == 403)
    check("bad body + wrong user => 400 first", call("POST", f"/users/{a}/posts", b, {"text": ""}).status_code == 400)
    check("unknown user 404", call("POST", f"/users/nobody{RUN}/posts", f"nobody{RUN}", {"request_id": rid(), "text": "x"}).status_code == 404)
    p = post(a, "root").json()["post_id"]
    rr = call("POST", f"/posts/{p}/replies", b, {"request_id": rid(), "text": "r1", "parent_reply_id": None})
    check("reply 201 fields", rr.status_code == 201 and set(rr.json()) >= {"reply_id", "post_id", "author", "author_seq"}, rr.text)
    c1 = rr.json()["reply_id"]
    r2_ = call("POST", f"/posts/{p}/replies", c, {"request_id": rid(), "text": "r2", "parent_reply_id": c1})
    check("reply to reply 201", r2_.status_code == 201)
    check("unknown parent 404", call("POST", f"/posts/{p}/replies", c, {"request_id": rid(), "text": "x", "parent_reply_id": "c999999999"}).status_code == 404)
    p2 = post(a, "other post").json()["post_id"]
    check("parent from another post 404", call("POST", f"/posts/{p2}/replies", c, {"request_id": rid(), "text": "x", "parent_reply_id": c1}).status_code == 404)
    check("reply to unknown post 404", call("POST", "/posts/p999999999/replies", c, {"request_id": rid(), "text": "x", "parent_reply_id": None}).status_code == 404)
    # follow
    check("follow 204", call("PUT", f"/users/{b}/following/{a}", b).status_code == 204)
    check("follow again 204", call("PUT", f"/users/{b}/following/{a}", b).status_code == 204)
    check("follow self 400", call("PUT", f"/users/{b}/following/{b}", b).status_code == 400)
    check("follow unknown 404", call("PUT", f"/users/{b}/following/zz{RUN}", b).status_code == 404)
    check("follow other's behalf 403", call("PUT", f"/users/{b}/following/{a}", a).status_code == 403)
    check("unfollow 204 (not following also 204)", call("DELETE", f"/users/{b}/following/{c}", b).status_code == 204)
    # likes
    check("like 204", call("PUT", f"/posts/{p}/likes/{b}", b).status_code == 204)
    check("like again 204", call("PUT", f"/posts/{p}/likes/{b}", b).status_code == 204)
    check("like unknown post 404", call("PUT", f"/posts/p999999999/likes/{b}", b).status_code == 404)
    check("unlike never-liked 204", call("DELETE", f"/posts/{p}/likes/{c}", c).status_code == 204)
    pg = call("GET", f"/posts/{p}", b).json()
    check("post page counters", pg["like_count"] == 1 and pg["liked_by_me"] is True and pg["reply_count"] == 2, str(pg))
    ids = [x["reply_id"] for x in pg["replies"]]
    check("post page parent before child", ids.index(c1) < ids.index(r2_.json()["reply_id"]))
    check("liked_by_me depends on caller", call("GET", f"/posts/{p}", c).json()["liked_by_me"] is False)
    check("unknown post page 404", call("GET", "/posts/p999999999", b).status_code == 404)
    # timeline errors
    for q, name in [({"limit": 0}, "limit=0"), ({"limit": 101}, "limit=101"), ({"limit": "x"}, "limit=x"), ({"cursor": "garbage!!"}, "bad cursor")]:
        check(f"timeline {name} 400", call("GET", f"/users/{b}/timeline", b, params=q).status_code == 400)
    check("timeline wrong user 403", call("GET", f"/users/{b}/timeline", a).status_code == 403)
    check("timeline unknown user 404", call("GET", f"/users/q{RUN}/timeline", f"q{RUN}").status_code == 404)


def s_pagination():
    cur[0] = "G4"
    a, b = U("pa"), U("pb")
    mkusers(a, b); call("PUT", f"/users/{b}/following/{a}", b)
    ids = [post(a, f"m{i}").json()["post_id"] for i in range(45)]
    items = timeline_all(b, limit=10)
    got = [key(i) for i in items]
    check("pagination: no duplicates", len(got) == len(set(got)))
    check("pagination: no missing, newest first", got == ids[::-1], f"{len(got)} items")
    seqs = [i["author_seq"] for i in items]
    check("per-author author_seq descending", seqs == sorted(seqs, reverse=True))
    r1 = post(a, "x"); r2 = post(a, "y")
    check("author_seq increases for sequential ops", r2.json()["author_seq"] > r1.json()["author_seq"])
    # unfollow
    call("DELETE", f"/users/{b}/following/{a}", b)
    newp = post(a, "after unfollow").json()["post_id"]
    time.sleep(1)
    check("unfollow: new content not shown", newp not in [key(i) for i in timeline_all(b)])


def g1():
    cur[0] = "G1"
    a = U("g1a"); users = [U(f"g1l{i}") for i in range(30)]
    mkusers(a, *users)
    p = post(a, "popular").json()["post_id"]
    def lk(u): return call("PUT", f"/posts/{p}/likes/{u}", u).status_code
    with ThreadPoolExecutor(32) as ex:
        sts = list(ex.map(lk, users * 3))     # each user liked 3x concurrently
    check("concurrent duplicate likes all 204", set(sts) == {204})
    def ul(u): return call("DELETE", f"/posts/{p}/likes/{u}", u).status_code
    with ThreadPoolExecutor(32) as ex: list(ex.map(ul, users[:10]))
    time.sleep(1)
    pg = call("GET", f"/posts/{p}", a).json()
    check("like_count == distinct likers (20)", pg["like_count"] == 20, str(pg["like_count"]))
    def rp(i): return call("POST", f"/posts/{p}/replies", users[i % 30], {"request_id": rid(), "text": f"r{i}", "parent_reply_id": None}).status_code
    with ThreadPoolExecutor(32) as ex: sts = list(ex.map(rp, range(60)))
    time.sleep(1)
    pg = call("GET", f"/posts/{p}", a).json()
    check("reply_count == 60 and replies list matches", set(sts) == {201} and pg["reply_count"] == 60 and len(pg["replies"]) == 60, f"{pg['reply_count']}/{len(pg['replies'])}")
    rq = rid()
    def dup(_): return post(a, "dupe", rq)
    with ThreadPoolExecutor(16) as ex: rs = list(ex.map(dup, range(16)))
    check("16 concurrent posts same request_id => one post", len({r.json().get("post_id") for r in rs}) == 1 and all(r.status_code == 201 for r in rs))
    cur[0] = "G1"
    n = sum(1 for i in timeline_all(a) if i["type"] == "post" and i["text"] == "dupe")
    check("duplicated request_id appears once in timeline", n == 1, str(n))


def g2_g3():
    cur[0] = "G2"
    a, b = U("g2a"), U("g2b"); mkusers(a, b)
    bad = 0
    for i in range(15):
        pid = post(a, f"ryw{i}").json()["post_id"]
        tl = call("GET", f"/users/{a}/timeline", a, params={"limit": 20}).json()["items"]
        if pid not in [key(x) for x in tl]: bad += 1
    check("read-your-writes: own post in first page right after ack", bad == 0, f"{bad} misses")
    pid = post(a, "likeme").json()["post_id"]
    call("PUT", f"/posts/{pid}/likes/{a}", a)
    tl = call("GET", f"/users/{a}/timeline", a).json()["items"]
    mine = [x for x in tl if x.get("post_id") == pid and x["type"] == "post"]
    check("liked_by_me true right after own like", bool(mine) and mine[0]["liked_by_me"] is True)
    cur[0] = "G3"
    call("PUT", f"/users/{b}/following/{a}", b)
    pid = post(a, "g3root").json()["post_id"]
    bad = 0
    for i in range(10):
        parent = call("POST", f"/posts/{pid}/replies", a, {"request_id": rid(), "text": "p", "parent_reply_id": None}).json()["reply_id"]
        ch = call("POST", f"/posts/{pid}/replies", a, {"request_id": rid(), "text": "c", "parent_reply_id": parent}).json()["reply_id"]
        pg = call("GET", f"/posts/{pid}", b)
        ids = [x["reply_id"] for x in pg.json()["replies"]] if pg.status_code == 200 else []
        if pg.status_code != 200 or ch not in ids or parent not in ids or ids.index(parent) > ids.index(ch): bad += 1
    check("reply visible => post & parent visible, parent first", bad == 0, f"{bad} violations")
    seen = [x for x in timeline_all(b) if x["type"] == "reply"]
    ok = all(call("GET", f"/posts/{x['post_id']}", b).status_code == 200 for x in seen[:10])
    check("replies seen in timeline resolve to a post", ok)


def g4_fresh():
    cur[0] = "G4"
    a, b = U("fa"), U("fb"); mkusers(a, b); call("PUT", f"/users/{b}/following/{a}", b)
    worst = 0.0; miss = 0
    for i in range(8):
        pid = post(a, f"fresh{i}").json()["post_id"]; t0 = time.time()
        while True:
            tl = call("GET", f"/users/{b}/timeline", b, params={"limit": 20}).json()["items"]
            if pid in [key(x) for x in tl]: break
            if time.time() - t0 > 3: miss += 1; break
            time.sleep(0.05)
        worst = max(worst, time.time() - t0)
    check("follower sees new post within 3 s", miss == 0, f"worst {worst:.2f}s, misses {miss}")


if __name__ == "__main__":
    if not TOKEN: print("set ADMIN_TOKEN"); sys.exit(2)
    for f in (s1, s_pagination, g1, g2_g3, g4_fresh):
        try: f()
        except Exception as e:
            check(f"{f.__name__} crashed", False, repr(e))
    summary = {g: {"passed": p, "violations": f} for g, (p, f) in results.items()}
    print(json.dumps(summary))
    sys.exit(0 if all(f == 0 for _, f in results.values()) else 1)
