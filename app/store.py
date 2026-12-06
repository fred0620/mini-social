"""Data layer: where every key lives (DESIGN.md D4, D7) and the Redis operations on it.

Partition keys (D7): everything about a user lives on that user's node; a post, its likes and its replies
live on the post AUTHOR's node. IDs carry their partition key, so any app instance can route without a lookup:
    post_id  = "p{seq}.{author}"      e.g. p7.u_alice
    reply_id = "r{seq}.{replier}"     e.g. r3.u_bob   (unique per replier; looked up inside its post)

Key layout
  user's node:  u:{u}                HASH  seq (author_seq counter), lastts (last ts handed out)   exists = user exists
                u:{u}:following      SET   users u follows
                u:{u}:followers      SET   users following u
                u:{u}:authored       ZSET  u's own posts and replies; score = ts (ms), member = "P{pid}" or "R{rid}\\x1f{pid}"
                u:{u}:req:{rid}      HASH  idempotency record: fp (fingerprint), pid | rid, seq, ts, done
  author's node: p:{pid}             HASH  author, seq, text, ts  (+ deleted=1 once deleted: tombstone, Spec Change)
                p:{pid}:likes        SET   users who like it            like_count = SCARD (exact, never negative)
                p:{pid}:replies      LIST  reply ids in creation order  reply_count = LLEN; parent always before child
                p:{pid}:rh           HASH  reply id -> reply JSON

Any Redis error (node killed or paused) raises, and the HTTP layer answers 503: never a partial answer (C5).
"""
import asyncio
import json
import os
import re

import redis.asyncio as aioredis

from ring import Ring

SEP = "\x1f"
NODES = [n.strip() for n in os.environ.get("DATA_NODES", "data-1,data-2,data-3").split(",") if n.strip()]
ring = Ring(NODES)


def _client(node):
    host, _, port = node.partition(":")
    return aioredis.Redis(host=host, port=int(port or 6379), decode_responses=True,
                          socket_timeout=2.0, socket_connect_timeout=1.0, max_connections=256)


clients = {n: _client(n) for n in NODES}
_PID = re.compile(r"^p(\d+)\.(.+)$", re.S)


def node(partition_key):
    return clients[ring.node_for(partition_key)]


def post_author(pid):
    """The author is the partition key of a post; None if pid is not one of our ids."""
    m = _PID.match(pid)
    return m.group(2) if m else None


# ---------------------------------------------------------------- Lua scripts (each runs atomically on ONE node)

_ALLOC = """
local seq = redis.call('HINCRBY', KEYS[1], 'seq', 1)
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ts = math.max(now, tonumber(redis.call('HGET', KEYS[1], 'lastts') or '0') + 1)
redis.call('HSET', KEYS[1], 'lastts', ts)
"""  # C3: seq and ts are handed out together, ts strictly increasing per author

# G1 idempotency for posts: checking the request_id and creating the post happen in ONE script on the author's
# node, so two copies of the same request arriving at the same time cannot both create a post.
CREATE_POST = """
-- KEYS[1]=u:{u}  KEYS[2]=u:{u}:req:{rid}  KEYS[3]=u:{u}:authored   ARGV[1]=u  ARGV[2]=fingerprint  ARGV[3]=text
if redis.call('EXISTS', KEYS[1]) == 0 then return {'nouser'} end
local fp = redis.call('HGET', KEYS[2], 'fp')
if fp then
  if fp ~= ARGV[2] then return {'conflict'} end
  return {'replay', redis.call('HGET', KEYS[2], 'pid'), redis.call('HGET', KEYS[2], 'seq')}
end
""" + _ALLOC + """
local pid = 'p' .. seq .. '.' .. ARGV[1]
redis.call('HSET', 'p:' .. pid, 'author', ARGV[1], 'seq', seq, 'text', ARGV[3], 'ts', ts)
redis.call('ZADD', KEYS[3], ts, 'P' .. pid)
redis.call('HSET', KEYS[2], 'fp', ARGV[2], 'pid', pid, 'seq', seq, 'done', '1')
return {'created', pid, tostring(seq)}
"""

