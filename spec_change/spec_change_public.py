#!/usr/bin/env python3
"""Spec Change public test: DELETE /posts/{p}.  Usage: BASE_URL=http://localhost:8080 ADMIN_TOKEN=xxx python spec_change_public.py
Last stdout line is JSON; exit code 0 = all passed.  A subset of the hidden check (no fault injection, fewer rounds)."""
import json, os, sys, time, uuid
from concurrent.futures import ThreadPoolExecutor
import httpx

BASE = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
TOKEN = os.environ.get("ADMIN_TOKEN", "")
C = httpx.Client(base_url=BASE, timeout=20, limits=httpx.Limits(max_connections=64))
RUN = uuid.uuid4().hex[:6]
passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    passed += bool(cond); failed += (not cond)
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -- {detail}"))


def call(m, path, user=None, body=None, admin=False, **kw):
    h = {}
    if user: h["X-User-Id"] = user
    if admin: h["X-Admin-Token"] = TOKEN
    for _ in range(8):
        try:
            r = C.request(m, path, headers={**h, **({"Content-Type": "application/json"} if body is not None else {})}, content=None if body is None else json.dumps(body), **kw)
            if r.status_code != 503: return r
        except httpx.HTTPError: pass
        time.sleep(0.5)
    raise RuntimeError("service unavailable")


def rid(): return uuid.uuid4().hex
def U(n): return f"sc{RUN}_{n}"


def mkpost(u, t="hello"): return call("POST", f"/users/{u}/posts", u, {"request_id": rid(), "text": t}).json()["post_id"]
def mkreply(p, u, parent=None):
    return call("POST", f"/posts/{p}/replies", u, {"request_id": rid(), "text": "re", "parent_reply_id": parent}).json()["reply_id"]


def tl_ids(u, pages=5):
    ids, cur = set(), None
    for _ in range(pages):
        r = call("GET", f"/users/{u}/timeline", u, params={"limit": 20, **({"cursor": cur} if cur else {})}).json()
        for it in r["items"]: ids.add(it.get("reply_id") or it["post_id"] if it["type"] == "reply" else it["post_id"])
        cur = r["next_cursor"]
        if not cur: break
    return ids


def main():
    a, b, c, d = U("a"), U("b"), U("c"), U("d")
    call("POST", "/admin/users:bulk", body={"user_ids": [a, b, c, d]}, admin=True)
    call("PUT", f"/users/{b}/following/{a}", b); call("PUT", f"/users/{b}/following/{c}", b)
    keep = mkpost(c, "survivor"); call("PUT", f"/posts/{keep}/likes/{b}", b); mkreply(keep, b)
    p = mkpost(a, "to be deleted")
    r1 = mkreply(p, b); r2 = mkreply(p, c, r1)
    call("PUT", f"/posts/{p}/likes/{b}", b)
    check("before delete: follower sees post and replies", {p, r1, r2} <= tl_ids(b) or {p} <= tl_ids(b))
    check("non-author delete -> 403", call("DELETE", f"/posts/{p}", b).status_code == 403)
    check("unknown post delete -> 404", call("DELETE", "/posts/p999999999", a).status_code == 404)
    check("unknown user delete -> 404", call("DELETE", f"/posts/{p}", f"ghost{RUN}").status_code == 404)
    check("post still exists after refused deletes", call("GET", f"/posts/{p}", b).status_code == 200)
    t0 = time.time()
    check("author delete -> 204", call("DELETE", f"/posts/{p}", a).status_code == 204)
    check("author sees it gone immediately (GET /posts/{p} 404)", call("GET", f"/posts/{p}", a).status_code == 404)
    check("author timeline has no deleted post at once", p not in tl_ids(a))
    deadline = t0 + 3.5
    gone_at = None
    while time.time() < deadline:
        ids = tl_ids(b)
        if p not in ids and r1 not in ids and r2 not in ids and call("GET", f"/posts/{p}", b).status_code == 404:
            gone_at = time.time() - t0; break
        time.sleep(0.1)
    check("other users stop seeing post and replies within 3 s", gone_at is not None, "still visible after 3.5 s")
    time.sleep(2)
    check("no resurrection after 2 more seconds", p not in tl_ids(b) and call("GET", f"/posts/{p}", b).status_code == 404)
    check("reply to deleted post -> 404", call("POST", f"/posts/{p}/replies", d, {"request_id": rid(), "text": "x", "parent_reply_id": None}).status_code == 404)
    check("like deleted post -> 404", call("PUT", f"/posts/{p}/likes/{d}", d).status_code == 404)
    check("unlike deleted post -> 404", call("DELETE", f"/posts/{p}/likes/{d}", d).status_code == 404)
    check("delete again by author -> 204 (idempotent)", call("DELETE", f"/posts/{p}", a).status_code == 204)
    check("delete again by non-author -> 403", call("DELETE", f"/posts/{p}", b).status_code == 403)
    pg = call("GET", f"/posts/{keep}", b).json()
    check("other posts untouched (counters, replies)", pg["like_count"] == 1 and pg["reply_count"] == 1 and len(pg["replies"]) == 1, str(pg))
    check("survivor still in timeline", keep in tl_ids(b))
    # concurrent deletes + concurrent reply
    q = mkpost(a, "race"); 
    def op(i):
        if i % 2 == 0: return call("DELETE", f"/posts/{q}", a).status_code
        return call("POST", f"/posts/{q}/replies", b, {"request_id": rid(), "text": "r", "parent_reply_id": None}).status_code
    with ThreadPoolExecutor(16) as ex: sts = list(ex.map(op, range(16)))
    check("concurrent delete/reply: deletes all 204, replies 201 or 404", all(s == 204 for s in sts[0::2]) and all(s in (201, 404) for s in sts[1::2]), str(sts))
    time.sleep(3.2)
    check("raced post fully gone, with its replies", q not in tl_ids(b) and call("GET", f"/posts/{q}", b).status_code == 404)
    print(json.dumps({"SC": {"passed": passed, "violations": failed}}))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    if not TOKEN: print("set ADMIN_TOKEN"); sys.exit(2)
    try:
        main()
    except Exception as e:
        check("test aborted: " + type(e).__name__, False, repr(e)[:160])
        print(json.dumps({"SC": {"passed": passed, "violations": failed}}))
        sys.exit(1)
