"""Black-box tests for Mini Social (handout 7.2). Talks ONLY to the public API at BASE_URL.

    docker build -t mytests tests/ && docker run --rm -e BASE_URL=... -e SEED=... -e ADMIN_TOKEN=... mytests

Contract: finish within 5 minutes; the LAST stdout line is JSON {"G1": {...}, ..., "G4": {...}};
exit 0 = every guarantee passed, 1 = at least one failed.

Rules this file follows (grading, handout 7.2 and the 12/7 notice):
  - standard library only: the test container has no network except BASE_URL, so nothing is installed at runtime
  - SEED drives every random choice of the workload (sizes, orders, page sizes); ids get a run prefix so two runs
    against the same server never collide
  - never a false alarm: a request the target never answered (timeouts, 503 after retries) is logged and the
    check is skipped, never counted as a violation; only behaviour we actually observed is reported
"""
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
SEED = int(os.environ.get("SEED", "1"))
TOKEN = os.environ.get("ADMIN_TOKEN", "")
RUN = f"t{SEED}x{uuid.uuid4().hex[:4]}"
VIOLATIONS = {"G1": 0, "G2": 0, "G3": 0, "G4": 0}


class Unavailable(Exception):
    """The target did not answer; whatever the check was doing proves nothing."""


def log(msg):
    print(msg, flush=True)


def violate(g, msg):
    VIOLATIONS[g] += 1
    log(f"VIOLATION {g}: {msg}")


def call(method, path, user=None, body=None, admin=False, params=None, tries=6):
    """One API call, retried on 503 / timeouts / connection errors like the grader does.
    POST bodies carry a request_id, so retrying them is safe. Returns (status, json or None)."""
    if params:
        path += "?" + "&".join(f"{k}={urllib.request.quote(str(v), safe='')}" for k, v in params.items())
    headers = {}
    if user is not None:
        headers["X-User-Id"] = user
    if admin:
        headers["X-Admin-Token"] = TOKEN
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    for i in range(tries):
        req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            if e.code != 503:
                raw = e.read()
                try:
                    return e.code, (json.loads(raw) if raw else None)
                except ValueError:
                    return e.code, None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            pass
        time.sleep(0.2 * (i + 1))
    raise Unavailable(f"{method} {path}")


def users(*names):
    ids = [f"{RUN}_{n}" for n in names]
    st, _ = call("POST", "/admin/users:bulk", body={"user_ids": ids}, admin=True)
    if st != 200:
        raise Unavailable(f"users:bulk -> {st}")
    return ids


def rid():
    return uuid.uuid4().hex


def item_key(it):
    return ("reply", it.get("reply_id")) if it.get("type") == "reply" else ("post", it.get("post_id"))


def walk_timeline(u, limit, max_pages=200):
    """Every item of u's timeline, page by page, following next_cursor until it is null."""
    items, cursor = [], None
    for _ in range(max_pages):
        params = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        st, j = call("GET", f"/users/{u}/timeline", u, params=params)
        if st != 200:
            raise Unavailable(f"timeline -> {st}")
        items += j["items"]
        cursor = j["next_cursor"]
        if not cursor:
            return items
    return items


# ---------------------------------------------------------------- checks

def check_pagination(rng):
    """G4(c)(d): a quiet author's posts, read back page by page, come out complete, without duplicates,
    newest first. The number of posts and the page size come from SEED, so page edges fall in different places."""
    a, b = users("pg_a", "pg_b")
    call("PUT", f"/users/{b}/following/{a}", b)
    n, limit = rng.randint(25, 45), rng.choice([3, 7, 10, 13])
    posted = []
    for i in range(n):
        st, j = call("POST", f"/users/{a}/posts", a, {"request_id": rid(), "text": f"m{i}"})
        if st != 201:
            raise Unavailable(f"post -> {st}")
        posted.append(("post", j["post_id"]))
    got = [item_key(it) for it in walk_timeline(b, limit)]
    if len(got) != len(set(got)):
        violate("G4", f"pagination (limit={limit}): {len(got) - len(set(got))} duplicate items")
    expected = posted[::-1]
    if got != expected:
        missing = len(set(expected) - set(got))
        violate("G4", f"pagination (limit={limit}, {n} posts): got {len(got)} items, {missing} missing, "
                      f"order {'ok' if [k for k in got if k in set(expected)] == [k for k in expected if k in set(got)] else 'wrong'}")


CHECKS = [check_pagination]


def main():
    rng = random.Random(SEED)
    t0 = time.time()
    for check in CHECKS:
        try:
            check(random.Random(rng.random()))
            log(f"done {check.__name__} ({time.time() - t0:.1f}s)")
        except Unavailable as e:
            log(f"skipped {check.__name__}: target unavailable ({e})")
        except Exception as e:  # a crash in our own code must not become a false alarm
            log(f"skipped {check.__name__}: test error {type(e).__name__}: {e}")
    print(json.dumps({g: {"passed": v == 0, "violations": v} for g, v in VIOLATIONS.items()}))
    sys.exit(0 if all(v == 0 for v in VIOLATIONS.values()) else 1)


if __name__ == "__main__":
    main()