# Reply step 1 (replier's node, D8): claim the request_id and fix seq, ts and reply id once and for all.
CLAIM_REPLY = """
-- KEYS[1]=u:{u}  KEYS[2]=u:{u}:req:{rid}   ARGV[1]=u  ARGV[2]=fingerprint
if redis.call('EXISTS', KEYS[1]) == 0 then return {'nouser'} end
local fp = redis.call('HGET', KEYS[2], 'fp')
if fp then
  if fp ~= ARGV[2] then return {'conflict'} end
  local h = redis.call('HMGET', KEYS[2], 'rid', 'seq', 'ts', 'done')
  return {'resume', h[1], h[2], h[3], h[4] or ''}
end
""" + _ALLOC + """
local rid = 'r' .. seq .. '.' .. ARGV[1]
redis.call('HSET', KEYS[2], 'fp', ARGV[2], 'rid', rid, 'seq', seq, 'ts', ts)
return {'new', rid, tostring(seq), tostring(ts), ''}
"""

# Reply step 2 (post author's node): the reply and reply_count (= list length) change together, so they never
# disagree (G1). Safe to run twice: an existing reply id is not added again.
ADD_REPLY = """
-- KEYS[1]=p:{pid}  KEYS[2]=p:{pid}:replies  KEYS[3]=p:{pid}:rh   ARGV[1]=reply id  ARGV[2]=parent ('' = none)  ARGV[3]=json
if redis.call('EXISTS', KEYS[1]) == 0 or redis.call('HEXISTS', KEYS[1], 'deleted') == 1 then return 'nopost' end
if redis.call('HEXISTS', KEYS[3], ARGV[1]) == 1 then return 'ok' end
if ARGV[2] ~= '' and redis.call('HEXISTS', KEYS[3], ARGV[2]) == 0 then return 'noparent' end
redis.call('HSET', KEYS[3], ARGV[1], ARGV[3])
redis.call('RPUSH', KEYS[2], ARGV[1])
return 'ok'
"""

# Reply step 3 (replier's node): index the reply (content first, index after: C4), then mark the request done.
FINISH_REPLY = """
-- KEYS[1]=u:{u}:req:{rid}  KEYS[2]=u:{u}:authored   ARGV[1]=ts  ARGV[2]=member
redis.call('ZADD', KEYS[2], ARGV[1], ARGV[2])
redis.call('HSET', KEYS[1], 'done', '1')
return 1
"""

# Like / unlike: the set is the state (D6). Checked against the post in the same script, so a like never lands
# on a deleted post.
LIKE = """
-- KEYS[1]=p:{pid}  KEYS[2]=p:{pid}:likes   ARGV[1]='add'|'rem'  ARGV[2]=user
if redis.call('EXISTS', KEYS[1]) == 0 or redis.call('HEXISTS', KEYS[1], 'deleted') == 1 then return 0 end
if ARGV[1] == 'add' then redis.call('SADD', KEYS[2], ARGV[2]) else redis.call('SREM', KEYS[2], ARGV[2]) end
return 1
"""

# Post page: one consistent snapshot, so reply_count always equals the number of replies returned.
READ_POST = """
-- KEYS[1]=p:{pid}  KEYS[2]=likes  KEYS[3]=replies  KEYS[4]=rh   ARGV[1]=reader
if redis.call('EXISTS', KEYS[1]) == 0 or redis.call('HEXISTS', KEYS[1], 'deleted') == 1 then return false end
local h = redis.call('HMGET', KEYS[1], 'author', 'seq', 'text')
local ids = redis.call('LRANGE', KEYS[3], 0, -1)
local out = {h[1], h[2], h[3], redis.call('SCARD', KEYS[2]), redis.call('SISMEMBER', KEYS[2], ARGV[1])}
if #ids > 0 then
  local js = redis.call('HMGET', KEYS[4], unpack(ids))
  for i = 1, #js do out[#out + 1] = js[i] end
end
return out
"""

