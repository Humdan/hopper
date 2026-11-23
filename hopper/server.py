"""`hop serve`: the queue over HTTP, for other machines, apps and harnesses.

POST /v1/<op>   JSON body = the operation's arguments   -> {"ok": true, "result": ...}
GET  /v1/jobs[?status=&queue=&limit=]                   -> list
GET  /v1/jobs/<id>                                      -> show
GET  /health                                            -> {"ok": true}
GET  /                                                  -> the web dashboard (no data; asks for a token)
GET  /v1/overview                                       -> one snapshot of everything the dashboard shows
GET  /v1/stream                                         -> the same, pushed as server-sent events when it changes

Auth is a bearer token from [tokens] in the config; each token has scopes. The server
binds 127.0.0.1 unless told otherwise, and refuses to run without tokens on any other
address.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import traceback
import urllib.parse
from importlib import resources
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, cluster
from .api import ACTOR_OPS, OPS, WORKER_OPS, allowed
from .config import resolve_secret
from .core import Hopper
from .util import HopperError, alert

MAX_BODY = 1 << 20  # 1 MiB is plenty for a job
HOUSEKEEPING_ALERT_AFTER = 6  # failed ticks in a row before someone is told


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def serve(hop: Hopper, host: str = "127.0.0.1", port: int = 8770, no_auth: bool = False,
          housekeeping_s: float = 10.0, quiet: bool = False) -> None:
    tokens = []
    for t in hop.cfg.tokens:
        secret = resolve_secret(t.secret)
        if not secret or len(secret) < 16:
            raise HopperError(f"token {t.name!r} needs a secret of at least 16 characters")
        tokens.append((t.name, secret.encode(), t.scopes))
    if not tokens and not no_auth:
        raise HopperError("no [tokens] in the config; add one, or pass --no-auth (localhost only)")
    if no_auth and host not in ("127.0.0.1", "localhost", "::1"):
        raise HopperError("--no-auth is only allowed on localhost")

    lock = threading.Lock()  # one SQLite connection; calls are short
    stop = threading.Event()

    tokens_file = cluster.tokens_path()
    tokens_seen = [_mtime(tokens_file)]

    def reload_tokens() -> None:
        """Pick up tokens `hop invite` added since the server started."""
        stamp = _mtime(tokens_file)
        if stamp == tokens_seen[0]:
            return
        tokens_seen[0] = stamp
        for name, t in cluster.read_tokens(tokens_file).items():
            secret = str(t.get("secret", ""))
            if len(secret) >= 16 and all(n != name for n, _, _ in tokens):
                tokens.append((name, secret.encode(), tuple(t.get("scopes") or ("produce",))))

    def authenticate(header: str):
        if no_auth and not header:
            return ("local", ("admin",))
        if not header.startswith("Bearer "):
            return None
        given = header[7:].strip().encode()
        for attempt in (0, 1):
            for name, secret, scopes in tokens:
                if hmac.compare_digest(given, secret):
                    return (name, scopes)
            if attempt == 0:
                reload_tokens()
        return None

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"hopper/{__version__}"

        def log_message(self, fmt, *args):
            if not quiet:
                super().log_message(fmt, *args)

        def _send(self, code: int, payload: dict) -> None:
            data = json.dumps(payload, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _call(self, op: str, args: dict) -> None:
            who = authenticate(self.headers.get("Authorization", ""))
            if who is None:
                return self._send(401, {"ok": False, "error": "missing or wrong bearer token"})
            name, scopes = who
            if op not in OPS:
                return self._send(404, {"ok": False, "error": f"no operation {op!r}"})
            if not allowed(scopes, op):
                return self._send(403, {"ok": False, "error": f"token {name!r} may not {op}"})
            if not isinstance(args, dict):
                return self._send(400, {"ok": False, "error": "body must be a JSON object"})
            args = {k: v for k, v in args.items() if not k.startswith("_")}  # internals stay internal
            if op in WORKER_OPS:
                # A token can only act as its own workers.
                w = str(args.get("worker") or "worker")
                args["worker"] = w if w.startswith(f"{name}/") else f"{name}/{w}"
            if op in ACTOR_OPS:
                args["actor"] = name
            if op in ("add", "repeat_add") and not args.get("source"):
                args["source"] = name
            try:
                with lock:
                    if op == "ping":
                        args["addr"] = self.client_address[0]
                    elif op in ("claim", "heartbeat"):   # presence: where is this worker connecting from?
                        hop.note_worker(args["worker"], self.client_address[0])
                    result = getattr(hop, op)(**args)
            except HopperError as exc:
                return self._send(409, {"ok": False, "error": str(exc)})
            except (TypeError, ValueError) as exc:
                return self._send(400, {"ok": False, "error": f"bad arguments for {op}: {exc}"})
            except Exception:  # answer, rather than dropping the connection with no explanation
                traceback.print_exc()
                return self._send(500, {"ok": False, "error": f"{op} failed on the server; see its log"})
            self._send(200, {"ok": True, "result": result})

        def _page(self) -> None:
            try:
                data = resources.files("hopper").joinpath("ui/index.html").read_bytes()
            except (FileNotFoundError, OSError):
                return self._send(404, {"ok": False, "error": "dashboard not installed"})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _stream(self) -> None:
            """Server-sent events: a snapshot now, then another whenever something changes."""
            who = authenticate(self.headers.get("Authorization", ""))
            if who is None:
                return self._send(401, {"ok": False, "error": "missing or wrong bearer token"})
            if not allowed(who[1], "overview"):
                return self._send(403, {"ok": False, "error": f"token {who[0]!r} may not read"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            last, quiet_for = None, 0.0
            try:
                while not stop.is_set():
                    with lock:
                        snap = hop.overview()
                    body = {k: v for k, v in snap.items() if k not in ("now", "workers")}
                    body["w"] = [{k: v for k, v in w.items() if k != "seen_ago_s"} for w in snap["workers"]]
                    digest = hashlib.sha1(json.dumps(body, default=str, sort_keys=True).encode()).hexdigest()
                    if digest != last or quiet_for >= 5:   # re-send every 5s so ages and clocks stay true
                        self.wfile.write(b"event: overview\ndata: " + json.dumps(snap, default=str).encode() + b"\n\n")
                        self.wfile.flush()
                        last, quiet_for = digest, 0.0
                    stop.wait(1.0)
                    quiet_for += 1.0
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/health":
                with lock:
                    meta = {r["k"]: r["v"] for r in hop._db.execute(
                        "SELECT k, v FROM meta WHERE k IN ('cluster_id', 'cluster')")}
                return self._send(200, {"ok": True, "version": __version__, "cluster": meta.get("cluster"),
                                        "cluster_id": meta.get("cluster_id")})
            if url.path in ("/", "/ui", "/index.html"):
                return self._page()
            if url.path == "/v1/stream":
                return self._stream()
            if url.path == "/v1/overview":
                return self._call("overview", {})
            if url.path == "/v1/workers":
                return self._call("workers", {})
            q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
            if url.path == "/v1/jobs":
                args = {k: q[k] for k in ("status", "queue", "tags", "source") if k in q}
                if "limit" in q:
                    try:
                        args["limit"] = int(q["limit"])
                    except ValueError:
                        return self._send(400, {"ok": False, "error": "limit must be a number"})
                return self._call("list", args)
            if url.path.startswith("/v1/jobs/"):
                return self._call("show", {"job_id": url.path.rsplit("/", 1)[1]})
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:   # read(-1) would wait for the client to hang up
                self.close_connection = True
                return self._send(400, {"ok": False, "error": "bad Content-Length"})
            if length > MAX_BODY:
                return self._send(413, {"ok": False, "error": "body too large"})
            raw = self.rfile.read(length) if length else b"{}"
            try:
                args = json.loads(raw or b"{}")
            except ValueError:
                return self._send(400, {"ok": False, "error": "body is not JSON"})
            path = urllib.parse.urlparse(self.path).path
            if path == "/v1/jobs":
                return self._call("add", args)
            if path.startswith("/v1/"):
                return self._call(path[4:], args)
            self._send(404, {"ok": False, "error": "not found"})

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    def housekeeping():
        failing = 0
        while not stop.wait(housekeeping_s):
            try:
                with lock:
                    hop.stats()  # reaps expired leases and queues repeating jobs that came due
                    hop.flush()
                failing = 0
            except Exception as exc:  # keep serving; report and try again next tick
                failing += 1
                print(f"hopper: housekeeping error: {exc}", flush=True)
                if failing == HOUSEKEEPING_ALERT_AFTER:  # once per outage, not every tick
                    alert("hopper:housekeeping", f"housekeeping failed {failing} times in a row, so leases "
                                                 f"aren't reaped and notices aren't sent: {exc}")

    threading.Thread(target=housekeeping, daemon=True).start()
    if not quiet:
        auth = "no auth (localhost)" if no_auth else f"{len(tokens)} token(s)"
        print(f"hopper {__version__} serving {hop.db_path} on http://{host}:{port} ({auth})",
              flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()
        time.sleep(0)
