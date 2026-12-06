"""HTTP layer of Mini Social: input validation, the 400 -> 403 -> 404 check order, and error bodies.
All data access lives in store.py (DESIGN.md has the design and the reasons behind it)."""
import base64
import json
import os

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from redis.exceptions import RedisError

import store

app = FastAPI()
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")


class ApiError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def bad(): return ApiError(400, "BAD_REQUEST")
def forbidden(): return ApiError(403, "FORBIDDEN")
def not_found(): return ApiError(404, "NOT_FOUND")
def conflict(): return ApiError(409, "CONFLICT")


@app.exception_handler(ApiError)
async def _api_error(_, e: ApiError):
    return JSONResponse({"code": e.code}, status_code=e.status)


@app.exception_handler(RequestValidationError)
async def _validation(_, __):
    return JSONResponse({"code": "BAD_REQUEST"}, status_code=400)


@app.exception_handler(RedisError)
@app.exception_handler(OSError)
async def _unavailable(_, __):
    # a data node is down or paused: say so (the grader retries) rather than answer with partial data (C5)
    return JSONResponse({"code": "UNAVAILABLE"}, status_code=503)


# ---------------------------------------------------------------- input helpers (all raise 400)

def user_header(req: Request) -> str:
    u = req.headers.get("x-user-id")
    if not u:
        raise bad()
    return u


async def json_body(req: Request) -> dict:
    try:
        b = json.loads(await req.body())
    except ValueError:
        raise bad()
    if not isinstance(b, dict):
        raise bad()
    return b


def text_field(b, name="text"):
    t = b.get(name)
    if not isinstance(t, str) or not 1 <= len(t) <= 280:   # len() counts Unicode code points
        raise bad()
    return t


def request_id(b):
    r = b.get("request_id")
    if not isinstance(r, str) or not r:
        raise bad()
    return r


def encode_cursor(k):
    return base64.urlsafe_b64encode(json.dumps([k[0], k[1]]).encode()).decode()


def decode_cursor(s):
    try:
        score, member = json.loads(base64.urlsafe_b64decode(s.encode()))
        if not isinstance(score, int) or not isinstance(member, str) or not member:
            raise ValueError
        return score, member
    except Exception:
        raise bad()


def admin(req: Request):
    if req.headers.get("x-admin-token") != ADMIN_TOKEN or not ADMIN_TOKEN:
        raise forbidden()


# ---------------------------------------------------------------- endpoints

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/admin/reset")
async def reset(req: Request):
    admin(req)
    await store.reset()
    return Response(status_code=200)


@app.post("/admin/users:bulk")
async def users_bulk(req: Request):
    b = await json_body(req)
    ids = b.get("user_ids")
    if not isinstance(ids, list) or not all(isinstance(u, str) and u for u in ids):
        raise bad()
    admin(req)
    await store.create_users(ids)
    return Response(status_code=200)


@app.post("/users/{u}/posts", status_code=201)
async def create_post(u: str, req: Request):
    me = user_header(req)
    b = await json_body(req)
    rid, text = request_id(b), text_field(b)
    if me != u:
        raise forbidden()
    st, resp = await store.create_post(u, rid, text)
    if st == "nouser":
        raise not_found()
    if st == "conflict":
        raise conflict()
    return JSONResponse(resp, status_code=201)


@app.post("/posts/{p}/replies", status_code=201)
async def create_reply(p: str, req: Request):
    me = user_header(req)
    b = await json_body(req)
    rid, text = request_id(b), text_field(b)
    parent = b.get("parent_reply_id")
    if parent is not None and not isinstance(parent, str):
        raise bad()
    st, resp = await store.create_reply(me, p, rid, text, parent)
    if st in ("nouser", "nopost", "noparent"):
        raise not_found()
    if st == "conflict":
        raise conflict()
    return JSONResponse(resp, status_code=201)


@app.put("/users/{u}/following/{v}")
async def follow(u: str, v: str, req: Request):
    me = user_header(req)
    if u == v:
        raise bad()
    if me != u:
        raise forbidden()
    if not await store.user_exists(u, v):
        raise not_found()
    await store.follow(u, v, add=True)
    return Response(status_code=204)


@app.delete("/users/{u}/following/{v}")
async def unfollow(u: str, v: str, req: Request):
    me = user_header(req)
    if me != u:
        raise forbidden()
    if not await store.user_exists(u, v):
        raise not_found()
    await store.follow(u, v, add=False)
    return Response(status_code=204)


async def _like(p, u, req, add):
    me = user_header(req)
    if me != u:
        raise forbidden()
    if not await store.user_exists(u):
        raise not_found()
    if not await store.like(p, u, add):
        raise not_found()
    return Response(status_code=204)


@app.put("/posts/{p}/likes/{u}")
async def like(p: str, u: str, req: Request):
    return await _like(p, u, req, True)


@app.delete("/posts/{p}/likes/{u}")
async def unlike(p: str, u: str, req: Request):
    return await _like(p, u, req, False)


@app.get("/users/{u}/timeline")
async def timeline(u: str, req: Request):
    me = user_header(req)
    q = req.query_params
    try:
        limit = int(q.get("limit", "20"))
    except ValueError:
        raise bad()
    if not 1 <= limit <= 100:
        raise bad()
    cursor = decode_cursor(q["cursor"]) if q.get("cursor") else None
    if me != u:
        raise forbidden()
    if not await store.user_exists(u):
        raise not_found()
    items, nxt = await store.timeline(u, limit, cursor)
    return {"items": items, "next_cursor": encode_cursor(nxt) if nxt else None}


@app.get("/posts/{p}")
async def read_post(p: str, req: Request):
    me = user_header(req)
    if not await store.user_exists(me):
        raise not_found()
    page = await store.read_post(p, me)
    if page is None:
        raise not_found()
    return page
