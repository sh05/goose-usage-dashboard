#!/usr/bin/env python3
"""Background usage exporter. HTTP requests never fetch upstream data."""
from __future__ import annotations

import argparse
import copy
import ipaddress
import json
import math
import os
import tempfile
import threading
import time
import sys
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_app
import server


def sanitize(data, overrides=None, include_email=False):
    """Allowlist dashboard fields; never export provider errors or arbitrary responses."""
    overrides = overrides or {}
    result = {"generatedAt": data.get("generatedAt"), "providers": []}
    for p in data.get("providers", []):
        pid = p.get("id")
        if pid not in server.ALL_PROVIDERS:
            continue
        def clean_values(obj):
            out = {k: obj[k] for k in ("plan", "fetchedAt", "perModel", "limitReached") if k in obj}
            out["account"] = overrides.get(pid, obj.get("account") if include_email else None)
            out["windows"] = [{k: w[k] for k in ("label", "usedPercent", "resetsAt", "windowSeconds", "primary", "kind") if k in w}
                              for w in obj.get("windows", []) if isinstance(w, dict)]
            return out
        status = p.get("status")
        status = status if status in ("ok", "auth", "offline", "rate_limit", "error") else "error"
        item = {"id": pid, "name": dict((x[0], x[1]) for x in server.PROVIDERS).get(pid, pid),
                "status": status, **clean_values(p)}
        if status != "ok":
            item["error"] = {"auth": "認証が必要です。", "offline": "サービスに接続できません。", "rate_limit": "レート制限中です。しばらく待ってください。", "error": "使用量の取得に失敗しました。"}[status]
        if status in ("auth", "offline"):
            guide = server.AUTH_GUIDES.get(pid, {})
            item["hint"] = " ".join(guide.get("steps", []))
            item["loginCommand"] = guide.get("loginCommand")
        if isinstance(p.get("stale"), dict):
            item["stale"] = clean_values(p["stale"])
        result["providers"].append(item)
    return result


def _escape(value):
    return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')


def metrics(data, last_attempt=0, last_success=0, failure_count=0):
    lines = []
    def header(name, description):
        lines.extend((f"# HELP {name} {description}", f"# TYPE {name} gauge"))
    def sample(name, value, labels=None):
        try:
            n = float(value)
            if not math.isfinite(n):
                return
        except (TypeError, ValueError):
            return
        tags = "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items()) + "}" if labels else ""
        lines.append(f"{name}{tags} {n:.17g}")
    for name, desc, val in (
        ("ai_usage_exporter_last_attempt_timestamp_seconds", "Last collection attempt time, or zero.", last_attempt),
        ("ai_usage_exporter_last_success_timestamp_seconds", "Last completed collection time, or zero.", last_success),
        ("ai_usage_exporter_collection_failures", "Number of collection exceptions.", failure_count),
    ):
        header(name, desc); sample(name, val)
    header("ai_usage_provider_up", "Whether the latest provider collection succeeded.")
    for p in data.get("providers", []):
        sample("ai_usage_provider_up", p.get("status") == "ok", {"provider": p["id"]})
    header("ai_usage_provider_status", "Latest provider collection status (one-hot).")
    for p in data.get("providers", []):
        for status in ("ok", "auth", "offline", "rate_limit", "error"):
            sample("ai_usage_provider_status", p.get("status") == status, {"provider": p["id"], "status": status})
    header("ai_usage_provider_last_success_timestamp_seconds", "Time of the successful data currently shown, or zero.")
    for p in data.get("providers", []):
        source = p if p.get("status") == "ok" else p.get("stale", {})
        sample("ai_usage_provider_last_success_timestamp_seconds", server.parse_iso(source.get("fetchedAt")) or 0, {"provider": p["id"]})
    header("ai_usage_window_used_percent", "Usage percentage; stale label indicates preserved older data.")
    for p in data.get("providers", []):
        stale = p.get("status") != "ok"
        source = p.get("stale", {}) if stale else p
        for w in source.get("windows", []):
            labels = {"provider": p["id"], "window": w.get("label") or "", "primary": str(bool(w.get("primary"))).lower(), "stale": str(stale).lower()}
            sample("ai_usage_window_used_percent", w.get("usedPercent"), labels)
    header("ai_usage_window_reset_timestamp_seconds", "Window reset time as Unix timestamp.")
    for p in data.get("providers", []):
        stale = p.get("status") != "ok"
        source = p.get("stale", {}) if stale else p
        for w in source.get("windows", []):
            sample("ai_usage_window_reset_timestamp_seconds", server.parse_iso(w.get("resetsAt")), {"provider": p["id"], "window": w.get("label") or "", "primary": str(bool(w.get("primary"))).lower(), "stale": str(stale).lower()})
    return "\n".join(lines) + "\n"