_scripts = {}


def script(name, src, client):
    key = (name, id(client))
    if key not in _scripts:
        _scripts[key] = client.register_script(src)   # EVALSHA, reloaded automatically after a node restart
    return _scripts[key]


# ---------------------------------------------------------------- operations

async def reset():
    for c in clients.values():
        await c.flushall()


async def create_users(user_ids):
    by_node = {}
    for u in user_ids:
        by_node.setdefault(ring.node_for(u), []).append(u)

    async def run(n, users):
        pipe = clients[n].pipeline(transaction=False)
        for u in users:
            pipe.hsetnx(f"u:{u}", "seq", 0)
        await pipe.execute()
    await asyncio.gather(*(run(n, us) for n, us in by_node.items()))


async def user_exists(*users):
    res = await asyncio.gather(*(node(u).exists(f"u:{u}") for u in users))
    return all(res)


async def create_post(u, rid, text):
    c = node(u)
    r = await script("create_post", CREATE_POST, c)(
        keys=[f"u:{u}", f"u:{u}:req:{rid}", f"u:{u}:authored"], args=[u, f"post{SEP}{text}", text])
    if r[0] in ("nouser", "conflict"):
        return r[0], None
    return "ok", {"post_id": r[1], "author": u, "author_seq": int(r[2])}


async def create_reply(u, pid, rid, text, parent):
    author = post_author(pid)
    if author is None:
        return "nopost", None
    uc, pc = node(u), node(author)
    fp = SEP.join(["reply", pid, parent or "", text])
    r = await script("claim_reply", CLAIM_REPLY, uc)(keys=[f"u:{u}", f"u:{u}:req:{rid}"], args=[u, fp])
    if r[0] in ("nouser", "conflict"):
        return r[0], None
    _, reply_id, seq, ts, done = r
    resp = {"reply_id": reply_id, "post_id": pid, "author": u, "author_seq": int(seq)}
    if done:                      # a retry of a request that already completed: same answer, nothing re-created
        return "ok", resp
    body = json.dumps({"reply_id": reply_id, "author": u, "author_seq": int(seq),
                       "parent_reply_id": parent, "text": text})
    st = await script("add_reply", ADD_REPLY, pc)(
        keys=[f"p:{pid}", f"p:{pid}:replies", f"p:{pid}:rh"], args=[reply_id, parent or "", body])
    if st != "ok":
        return st, None           # nopost | noparent -> 404
    await script("finish_reply", FINISH_REPLY, uc)(
        keys=[f"u:{u}:req:{rid}", f"u:{u}:authored"], args=[ts, f"R{reply_id}{SEP}{pid}"])
    return "ok", resp


async def follow(u, v, add):
    # following first: timelines are built from u:{u}:following, so it decides what u sees (G4(e) on unfollow)
    if add:
        await node(u).sadd(f"u:{u}:following", v)
        await node(v).sadd(f"u:{v}:followers", u)
    else:
        await node(u).srem(f"u:{u}:following", v)
        await node(v).srem(f"u:{v}:followers", u)


async def like(pid, u, add):
    author = post_author(pid)
    if author is None:
        return False
    c = node(author)
    return bool(await script("like", LIKE, c)(keys=[f"p:{pid}", f"p:{pid}:likes"], args=["add" if add else "rem", u]))


