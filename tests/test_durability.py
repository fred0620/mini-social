"""Infra test for D3 (durability): a value written to each Redis data node must survive `docker kill -s KILL` + restart.

Runs on the HOST (needs the docker CLI), not inside tests/Dockerfile. Start the stack first (`make up`), then:
    python3 tests/test_durability.py
Last stdout line is JSON; exit code 0 = passed, 1 = failed.

What it does, per data node:
  1. SET a unique key through redis-cli (an acknowledged write)
  2. docker kill -s KILL the container (same fault the grader injects), then docker start it
  3. wait until the node answers PING again (must be < 30 s, handout §5)
  4. GET the key: it must still be there
"""
import json, subprocess, sys, time, uuid

DATA_NODES = ["data-1", "data-2", "data-3"]
RECOVERY_LIMIT_S = 30


def sh(*args, check=True):
    r = subprocess.run(list(args), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def redis(svc, *cmd):
    return sh("docker", "compose", "exec", "-T", svc, "redis-cli", *cmd, check=False)


def test_redis_survives_kill(svc):
    key, val = f"durability:{uuid.uuid4().hex}", uuid.uuid4().hex
    if redis(svc, "SET", key, val) != "OK":
        return False, "SET was not acknowledged"
    cid = sh("docker", "compose", "ps", "-q", svc)
    sh("docker", "kill", "-s", "KILL", cid)
    sh("docker", "start", cid)
    t0 = time.time()
    while redis(svc, "PING") != "PONG":
        if time.time() - t0 > RECOVERY_LIMIT_S:
            return False, f"not back after {RECOVERY_LIMIT_S}s"
        time.sleep(0.5)
    recovered = time.time() - t0
    got = redis(svc, "GET", key)
    if got != val:
        return False, f"acknowledged write lost after kill (got {got!r}); back in {recovered:.1f}s"
    return True, f"value kept; back in {recovered:.1f}s"


if __name__ == "__main__":
    violations = 0
    for svc in DATA_NODES:
        ok, detail = test_redis_survives_kill(svc)
        violations += not ok
        print(("PASS " if ok else "FAIL ") + f"[{svc}] {detail}")
    print(json.dumps({"durability": {"passed": violations == 0, "violations": violations}}))
    sys.exit(0 if violations == 0 else 1)