def atomic_write(path, content):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".usage-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def safe_log(event, level='info', exc=False, **fields):
    """Write one JSON object per line. Logging must never terminate the worker (e.g. closed stderr)."""
    try:
        record = {'time': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'level': level, 'event': event, **fields}
        if exc:
            record['traceback'] = traceback.format_exc()
        print(json.dumps(record, ensure_ascii=False, default=str), file=sys.stderr, flush=True)
    except Exception:
        pass


class Exporter:
    def __init__(self, interval=300, overrides=None, include_email=False, prom_file=None, json_file=None, app_file=None):
        self.interval, self.overrides, self.include_email = interval, overrides or {}, include_email
        self.prom_file, self.json_file, self.app_file = prom_file, json_file, app_file
        self.lock = threading.Lock()
        self.data = {"generatedAt": None, "providers": [{"id": p, "name": name, "status": "error", "account": None, "windows": []} for p, name, _ in server.enabled_providers()]}
        self.last_attempt = self.last_success = self.failures = 0
        self.stop_event = threading.Event()
        self.worker = None
        self.last_cycle = 0
        self.started_at = time.time()
        self.logged_status = {}

    def healthy(self):
        if self.worker is None or not self.worker.is_alive():
            return False
        with self.lock:
            last = self.last_cycle
        return bool(last and time.time() - last <= max(300, self.interval * 3 + 180))

    def log_status_changes(self, providers):
        """Log a provider only when its status changes, so a long outage is not repeated every cycle."""
        for p in providers:
            pid, status = p.get('id'), p.get('status')
            previous = self.logged_status.get(pid)
            if status != previous:
                self.logged_status[pid] = status
                safe_log('provider_status', 'info' if status == 'ok' else 'warning', provider=pid,
                         status=status, previous=previous, error=p.get('error'))

    def collect(self):
        now = time.time()
        with self.lock:
            self.last_attempt = now
        try:
            raw = server.snapshot(force=True)
            self.log_status_changes(raw['providers'])
            data = sanitize(raw, self.overrides, self.include_email)
            # Preserve in-memory successes even if the upstream disk cache is unavailable.
            with self.lock:
                old = {p['id']: p for p in self.data['providers']}
                for p in data['providers']:
                    prev = old.get(p['id'], {})
                    if p['status'] != 'ok' and not p.get('stale'):
                        saved = prev if prev.get('status') == 'ok' else prev.get('stale')
                        if saved and saved.get('windows'):
                            p['stale'] = copy.deepcopy(saved)
                self.data, self.last_success = data, time.time()
        except Exception:
            with self.lock:
                self.failures += 1
                for p in self.data['providers']:
                    if p['status'] == 'ok':
                        p['stale'] = {k: copy.deepcopy(p[k]) for k in ('windows', 'plan', 'account', 'fetchedAt', 'perModel') if k in p}
                    p['status'] = 'error'
            safe_log('collection_failed', 'error', exc=True)
        data, prom = self.render()
        file_failed = False
        for path, content in ((self.prom_file, prom), (self.json_file, json.dumps(data, ensure_ascii=False, indent=2) + '\n'),
                              (self.app_file, None)):
            if not path:
                continue
            try:
                if path == self.app_file and content is None:
                    content = server.render_dashboard_html(data, manifest=build_app.MANIFEST)
                atomic_write(path, content)
            except Exception:
                safe_log('file_export_failed', 'error', exc=True, path=path)
                file_failed = True
        if file_failed:
            raise RuntimeError('one or more file exports failed')
        with self.lock:
            self.last_cycle = time.time()

    def render(self):
        with self.lock:
            data = copy.deepcopy(self.data)
            return data, metrics(data, self.last_attempt, self.last_success, self.failures)

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.collect()
            except Exception:
                with self.lock:
                    self.failures += 1
                safe_log('worker_failure_retrying', 'error', exc=True)
            self.stop_event.wait(self.interval)