async def read_post(pid, reader):
    author = post_author(pid)
    if author is None:
        return None
    c = node(author)
    r = await script("read_post", READ_POST, c)(
        keys=[f"p:{pid}", f"p:{pid}:likes", f"p:{pid}:replies", f"p:{pid}:rh"], args=[reader])
    if not r:
        return None
    replies = []
    for j in r[5:]:
        x = json.loads(j)
        replies.append({k: x[k] for k in ("reply_id", "author", "author_seq", "parent_reply_id", "text")})
    return {"post_id": pid, "author": r[0], "author_seq": int(r[1]), "text": r[2], "like_count": int(r[3]),
            "reply_count": len(replies), "liked_by_me": bool(r[4]), "replies": replies}


async def timeline(u, limit, cursor):
    """Baseline: fan-out on READ. Merge the newest items of u and everyone u follows right now.

    Order = (ts, member) descending; the cursor is the last item's (ts, member), so new items arriving at the
    top never shift later pages (no offset: G4(d)). Following is read now, so unfollowed users vanish (G4(e)).
    """
    following = await node(u).smembers(f"u:{u}:following")
    sources = [u, *sorted(following)]
    by_node = {}
    for s in sources:
        by_node.setdefault(ring.node_for(s), []).append(s)
    hi = cursor[0] if cursor else "+inf"

    async def fetch(n, srcs):
        pipe = clients[n].pipeline(transaction=False)
        for s in srcs:
            # limit + 2: the range is inclusive of the cursor's score, so the cursor item itself may come back and
            # be filtered out (at most one per source: ts is strictly increasing per author, C3); the extra one
            # tells whether there is a next page. (limit + 1 lost that signal: pages stopped after the 2nd.)
            pipe.zrevrangebyscore(f"u:{s}:authored", hi, "-inf", start=0, num=limit + 2, withscores=True)
        return await pipe.execute()

    cands = []
    for res in await asyncio.gather(*(fetch(n, ss) for n, ss in by_node.items())):
        for rows in res:
            for member, score in rows:
                k = (int(score), member)
                if cursor is None or k < cursor:
                    cands.append(k)
    cands.sort(reverse=True)
    page = cands[:limit]
    nxt = page[-1] if len(cands) > limit else None
    return await _hydrate(u, page), nxt


async def _hydrate(reader, page):
    """Fill in content and counters for each timeline entry; entries whose post is gone are skipped."""
    by_node = {}
    for _, m in page:
        pid = m[1:] if m[0] == "P" else m.split(SEP, 1)[1]
        by_node.setdefault(ring.node_for(post_author(pid)), []).append(m)

    async def run(n, members):
        pipe = clients[n].pipeline(transaction=False)
        for m in members:
            if m[0] == "P":
                pid = m[1:]
                pipe.hmget(f"p:{pid}", "author", "seq", "text", "deleted")
                pipe.scard(f"p:{pid}:likes")
                pipe.llen(f"p:{pid}:replies")
                pipe.sismember(f"p:{pid}:likes", reader)
            else:
                rid, pid = m[1:].split(SEP, 1)
                pipe.hget(f"p:{pid}:rh", rid)
                pipe.hmget(f"p:{pid}", "author", "deleted")
                pipe.echo("")
                pipe.echo("")
        out = await pipe.execute()
        got = {}
        for i, m in enumerate(members):
            a, b, c2, d = out[4 * i: 4 * i + 4]
            if m[0] == "P":
                if a[0] is None or a[3]:
                    continue
                got[m] = {"type": "post", "post_id": m[1:], "author": a[0], "author_seq": int(a[1]), "text": a[2],
                          "like_count": int(b), "reply_count": int(c2), "liked_by_me": bool(d)}
            else:
                if a is None or b[0] is None or b[1]:
                    continue
                x = json.loads(a)
                got[m] = {"type": "reply", "reply_id": x["reply_id"], "post_id": m.split(SEP, 1)[1],
                          "author": x["author"], "author_seq": x["author_seq"],
                          "parent_reply_id": x["parent_reply_id"], "text": x["text"]}
        return got

    found = {}
    for g in await asyncio.gather(*(run(n, ms) for n, ms in by_node.items())):
        found.update(g)
    return [found[m] for _, m in page if m in found]
