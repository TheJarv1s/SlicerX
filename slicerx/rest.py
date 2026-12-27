"""Authenticated, localhost-only REST facade for SlicerX offline jobs."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import argparse
import hmac
import json
import os

from .engine import SliceError
from .formatters import compact_job, compact_metrics
from .jobs import from_environment
from .receipts import OutcomeUnknownError, ReceiptConflictError


def make_server(jobs, token, port=8766):
    if not isinstance(token, str) or len(token) < 24:
        raise ValueError("SLICERX_API_TOKEN must contain at least 24 characters")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_):
            pass

        def respond(self, status, payload):
            b = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def authorized(self):
            if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                self.respond(401, {"error": "Unauthorized"})
                return False
            if self.headers.get("Origin"):
                self.respond(403, {"error": "Browser origins not permitted"})
                return False
            return True

        def _parse_url(self):
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            is_full = query.get("full", ["0"])[-1].lower() in ("1", "true", "yes")
            return parts.path, is_full

        def do_GET(self):
            if not self.authorized():
                return
            path, is_full = self._parse_url()
            try:
                if path == "/health":
                    self.respond(200, {"status": "ok", "offline_only": True})
                elif path == "/doctor":
                    self.respond(200, jobs.doctor())
                elif path == "/jobs":
                    items = jobs.list_jobs()
                    self.respond(200, {"jobs": [j if is_full else compact_job(j) for j in items]})
                elif path.startswith("/jobs/"):
                    res = jobs.status(path.removeprefix("/jobs/"))
                    self.respond(200, res if is_full else compact_job(res))
                else:
                    self.respond(404, {"error": "Not found"})
            except ValueError as exc:
                self.respond(404, {"error": str(exc)})

        def do_POST(self):
            if not self.authorized():
                return
            path, is_full = self._parse_url()
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= 65536:
                    self.respond(413, {"error": "Invalid body size"})
                    return
                raw = self.rfile.read(n)
                if len(raw) != n:
                    raise ValueError("Incomplete body")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("JSON object required")
                if path == "/jobs":
                    idem_key = self.headers.get("Idempotency-Key")
                    if idem_key is not None:
                        if "request_id" in data and data["request_id"] != idem_key:
                            raise ValueError("Idempotency-Key header conflicts with request_id in body")
                        data["request_id"] = idem_key
                    res = jobs.submit(**data)
                    payload = res if (is_full or not isinstance(res.get("report"), dict)) else compact_job(res)
                    self.respond(202, payload)
                elif path == "/inspect":
                    res = jobs.inspect(**data)
                    self.respond(200, res if is_full else compact_metrics(res))
                elif path == "/plan":
                    self.respond(200, jobs.plan(**data))
                elif path == "/verify":
                    self.respond(200, jobs.verify(**data))
                elif path == "/diff":
                    self.respond(200, jobs.diff(**data))
                else:
                    self.respond(404, {"error": "Not found"})
            except ReceiptConflictError as exc:
                self.respond(409, {"error": str(exc)})
            except OutcomeUnknownError as exc:
                self.respond(409, {"status": "outcome-unknown", "error": str(exc)})
            except (ValueError, TypeError, SliceError, OSError) as exc:
                self.respond(400, {"error": str(exc)})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port", type=int, default=8766)
    a = p.parse_args()
    with from_environment() as jobs:
        with make_server(jobs, os.environ.get("SLICERX_API_TOKEN"), a.port) as http:
            print(f"SlicerX offline API: http://127.0.0.1:{a.port}", flush=True)
            http.serve_forever()


if __name__ == "__main__":
    main()