def watchdog(exporter):
    """Exit if the worker dies or an attempt hangs, so launchd KeepAlive can restart us."""
    while not exporter.stop_event.wait(30):
        with exporter.lock:
            attempt, cycle = exporter.last_attempt, exporter.last_cycle
        dead = not exporter.worker.is_alive()
        stuck = attempt > cycle and time.time() - attempt > max(600, exporter.interval * 3 + 180)
        if dead or stuck:
            safe_log('collector_stopped_or_stuck_exiting', 'error', worker_dead=dead)
            os._exit(1)


def handler_for(exporter):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split('?', 1)[0]
            data, prom = exporter.render()
            if path == '/metrics':
                body, kind, status = prom, 'text/plain; version=0.0.4; charset=utf-8', 200
            elif path == '/usage.json':
                body, kind, status = json.dumps(data, ensure_ascii=False), 'application/json; charset=utf-8', 200
            elif path == '/healthz':
                ok = exporter.healthy()
                body, kind, status = ('ok\n' if ok else 'collector unavailable or stale\n'), 'text/plain; charset=utf-8', (200 if ok else 503)
            elif path == '/':
                body, kind, status = server.render_dashboard_html(data), 'text/html; charset=utf-8', 200
            else:
                body, kind, status = 'not found\n', 'text/plain; charset=utf-8', 404
            encoded = body.encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(encoded)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(encoded)
        def log_message(self, format, *args):
            pass
    return Handler


def is_loopback(host):
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description='Background AI usage HTTP and file exporter (no authentication; protect LAN access).')
    ap.add_argument('--host', default='127.0.0.1', help='Bind address; use 0.0.0.0 for LAN access')
    ap.add_argument('--port', type=int, default=9477)
    ap.add_argument('--interval', type=float, default=300, help='Seconds between collection completions (default: 300)')
    ap.add_argument('--prom-file', help='Atomically export Prometheus text to this path')
    ap.add_argument('--json-file', help='Atomically export JSON to this path')
    ap.add_argument('--app-file', help='Atomically export Goose Apps HTML to this path')
    ap.add_argument('--email', action='append', metavar='PROVIDER=ADDRESS', help='Explicit display account override')
    ap.add_argument('--otlp-endpoint', help='OTLP push endpoint (not implemented)')
    server.add_config_args(ap)
    args = ap.parse_args(argv)
    if args.otlp_endpoint:
        ap.error('OTLP push is not implemented')
    if not math.isfinite(args.interval) or args.interval <= 0:
        ap.error('--interval must be positive and finite')
    try:
        cfg = server.config_from_args(args)
        overrides = server.parse_email_overrides(args.email)
        server.configure(cfg)
    except ValueError as exc:
        ap.error(str(exc))
    server.log = lambda *a: safe_log('collector_message', message=' '.join(map(str, a)))
    exporter = Exporter(args.interval, overrides, cfg.include_email, args.prom_file, args.json_file, args.app_file)
    httpd = ThreadingHTTPServer((args.host, args.port), handler_for(exporter))
    if not is_loopback(args.host):
        safe_log('listening_without_auth', 'warning', host=args.host, port=args.port,
                 message='No authentication or TLS. Anyone who can reach this port can read your AI usage. Never expose it to the internet.')
    worker = threading.Thread(target=exporter.run, daemon=True)
    exporter.worker = worker
    worker.start()
    threading.Thread(target=watchdog, args=(exporter,), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        exporter.stop_event.set()
        httpd.server_close()


if __name__ == '__main__':
    main()
