# Calibration service: a trivial Redis counter. NOT the reference answer; it only measures how fast this machine is.
import os
import redis.asyncio as aioredis
from fastapi import FastAPI

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
r = aioredis.from_url(os.environ.get("REDIS_URL", "redis://calib-redis:6379/0"), decode_responses=True, max_connections=1000)


@app.get("/health")
async def health():
    await r.ping()
    return {"status": "ok"}


@app.post("/count/{k}")
async def incr(k: str):
    return {"v": await r.incr(f"c:{k}")}


@app.get("/count/{k}")
async def get(k: str):
    return {"v": int(await r.get(f"c:{k}") or 0)}
