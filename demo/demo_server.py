#!/usr/bin/env python3
"""Demo front end for the 12/17 demo (no changes to your system needed).

    make up                                               # your system on :8080
    ADMIN_TOKEN=<your token> python demo/demo_server.py   # then open http://localhost:8090

Serves demo.html and forwards /api/... to your system (TARGET, default http://localhost:8080), so the
browser never talks to your system directly (no CORS). /ctl/... lets the page count and kill your
role=app containers through the docker CLI (step 5). Python standard library only.
Env: TARGET, PORT (8090), COMPOSE_PROJECT (default: the compose project that publishes TARGET's port)."""
import http.server, json, os, random, subprocess, threading, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.environ.get("TARGET", "http://localhost:8080").rstrip("/")
TOKEN = os.environ.get("ADMIN_TOKEN", "")
PORT = int(os.environ.get("PORT", "8090"))
RESTART_AFTER = 12   # seconds; `docker kill` does not trigger restart policies, so the demo starts the container again


def docker(*args, timeout=10):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode: raise RuntimeError((r.stderr or r.stdout).strip()[:200])
    return r.stdout.strip()


def project():
    if os.environ.get("COMPOSE_PROJECT"): return os.environ["COMPOSE_PROJECT"]
    port = urllib.parse.urlparse(TARGET).port or 80
    out = docker("ps", "--filter", f"publish={port}", "--format", '{{.Label "com.docker.compose.project"}}')
    names = [x for x in out.splitlines() if x]
    if not names: raise RuntimeError(f"no running container publishes port {port}")
    return names[0]


def app_containers(state="running"):
    out = docker("ps", "-a", "--filter", f"label=com.docker.compose.project={project()}", "--filter", "label=role=app",
                 "--filter", f"status={state}", "--format", "{{.Names}}")
    return sorted(x for x in out.splitlines() if x)


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)

    def ctl(self):
        try:
            if self.path == "/ctl/status":
                return self.send(200, {"project": project(), "running": app_containers(), "exited": app_containers("exited")})
            if self.path == "/ctl/kill" and self.command == "POST":
                running = app_containers()
                if len(running) < 2: return self.send(409, {"error": f"only {len(running)} running app container(s); keep at least one"})
                victim = random.choice(running)
                docker("kill", victim)
                threading.Timer(RESTART_AFTER, lambda: subprocess.run(["docker", "start", victim], capture_output=True)).start()
                return self.send(200, {"killed": victim, "restart_in": RESTART_AFTER})
            return self.send(404, {"error": "unknown"})
        except Exception as e:
            return self.send(503, {"error": str(e)})

    def handle_any(self):
        if self.path.startswith("/ctl/"): return self.ctl()
        if not self.path.startswith("/api/"):
            if self.command == "GET" and self.path in ("/", "/index.html"):
                return self.send(200, open(os.path.join(HERE, "demo.html"), "rb").read(), "text/html; charset=utf-8")
            return self.send(404, {"code": "NOT_FOUND"})
        path = self.path[4:]
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        h = {}
        if self.headers.get("X-User-Id"): h["X-User-Id"] = self.headers["X-User-Id"]
        if body is not None: h["Content-Type"] = "application/json"
        if path.startswith("/admin/"): h["X-Admin-Token"] = TOKEN
        req = urllib.request.Request(TARGET + path, data=body, method=self.command, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r: return self.send(r.status, r.read())
        except urllib.error.HTTPError as e: return self.send(e.code, e.read() or b"{}")
        except Exception as e: return self.send(502, {"code": "UNREACHABLE", "detail": str(e)[:200]})

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


if __name__ == "__main__":
    if not TOKEN: print("warning: ADMIN_TOKEN not set; creating users will fail with 403")
    try: print(f"compose project: {project()}, app containers: {', '.join(app_containers()) or 'none found'}")
    except Exception as e: print(f"note: container control unavailable ({e}); step 5 will ask you to kill a container by hand")
    print(f"demo: http://localhost:{PORT}  ->  {TARGET}")
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
