#!/usr/bin/env python3
"""AI Usage Dashboard — goose 用 MCP App 拡張 (stdio, Python 標準ライブラリのみ)

ChatGPT (Codex) / Claude / Google AI Pro (Antigravity) の 5 時間ウィンドウ使用量を
1 つのダッシュボードに表示する。

データ取得元（既定値。すべて引数 / 環境変数で変更できる。`--help` を参照）:
  * ChatGPT : https://chatgpt.com/backend-api/wham/usage
              トークン: ~/.config/goose/chatgpt_codex/tokens.json または $CODEX_HOME/auth.json
  * Claude  : https://api.anthropic.com/api/oauth/usage
              トークン: macOS キーチェーン "Claude Code-credentials" または ~/.claude/.credentials.json
  * Google  : 公式 Antigravity CLI (agy usage --json / agy -p "/usage" --output-format json)
              失敗時は起動中の Antigravity language_server ローカル API にフォールバック

トークンのリフレッシュは行わない（リフレッシュトークンのローテーションで
各 CLI のログイン状態を壊さないため）。期限切れの場合は再ログインを促す。
"""
from __future__ import annotations

import base64
import http.client
import json
import math
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Mapping, TypedDict

SERVER_NAME = "usage-dashboard"
SERVER_VERSION = "0.2.0"
UI_URI = "ui://usage-dashboard/main"
HERE = Path(__file__).resolve().parent
HOME = Path.home()
UA = "goose-usage-dashboard/" + SERVER_VERSION
ENV_PREFIX = "AI_USAGE_"
ALL_PROVIDERS = ("chatgpt", "claude", "google")
GOOGLE_SOURCES = ("auto", "cli", "app")
HTTP_RETRY_DELAYS = (1.0, 2.0)  # 秒。一時的なエラーのとき、この間隔で再試行する
HTTP_RETRY_STATUSES = (502, 503, 504)  # 429 は再試行すると制限が長引くため含めない
RATE_LIMIT_PAUSES = (240.0, 480.0, 900.0)  # 秒。429 が続くとき、次の取得まで空ける時間
SNAPSHOT_REUSE = 30.0  # 秒。失敗を含む直前の結果をそのまま返す時間。失敗したサービスはこの後に取り直す
RATE_LIMIT_PAUSE_MAX = 3600.0  # Retry-After がこれより長くても、ここで打ち切る


class _UsageWindowBase(TypedDict):
    label: str
    usedPercent: float | None  # None = 不明
    resetsAt: str | None  # ISO 8601 (UTC)
    windowSeconds: int | None
    primary: bool  # 5 時間枠なら True


class UsageWindow(_UsageWindowBase, total=False):
    kind: str  # モデル別表示のときだけ付く


class _FetchResultBase(TypedDict):
    plan: str | None
    account: str | None
    limitReached: bool
    windows: list[UsageWindow]
    source: str


class FetchResult(_FetchResultBase, total=False):
    """各 fetch_* の戻り値。"""

    perModel: bool


class StaleResult(TypedDict, total=False):
    """取得失敗時に添える前回成功値。"""

    windows: list[UsageWindow]
    plan: str | None
    account: str | None
    fetchedAt: str | None
    perModel: bool | None


class _ProviderResultBase(TypedDict):
    id: str
    name: str
    status: str  # ok | auth | offline | rate_limit | error
    fetchedAt: str | None


class ProviderResult(_ProviderResultBase, total=False):
    """1 サービス分の結果。status が ok なら FetchResult の項目、それ以外なら error などが入る。"""

    plan: str | None
    account: str | None
    limitReached: bool
    windows: list[UsageWindow]
    source: str
    perModel: bool
    error: str
    hint: str
    loginCommand: str
    stale: StaleResult


class Snapshot(TypedDict):
    generatedAt: str | None
    providers: list[ProviderResult]


@dataclass
class Config:
    """実行時に注入できる設定。優先順位は コマンドライン引数 > 環境変数 (AI_USAGE_*) > 既定値。"""

    providers: list = field(default_factory=lambda: list(ALL_PROVIDERS))
    cache_dir: Path = HOME / ".cache" / "goose-usage-dashboard"
    http_timeout: float = 15.0
    min_fetch_interval: float = 300.0  # 秒。前回の成功からこの時間が過ぎるまで、上流に問い合わせずキャッシュを返す
    include_email: bool = False  # 既定ではメールアドレスを出力しない
    chatgpt_usage_url: str = "https://chatgpt.com/backend-api/wham/usage"
    goose_chatgpt_tokens: Path = HOME / ".config/goose/chatgpt_codex/tokens.json"
    codex_home: Path = Path(os.environ.get("CODEX_HOME", HOME / ".codex"))
    claude_usage_url: str = "https://api.anthropic.com/api/oauth/usage"
    claude_keychain_service: str = "Claude Code-credentials"
    claude_credentials_file: Path = HOME / ".claude/.credentials.json"
    agy_bin: str = "agy"
    google_source: str = "auto"
    antigravity_daemon_dir: Path = HOME / ".gemini/antigravity/daemon"
    antigravity_host: str = "127.0.0.1"
    locale: str = "ja"

    @property
    def cache_file(self) -> Path:
        return self.cache_dir / "last.json"


# (属性名, 引数, 型, 説明)。環境変数名は ENV_PREFIX + 属性名の大文字。
CONFIG_OPTIONS = [
    ("providers", "--providers", "list", "取得するサービス（カンマ区切り。chatgpt,claude,google）"),
    ("cache_dir", "--cache-dir", "path", "前回成功値のキャッシュを置くディレクトリ"),
    ("http_timeout", "--http-timeout", "float", "HTTP・CLI 実行のタイムアウト（秒）"),
    ("min_fetch_interval", "--min-fetch-interval", "float", "前回の成功からこの秒数以内はキャッシュを返す"),
    ("chatgpt_usage_url", "--chatgpt-usage-url", "str", "ChatGPT (Codex) の使用量 API の URL"),
    ("goose_chatgpt_tokens", "--goose-chatgpt-tokens", "path", "goose の ChatGPT トークンファイル"),
    ("codex_home", "--codex-home", "path", "Codex CLI のホーム（auth.json を探す）"),
    ("claude_usage_url", "--claude-usage-url", "str", "Claude の使用量 API の URL"),
    ("claude_keychain_service", "--claude-keychain-service", "str", "Claude Code の認証情報を探す macOS キーチェーンのサービス名"),
    ("claude_credentials_file", "--claude-credentials-file", "path", "キーチェーンにない場合に読む Claude の認証情報ファイル"),
    ("agy_bin", "--agy-bin", "bin", "Antigravity CLI (agy) のコマンド名またはフルパス"),
    ("google_source", "--google-source", "google_source", "Google 使用量の取得元（auto, cli, app）"),
    ("antigravity_daemon_dir", "--antigravity-daemon-dir", "path", "Antigravity の hub_*.json があるディレクトリ"),
    ("antigravity_host", "--antigravity-host", "str", "Antigravity のローカル API のホスト"),
    ("locale", "--locale", "str", "Antigravity API に渡す locale"),
]


def _convert(kind: str, raw):
    if kind == "list":
        items = [x.strip().lower() for x in str(raw).split(",") if x.strip()]
        bad = [x for x in items if x not in ALL_PROVIDERS]
        if bad:
            raise ValueError(f"未知の provider です: {', '.join(bad)}（利用可能: {', '.join(ALL_PROVIDERS)}）")
        return items
    if kind == "path":
        return Path(str(raw)).expanduser()
    if kind == "bin":
        val = str(raw).strip()
        if not val:
            raise ValueError("コマンドパスが空です")
        return os.path.expanduser(val)
    if kind == "google_source":
        val = str(raw).strip().lower()
        if val not in GOOGLE_SOURCES:
            raise ValueError(f"未知の google_source です: {val}（利用可能: {', '.join(GOOGLE_SOURCES)}）")
        return val
    if kind == "float":
        return float(raw)
    return str(raw)


def env_name(attr: str) -> str:
    return ENV_PREFIX + attr.upper()


def config_from_env(environ=None) -> Config:
    environ = os.environ if environ is None else environ
    cfg = Config()
    for attr, _flag, kind, _help in CONFIG_OPTIONS:
        v = environ.get(env_name(attr))
        if v not in (None, ""):
            setattr(cfg, attr, _convert(kind, v))
    v = environ.get(env_name("include_email"))
    if v not in (None, ""):
        cfg.include_email = v.strip().lower() in ("1", "true", "yes", "on")
    return cfg


def add_config_args(ap) -> None:
    g = ap.add_argument_group("設定（環境変数 AI_USAGE_<名前> でも指定可）")
    for attr, flag, _kind, help_ in CONFIG_OPTIONS:
        g.add_argument(flag, dest=f"cfg_{attr}", default=None, metavar=attr.upper(),
                       help=f"{help_}（環境変数 {env_name(attr)}）")
    g.add_argument("--include-email", dest="cfg_include_email", action="store_true", default=None,
                   help=f"API が返すメールアドレスを出力に含める（環境変数 {env_name('include_email')}=1）")
    g.add_argument("--hide-email", dest="cfg_include_email", action="store_false",
                   help="メールアドレスを出力しない（既定）")


def config_from_args(args, environ=None) -> Config:
    cfg = config_from_env(environ)
    for attr, _flag, kind, _help in CONFIG_OPTIONS:
        v = getattr(args, f"cfg_{attr}", None)
        if v is not None:
            setattr(cfg, attr, _convert(kind, v))
    v = getattr(args, "cfg_include_email", None)
    if v is not None:
        cfg.include_email = v
    return cfg


CFG = Config()
_rate_limits: dict[str, tuple[int, float]] = {}  # ファイルに書けないときの控え: provider -> (429 の連続回数, 次に取得してよい時刻)
_agy_cache_lock = threading.Lock()
_agy_prompt_fallback_cache: set[tuple[str, int | None]] = set()


def configure(cfg: Config) -> None:
    """実行時の設定を差し替える。キャッシュも破棄する。"""
    global CFG, _mem_cache
    CFG = cfg
    _mem_cache = {}
    _rate_limits.clear()
    with _agy_cache_lock:
        _agy_prompt_fallback_cache.clear()


def log(*a):
    print("[usage-dashboard]", *a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- utils
def now_ts() -> float:
    return time.time()


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def parse_iso(s: str | None) -> float | None:
    if not s:
        return None
    try:
        s = s.replace("Z", "+00:00")
        # Python 3.9 の fromisoformat はマイクロ秒 6 桁超を扱えないため丸める
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def parse_reset_time(s: str | None) -> float | None:
    """リセット時刻を Unix 秒へ変換する。epoch 0 以下（未使用枠の 1970-01-01T00:00:00Z）は None に正規化する。"""
    ts = parse_iso(s)
    return ts if ts is not None and ts > 0 else None


def jwt_exp(token: str) -> float | None:
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return float(json.loads(base64.urlsafe_b64decode(p)).get("exp"))
    except Exception:
        return None


class FetchError(Exception):
    def __init__(self, msg: str, kind: str = "error", hint: str | None = None, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after  # 秒。サーバーが Retry-After で指定した待ち時間
        self.kind = kind  # error | auth | offline | rate_limit
        self.hint = hint


AUTH_GUIDES: dict[str, dict[str, Any]] = {
    "chatgpt": {
        "loginCommand": "codex login",
        "steps": [
            "ターミナルで `codex login` を実行し、ブラウザで ChatGPT アカウントにログインしてください。",
            "goose をお使いの場合は、goose の設定から ChatGPT (Codex) で再ログインすることでも更新できます。",
        ],
    },
    "claude": {
        "loginCommand": "claude",
        "steps": [
            "ターミナルで `claude` を起動してください（未ログインならログイン案内に従ってください）。",
            "トークン期限切れの場合も、`claude` を一度起動すると macOS キーチェーンの認証情報が更新されます。",
        ],
    },
    "google": {
        "loginCommand": "agy",
        "steps": [
            "ターミナルで `agy` を起動して Google アカウントでログインしてください（Antigravity アプリを起動していなくても取得できます）。",
            "`agy` が使えない場合は、Antigravity アプリを起動して Google アカウントでログインした状態にしてください（ローカル API へ自動フォールバックします）。",
        ],
    },
}


def auth_guide_text(pid: str) -> str | None:
    g = AUTH_GUIDES.get(pid)
    if not g:
        return None
    return " ".join(g["steps"])


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After ヘッダー（秒数または HTTP 日付）を、今からの秒数に変換する。"""
    if not value:
        return None
    try:
        sec = float(value)
    except ValueError:
        try:
            sec = parsedate_to_datetime(value).timestamp() - now_ts()
        except (TypeError, ValueError):
            return None
    return sec if math.isfinite(sec) and sec > 0 else None


def _is_retryable(e: Exception) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code in HTTP_RETRY_STATUSES
    # 証明書の検証エラーは待っても直らない
    return not isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError)


def _http_fetch_error(e: Exception) -> FetchError:
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return FetchError(f"認証エラー (HTTP {e.code})。再ログインしてください。", "auth")
        if e.code == 429:
            return FetchError("レート制限中 (HTTP 429)。しばらく待って再取得してください。", "rate_limit",
                              retry_after=parse_retry_after(e.headers.get("Retry-After") if e.headers else None))
        try:
            detail = e.read().decode(errors="replace")[:200]
        except (OSError, http.client.HTTPException):
            detail = ""
        return FetchError(f"HTTP {e.code}: {detail}")
    reason = getattr(e, "reason", e)
    if isinstance(reason, socket.timeout):
        return FetchError(f"接続がタイムアウトしました（{CFG.http_timeout:g} 秒）。", "offline")
    return FetchError(f"接続できません: {reason or type(e).__name__}", "offline")


def http_json(url, headers=None, data=None, context=None, retry: bool = False) -> dict[str, Any]:
    """JSON オブジェクトを取得する。

    retry=True なら一時的なエラーを HTTP_RETRY_DELAYS の間隔で再試行する。
    全体が長引かないよう、開始から http_timeout 秒を過ぎる再試行はしない。
    """
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, headers=h, data=body)
    delays = list(HTTP_RETRY_DELAYS) if retry else []
    deadline = time.monotonic() + CFG.http_timeout
    while True:
        try:
            with urllib.request.urlopen(req, timeout=CFG.http_timeout, context=context) as r:
                raw = r.read()
            break
        except (OSError, http.client.HTTPException) as e:  # URLError / HTTPError / timeout は OSError
            err = _http_fetch_error(e)
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            if not delays or not _is_retryable(e) or time.monotonic() + delays[0] >= deadline:
                raise err from e
            delay = delays.pop(0)
            log(f"temporary error, retrying in {delay:g}s:", err)
            time.sleep(delay)
    try:
        parsed = json.loads(raw.decode())
    except ValueError as e:
        raise FetchError("応答を JSON として解釈できません。API の仕様が変わった可能性があります。") from e
    if not isinstance(parsed, dict):
        raise _schema_error("(全体)")
    return parsed


# API 応答の検証。形式が変わったときに、空や誤った値を「取得成功」として扱わないためのもの。
def _schema_error(name: str) -> FetchError:
    return FetchError(f"応答の形式が想定と異なります: {name}。API の仕様が変わった可能性があります。")


def _require_dict(obj: dict, key: str) -> dict | None:
    """キーの欠損と型違いはエラー、null は「枠なし」として None を返す。"""
    if key not in obj or not isinstance(obj[key], (dict, type(None))):
        raise _schema_error(key)
    return obj[key]


def _require_number(obj: dict, key: str) -> float | None:
    """キーの欠損と数値以外はエラー、null は「不明」として None を返す。"""
    if key not in obj:
        raise _schema_error(key)
    v = obj[key]
    if v is None:
        return None
    try:
        n = math.nan if isinstance(v, bool) else float(v)
    except (TypeError, ValueError):
        n = math.nan
    if not math.isfinite(n):
        raise _schema_error(key)
    return n


def window(
    label: str,
    used_pct: float | None,
    reset_ts: float | None,
    window_sec: int | None = None,
    primary: bool = False,
) -> UsageWindow:
    used = None if used_pct is None else max(0.0, min(100.0, float(used_pct)))
    return {
        "label": label,
        "usedPercent": used,
        "resetsAt": iso(reset_ts),
        "windowSeconds": window_sec,
        "primary": primary,
    }


# --------------------------------------------------------------------------- ChatGPT
def chatgpt_tokens():
    cands = []
    p = CFG.goose_chatgpt_tokens
    if p.exists():
        try:
            t = json.loads(p.read_text())
            cands.append(("goose", t.get("access_token"), t.get("account_id")))
        except Exception:
            pass
    p = CFG.codex_home / "auth.json"
    if p.exists():
        try:
            t = json.loads(p.read_text()).get("tokens") or {}
            cands.append(("codex", t.get("access_token"), t.get("account_id")))
        except Exception:
            pass
    cands = [c for c in cands if c[1]]
    # 有効期限が最も先のトークンを優先
    cands.sort(key=lambda c: jwt_exp(c[1]) or 0, reverse=True)
    return cands


def fetch_chatgpt() -> FetchResult:
    cands = chatgpt_tokens()
    if not cands:
        raise FetchError(
            "ChatGPT の認証情報が見つかりません（`codex login` してください）。",
            "auth",
            hint=auth_guide_text("chatgpt"),
        )
    src, token, account = cands[0]
    exp = jwt_exp(token)
    if exp and exp < now_ts():
        raise FetchError(
            "ChatGPT のトークンが期限切れです。Codex CLI / goose で再ログインしてください。",
            "auth",
            hint=auth_guide_text("chatgpt"),
        )
    h = {"Authorization": f"Bearer {token}"}
    if account:
        h["ChatGPT-Account-Id"] = account
    try:
        d = http_json(CFG.chatgpt_usage_url, h, retry=True)
    except FetchError as e:
        if e.kind == "auth" and not e.hint:
            e.hint = auth_guide_text("chatgpt")
        raise
    rl = _require_dict(d, "rate_limit") or {}
    if rl and not ("primary_window" in rl or "secondary_window" in rl):
        raise _schema_error("rate_limit")
    wins = []
    for key, primary in (("primary_window", True), ("secondary_window", False)):
        w = _require_dict(rl, key) if key in rl else None
        if not w:
            continue
        raw_sec = _require_number(w, "limit_window_seconds")
        sec = None if raw_sec is None else int(raw_sec)
        label = "5時間" if sec == 18000 else ("週間" if sec == 604800 else f"{round((sec or 0) / 3600)}時間")
        wins.append(window(label, _require_number(w, "used_percent"), _require_number(w, "reset_at"), sec, primary))
    return {
        "plan": (d.get("plan_type") or "").capitalize() or None,
        "account": d.get("email"),
        "limitReached": bool(rl.get("limit_reached")),
        "windows": wins,
        "source": f"wham/usage ({src} token)",
    }


# --------------------------------------------------------------------------- Claude
def claude_creds():
    try:
        raw = subprocess.run(
            ["security", "find-generic-password", "-s", CFG.claude_keychain_service, "-w"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        if raw:
            return json.loads(raw).get("claudeAiOauth"), "keychain"
    except Exception:
        pass
    p = CFG.claude_credentials_file
    if p.exists():
        try:
            return json.loads(p.read_text()).get("claudeAiOauth"), "file"
        except Exception:
            pass
    return None, None


def fetch_claude() -> FetchResult:
    c, src = claude_creds()
    if not c or not c.get("accessToken"):
        raise FetchError(
            "Claude Code の認証情報が見つかりません（`claude` でログインしてください）。",
            "auth",
            hint=auth_guide_text("claude"),
        )
    exp = c.get("expiresAt")
    if exp and exp / 1000 < now_ts():
        raise FetchError(
            "Claude のトークンが期限切れです。`claude` を一度起動すると更新されます。",
            "auth",
            hint=auth_guide_text("claude"),
        )
    try:
        d = http_json(
            CFG.claude_usage_url,
            {"Authorization": f"Bearer {c['accessToken']}", "anthropic-beta": "oauth-2025-04-20"},
            retry=True,
        )
    except FetchError as e:
        if e.kind == "auth" and not e.hint:
            e.hint = auth_guide_text("claude")
        raise
    if not ("five_hour" in d or "seven_day" in d):
        raise _schema_error("five_hour")
    wins = []
    fh = _require_dict(d, "five_hour") if "five_hour" in d else None
    if fh:
        wins.append(window("5時間", _require_number(fh, "utilization"), parse_iso(fh.get("resets_at")), 18000, True))
    for key, label in (("seven_day", "週間"), ("seven_day_opus", "週間 (Opus)"), ("seven_day_sonnet", "週間 (Sonnet)")):
        w = _require_dict(d, key) if key in d else None
        if w:
            wins.append(window(label, _require_number(w, "utilization"), parse_iso(w.get("resets_at")), 604800))
    sub = c.get("subscriptionType")
    return {
        "plan": sub.capitalize() if sub else None,
        "account": None,
        "limitReached": any((w["usedPercent"] or 0) >= 100 for w in wins),
        "windows": wins,
        "source": f"oauth/usage ({src})",
    }


# --------------------------------------------------------------------------- Google (Antigravity)
def antigravity_daemon_servers():
    """Antigravity 2.35+ は CSRF トークンを stdin で渡すため引数に出ない。
    代わりに <antigravity_daemon_dir>/hub_<port>.json に pid / ポート / トークンが書かれる。"""
    servers = []
    for f in sorted(CFG.antigravity_daemon_dir.glob("hub_*.json")):
        try:
            d = json.loads(f.read_text())
            pid, token = int(d["pid"]), d["csrfToken"]
            os.kill(pid, 0)  # 生存確認（古いファイルを除外）
        except (OSError, ValueError, KeyError, TypeError):
            continue
        ports = [str(d[k]) for k in ("httpsPort", "httpPort") if d.get(k)]
        if token and ports:
            servers.append((token, ports))
    return servers


def antigravity_servers():
    servers = antigravity_daemon_servers()
    if servers:
        return servers
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10).stdout
    servers = []
    for line in out.splitlines():
        if "language_server" not in line or "--csrf_token" not in line:
            continue
        if "antigravity" not in line.lower():
            continue
        m = re.search(r"--csrf_token[= ](\S+)", line)
        if not m:
            continue
        pid = line.split()[0]
        lsof = subprocess.run(
            ["lsof", "-nP", "-a", "-p", pid, "-iTCP", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        ports = sorted(set(re.findall(re.escape(CFG.antigravity_host) + r":(\d+) \(LISTEN\)", lsof)))
        servers.append((m.group(1), ports))
    return servers


QUOTA_WINDOWS: dict[Any, tuple[str, int | None]] = {"5h": ("5時間", 18000), "weekly": ("週間", 604800)}


def quota_summary_windows(summary: dict) -> list[UsageWindow]:
    """RetrieveUserQuotaSummary の応答を表示用の枠に変換する。
    グループ名・枠の種類は API の返す値をそのまま使い、モデル名には依存しない。"""
    wins = []
    for g in (summary.get("response") or {}).get("groups") or []:
        group = g.get("displayName") or "?"
        for b in g.get("buckets") or []:
            kind, sec = QUOTA_WINDOWS.get(
                b.get("window"), (b.get("displayName") or b.get("window") or "?", None))
            rem = float(b.get("remainingFraction") or 0)  # フィールド省略 = 0 (proto3)
            wins.append(window(f"{group} · {kind}", (1 - rem) * 100, parse_reset_time(b.get("resetTime")), sec, sec == 18000))
    wins.sort(key=lambda w: (not w["primary"], w["usedPercent"] is None, -(w["usedPercent"] or 0.0), w["label"]))
    return wins


_AGY_AUTH_KEYWORDS = (
    "not logged in",
    "login",
    "sign in",
    "signin",
    "authenticate",
    "authentication",
    "unauthorized",
    "unauthenticated",
    "credential",
    "token expired",
    "oauth",
    "api key",
    "gemini_api_key",
)

_AGY_UNSUPPORTED_KEYWORDS = (
    "unexpected argument",
    "unknown command",
    "unknown subcommand",
    "unrecognized",
    "invalid choice",
    "no such command",
    "unknown flag",
)


def _is_agy_auth_error(text: str) -> bool:
    msg = (text or "").lower()
    return any(k in msg for k in _AGY_AUTH_KEYWORDS)


def _is_agy_usage_unsupported(returncode: int, stdout: str, stderr: str) -> bool:
    if returncode == 0:
        return False
    msg = f"{stderr}\n{stdout}".lower()
    if _is_agy_auth_error(msg):
        return False
    return any(k in msg for k in _AGY_UNSUPPORTED_KEYWORDS) and ("usage" in msg or "--json" in msg)


def _parse_json_output(stdout: str) -> dict | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and any(
            k in parsed for k in ("command", "groups", "data", "response", "status")
        ):
            return parsed
    return None


def _extract_agy_groups(payload: dict) -> list | None:
    for candidate in (
        ((payload.get("command") or {}).get("data") or {}).get("groups")
        if isinstance(payload.get("command"), dict) and isinstance((payload.get("command") or {}).get("data"), dict)
        else None,
        (payload.get("data") or {}).get("groups") if isinstance(payload.get("data"), dict) else None,
        (payload.get("response") or {}).get("groups") if isinstance(payload.get("response"), dict) else None,
        payload.get("groups"),
    ):
        if isinstance(candidate, list):
            return candidate
    return None


def agy_usage_windows(payload: dict) -> list[UsageWindow]:
    """`agy usage --json` / `agy -p "/usage" --output-format json` の応答を表示用の枠に変換する。"""
    if not isinstance(payload, dict):
        raise FetchError("Antigravity CLI (agy) の出力形式が不正です。", "error")
    status = payload.get("status")
    if status is not None and str(status).upper() not in ("SUCCESS", "OK"):
        diag = " ".join(str(payload.get(k) or "") for k in ("error", "message", "response"))
        if _is_agy_auth_error(diag):
            raise FetchError(
                "Antigravity CLI (agy) の認証が必要です。`agy` でログインしてください。",
                "auth",
                hint=auth_guide_text("google"),
            )
        raise FetchError("Antigravity CLI (agy) から使用量を取得できませんでした。", "error")

    groups = _extract_agy_groups(payload)
    if not groups:
        raise FetchError("Antigravity CLI (agy) から使用量データが得られませんでした。", "error")

    wins = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        group = g.get("name") or g.get("displayName") or g.get("display_name") or "?"
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            win_key = b.get("window")
            kind, sec = QUOTA_WINDOWS.get(
                win_key,
                (b.get("name") or b.get("displayName") or b.get("display_name") or win_key or "?", None),
            )
            raw_rem = b.get("remaining_fraction") if b.get("remaining_fraction") is not None else b.get("remainingFraction")
            used_pct = None
            if raw_rem is not None and not isinstance(raw_rem, bool):
                try:
                    rem = float(raw_rem)
                except (TypeError, ValueError):
                    rem = math.nan
                if math.isfinite(rem):
                    used_pct = (1.0 - rem) * 100.0
            reset_ts = parse_reset_time(b.get("reset_time") or b.get("resetTime"))
            wins.append(window(f"{group} · {kind}", used_pct, reset_ts, sec, sec == 18000))

    if not wins:
        raise FetchError("Antigravity CLI (agy) から使用量データが得られませんでした。", "error")

    wins.sort(key=lambda w: (not w["primary"], w["usedPercent"] is None, -(w["usedPercent"] or 0.0), w["label"]))
    return wins


def _agy_bin_cache_key(bin_path: str) -> tuple[str, int | None]:
    resolved = os.path.realpath(shutil.which(bin_path) or bin_path)
    try:
        return (resolved, os.stat(resolved).st_mtime_ns)
    except OSError:
        return (resolved, None)


def _run_agy_json(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [CFG.agy_bin, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=CFG.http_timeout,
    )


def fetch_google_cli() -> FetchResult:
    cache_key = _agy_bin_cache_key(CFG.agy_bin)
    with _agy_cache_lock:
        use_prompt_only = cache_key in _agy_prompt_fallback_cache
    commands = (
        [["-p", "/usage", "--output-format", "json"]]
        if use_prompt_only
        else [["usage", "--json"], ["-p", "/usage", "--output-format", "json"]]
    )

    proc = None
    for cmd in commands:
        try:
            proc = _run_agy_json(cmd)
        except PermissionError:
            raise FetchError(
                "Antigravity CLI (agy) の実行権限がありません。--agy-bin の指定先を確認してください。",
                "offline",
                hint=auth_guide_text("google"),
            )
        except FileNotFoundError:
            raise FetchError(
                "Antigravity CLI (agy) が見つかりません。",
                "offline",
                hint=auth_guide_text("google"),
            )
        except subprocess.TimeoutExpired:
            raise FetchError(
                "Antigravity CLI (agy) の実行がタイムアウトしました。",
                "offline",
                hint=auth_guide_text("google"),
            )
        except OSError:
            raise FetchError(
                "Antigravity CLI (agy) を起動できませんでした。",
                "offline",
                hint=auth_guide_text("google"),
            )

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        if proc.returncode == 0:
            break

        if cmd == ["usage", "--json"] and _is_agy_usage_unsupported(proc.returncode, stdout, stderr):
            with _agy_cache_lock:
                _agy_prompt_fallback_cache.add(cache_key)
            continue

        if _is_agy_auth_error(f"{stderr}\n{stdout}"):
            raise FetchError(
                "Antigravity CLI (agy) の認証が必要です。`agy` でログインしてください。",
                "auth",
                hint=auth_guide_text("google"),
            )
        err_payload = _parse_json_output(stdout)
        if err_payload is not None:
            agy_usage_windows(err_payload)
        raise FetchError("Antigravity CLI (agy) の実行に失敗しました。", "error")

    assert proc is not None
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    payload = _parse_json_output(stdout)
    if payload is None:
        if _is_agy_auth_error(f"{stderr}\n{stdout}"):
            raise FetchError(
                "Antigravity CLI (agy) の認証が必要です。`agy` でログインしてください。",
                "auth",
                hint=auth_guide_text("google"),
            )
        raise FetchError("Antigravity CLI (agy) の出力を解釈できませんでした。", "error")

    wins = agy_usage_windows(payload)
    return {
        "plan": None,
        "account": None,
        "limitReached": any((w["usedPercent"] or 0) >= 100 for w in wins),
        "windows": wins,
        "source": "Antigravity CLI (agy)",
    }


def fetch_google_app() -> FetchResult:
    servers = antigravity_servers()
    if not servers:
        raise FetchError(
            "Antigravity が起動していません。起動すると Google AI Pro のクォータを取得できます。",
            "offline",
            hint=auth_guide_text("google"),
        )
    ctx = ssl._create_unverified_context()  # localhost の自己署名証明書
    body = {"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "locale": CFG.locale}}
    last_err = None
    data = None
    endpoint = None
    for token, ports in servers:
        for port in ports:
            for scheme in ("https", "http"):
                try:
                    data = http_json(
                        f"{scheme}://{CFG.antigravity_host}:{port}/exa.language_server_pb.LanguageServerService/GetUserStatus",
                        {"X-Codeium-Csrf-Token": token, "Connect-Protocol-Version": "1"},
                        data=body, context=ctx if scheme == "https" else None,
                    )
                    endpoint = (scheme, port, token)
                    break
                except Exception as e:  # noqa: BLE001
                    last_err = e
            if data:
                break
        if data:
            break
    if not data or endpoint is None:
        raise FetchError(f"Antigravity の API に接続できません: {last_err}", "offline")

    us = data.get("userStatus") or {}
    plan = ((us.get("planStatus") or {}).get("planInfo") or {}).get("planName")
    tier = (us.get("userTier") or {}).get("name") if isinstance(us.get("userTier"), dict) else None
    scheme, port, token = endpoint

    # 枠（グループ × 5時間/週間）単位の集計。モデル別クォータは最も厳しい枠しか返さず、
    # 週間枠が厳しいと 5 時間枠が見えなくなるため、こちらを優先する。
    # forceRefresh を付けないと language server 内の古いキャッシュが返る。
    try:
        wins = quota_summary_windows(http_json(
            f"{scheme}://{CFG.antigravity_host}:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary",
            {"X-Codeium-Csrf-Token": token, "Connect-Protocol-Version": "1"},
            data={**body, "forceRefresh": True}, context=ctx if scheme == "https" else None,
        ))
        if wins:
            return {
                "plan": plan or tier or None,
                "account": us.get("email"),
                "limitReached": any((w["usedPercent"] or 0) >= 100 for w in wins),
                "windows": wins,
                "source": "Antigravity ローカル API",
            }
    except Exception as e:  # noqa: BLE001
        log("RetrieveUserQuotaSummary failed, using per-model quota", e)

    # 以下は集計 API が使えない場合のフォールバック（モデル別）
    configs = (us.get("cascadeModelConfigData") or {}).get("clientModelConfigs") or []
    # GetUserStatus のクォータは language server 内のキャッシュで古いことがある。
    # GetCascadeModelConfigData はサーバーから最新値を取り直すので、取れればそちらを使う。
    try:
        fresh = http_json(
            f"{scheme}://{CFG.antigravity_host}:{port}/exa.language_server_pb.LanguageServerService/GetCascadeModelConfigData",
            {"X-Codeium-Csrf-Token": token, "Connect-Protocol-Version": "1"},
            data=body, context=ctx if scheme == "https" else None,
        )
        if fresh.get("clientModelConfigs"):
            configs = fresh["clientModelConfigs"]
    except Exception as e:  # noqa: BLE001
        log("GetCascadeModelConfigData failed, using GetUserStatus quota", e)

    # "Gemini 3.8 Flash (High)" → "Gemini 3.8 Flash" のようにモデルファミリーで集約
    groups: dict[str, dict] = {}
    for m in configs:
        q = m.get("quotaInfo")
        label = m.get("label") or m.get("modelOrAlias", {}).get("model") or "?"
        if not q:
            continue
        fam = re.sub(r"\s*\((High|Medium|Low|Thinking|Fast)\)\s*$", "", label, flags=re.I)
        rem = q.get("remainingFraction")
        rem = 0.0 if rem is None else float(rem)  # フィールド省略 = 0 (proto3)
        reset = parse_reset_time(q.get("resetTime"))
        g = groups.setdefault(fam, {"remaining": 1.0, "reset": reset})
        if rem < g["remaining"]:
            g["remaining"] = rem
        if reset and (g["reset"] is None or reset < g["reset"]):
            g["reset"] = reset

    t = now_ts()
    wins = []
    for fam, g in groups.items():
        reset = g["reset"]
        # 5h 枠のモデルはリセットまで 5h 以内、それ以外（週次など）は 5h 超
        is_5h = reset is not None and (reset - t) <= 5 * 3600 + 120
        wins.append({
            **window(fam, (1 - g["remaining"]) * 100, reset, 18000 if is_5h else None, is_5h),
            "kind": "5時間" if is_5h else "長期",
        })
    wins.sort(key=lambda w: (not w["primary"], -(w["usedPercent"] or 0), w["label"]))
    return {
        "plan": plan or tier or None,
        "account": us.get("email"),
        "limitReached": any((w["usedPercent"] or 0) >= 100 for w in wins if w["primary"]),
        "windows": wins,
        "perModel": True,
        "source": "Antigravity ローカル API",
    }


def _combine_google_errors(cli_err: FetchError, app_err: FetchError) -> FetchError:
    if "auth" in (cli_err.kind, app_err.kind):
        return FetchError(
            "Antigravity (agy CLI / App) の認証が必要です。`agy` でログインするか、Antigravity アプリを起動してログインしてください。",
            "auth",
            hint=auth_guide_text("google"),
        )
    if cli_err.kind == "offline" and app_err.kind == "offline":
        return FetchError(
            "Antigravity CLI (agy) が利用できず、Antigravity アプリも起動していません。`agy` を導入してログインするか、Antigravity アプリを起動してください。",
            "offline",
            hint=auth_guide_text("google"),
        )
    if "rate_limit" in (cli_err.kind, app_err.kind):
        return FetchError(
            "Antigravity の使用量取得がレート制限中です。しばらく待って再取得してください。",
            "rate_limit",
        )
    return FetchError(
        f"{cli_err}（Antigravity アプリへのフォールバックにも失敗しました）",
        "error",
        hint=auth_guide_text("google"),
    )


def fetch_google() -> FetchResult:
    if CFG.google_source == "cli":
        return fetch_google_cli()
    if CFG.google_source == "app":
        return fetch_google_app()
    try:
        return fetch_google_cli()
    except FetchError as cli_err:
        log("agy CLI failed, falling back to Antigravity App RPC:", cli_err.kind)
        try:
            return fetch_google_app()
        except FetchError as app_err:
            raise _combine_google_errors(cli_err, app_err) from app_err


# --------------------------------------------------------------------------- 集約
PROVIDERS = [
    ("chatgpt", "ChatGPT", fetch_chatgpt),
    ("claude", "Claude", fetch_claude),
    ("google", "Google AI Pro", fetch_google),
]


def enabled_providers():
    return [p for p in PROVIDERS if p[0] in CFG.providers]
_lock = threading.Lock()
_mem_cache: dict = {}


def load_disk_cache() -> dict:
    """前回成功値を読む。壊れたキャッシュで取得全体が止まらないよう、不正な要素は捨てる。"""
    try:
        d = json.loads(CFG.cache_file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    providers = d.get("providers") if isinstance(d, dict) else None
    if not isinstance(providers, list):
        return {}
    return {"providers": [p for p in providers if isinstance(p, dict) and isinstance(p.get("id"), str)]}


def _write_private(path: Path, d: dict) -> bool:
    """所有者だけが読める JSON を置換方式で書く。失敗してもログに残すだけで、取得は止めない。"""
    import tempfile
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".last-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, path)
        tmp = None
        return True
    except Exception as e:  # noqa: BLE001
        log("cache save failed", e)
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def save_disk_cache(d: dict):
    _write_private(CFG.cache_file, d)


def _pause_file(pid: str) -> Path:
    # サービスごとに分け、複数のプロセスが別のサービスの記録を上書きし合わないようにする
    return CFG.cache_dir / f"rate-limit-{pid}.json"


def load_pause(pid: str) -> tuple[int, float]:
    """(429 の連続回数, 次に取得してよい時刻)。記録がないか壊れていれば (0, 0.0)。"""
    if pid in _rate_limits:  # ファイルに書けなかったときだけ入る
        return _rate_limits[pid]
    try:
        d = json.loads(_pause_file(pid).read_text(encoding="utf-8"))
        count, until = int(d["count"]), float(d["until"])
    except Exception:
        return 0, 0.0
    # 時計が戻った場合や壊れた値で、いつまでも取得が止まらないようにする
    if count < 1 or not until <= now_ts() + RATE_LIMIT_PAUSE_MAX:
        return 0, 0.0
    return count, until


def save_pause(pid: str, count: int, until: float) -> None:
    if _write_private(_pause_file(pid), {"count": count, "until": until}):
        _rate_limits.pop(pid, None)
    else:
        _rate_limits[pid] = (count, until)


def clear_pause(pid: str) -> None:
    _rate_limits.pop(pid, None)
    try:
        _pause_file(pid).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log("pause clear failed", e)


def fetch_with_pause(pid: str, fn) -> FetchResult:
    """fn() を呼ぶ。429 のあとは、待ち時間が過ぎるまで上流に問い合わせない（force でも同じ）。

    記録は cache_dir に置き、exporter・MCP サーバー・CLI で共有する。
    """
    count, until = load_pause(pid)
    if now_ts() < until:
        at = datetime.fromtimestamp(until).strftime("%H:%M")
        raise FetchError(f"レート制限のため取得を休止中です。{at} 以降に再取得します。", "rate_limit")
    try:
        result = fn()
    except FetchError as e:
        if e.kind == "rate_limit":
            pause = max(RATE_LIMIT_PAUSES[min(count, len(RATE_LIMIT_PAUSES) - 1)], e.retry_after or 0.0)
            pause = min(pause, RATE_LIMIT_PAUSE_MAX)
            save_pause(pid, count + 1, now_ts() + pause)
            log(f"{pid}: rate limited, pausing for {pause:.0f}s (Retry-After: {e.retry_after})")
        raise
    clear_pause(pid)
    return result


def _is_fresh(p) -> bool:
    """前回の成功から min_fetch_interval 以内なら True。時計が戻って未来の時刻になった値は使わない。"""
    if p.get("status") != "ok" or not isinstance(p.get("windows"), list):
        return False
    fetched = parse_iso(p.get("fetchedAt"))
    return fetched is not None and 0 <= now_ts() - fetched < CFG.min_fetch_interval


def snapshot(force: bool = False) -> Snapshot:
    """全サービスの使用量を返す。force でなければ、exporter など別プロセスが取得した新しい値も使い回す。"""
    global _mem_cache
    with _lock:
        if not force and _mem_cache and now_ts() - _mem_cache.get("_ts", 0) < min(CFG.min_fetch_interval, SNAPSHOT_REUSE):
            return _mem_cache["data"]
        prev = {p["id"]: p for p in (load_disk_cache().get("providers") or [])}
        # ディスクに書けないときも、このプロセスの成功値を使い回す
        mem = {p["id"]: p for p in _mem_cache["data"]["providers"]} if _mem_cache else {}

        def run(item) -> ProviderResult:
            pid, name, fn = item
            if not force:
                for cached in (prev.get(pid), mem.get(pid)):
                    if cached and _is_fresh(cached):
                        return cached
            res: ProviderResult = {"id": pid, "name": name, "status": "ok", "fetchedAt": iso(now_ts())}
            try:
                return {**res, **fetch_with_pause(pid, fn)}
            except FetchError as e:
                res["status"] = e.kind
                res["error"] = str(e)
                hint = e.hint or (auth_guide_text(pid) if e.kind in ("auth", "offline") else None)
                if hint:
                    res["hint"] = hint
                guide = AUTH_GUIDES.get(pid)
                if guide and e.kind in ("auth", "offline"):
                    res["loginCommand"] = guide["loginCommand"]
            except Exception as e:  # noqa: BLE001
                res["status"] = "error"
                res["error"] = f"{type(e).__name__}: {e}"
            # 失敗時は前回成功値を「古いデータ」として添える
            old = prev.get(pid)
            if old and old.get("windows"):
                res["stale"] = {"windows": old["windows"], "plan": old.get("plan"), "account": old.get("account"),
                                "fetchedAt": old.get("fetchedAt"), "perModel": old.get("perModel")}
            return res

        items = enabled_providers()
        if not items:
            results = []
        else:
            with ThreadPoolExecutor(max_workers=len(items)) as ex:
                results = list(ex.map(run, items))

        # 成功分だけディスクキャッシュを更新
        merged = []
        for r in results:
            if r["status"] == "ok":
                merged.append(r)
            elif r["id"] in prev:
                merged.append(prev[r["id"]] if prev[r["id"]].get("status") == "ok" else r)
        # --providers で絞った実行が、共有キャッシュからほかのサービスの前回値を消さないようにする
        fetched_ids = {r["id"] for r in results}
        merged.extend(p for pid, p in prev.items() if pid not in fetched_ids and pid in ALL_PROVIDERS)
        save_disk_cache({"providers": merged})

        data: Snapshot = {"generatedAt": iso(now_ts()), "providers": results}
        _mem_cache = {"_ts": now_ts(), "data": data}
        return data


def parse_email_overrides(items: list[str] | None) -> dict[str, str]:
    valid = {pid for pid, _, _ in PROVIDERS}
    overrides: dict[str, str] = {}
    for raw in items or []:
        if "=" not in raw:
            raise ValueError(
                f"--email の形式が不正です: {raw!r}（例: --email chatgpt=you@example.com）"
            )
        pid, addr = raw.split("=", 1)
        pid = pid.strip().lower()
        addr = addr.strip()
        if pid not in valid:
            raise ValueError(
                f"未知の provider です: {pid!r}（利用可能: {', '.join(sorted(valid))}）"
            )
        if not addr:
            raise ValueError(f"--email の値が空です: {raw!r}")
        overrides[pid] = addr
    return overrides


def apply_account_policy(
    data: Mapping[str, Any],
    include_email: bool | None = None,
    account_overrides: dict[str, str] | None = None,
) -> dict:
    """プライバシー配慮のため account (メールアドレス) の公開可否と上書きを適用する。"""
    if include_email is None:
        include_email = CFG.include_email
    overrides = account_overrides or {}
    providers = []
    for p in data.get("providers") or []:
        np = dict(p)
        pid = np.get("id")
        if pid in overrides:
            np["account"] = overrides[pid]
        elif not include_email:
            np["account"] = None
        if isinstance(np.get("stale"), dict):
            st = dict(np["stale"])
            if pid in overrides:
                st["account"] = overrides[pid]
            elif not include_email:
                st["account"] = None
            np["stale"] = st
        providers.append(np)
    return {**data, "providers": providers}


def auth_status(data: dict) -> dict:
    """各プロバイダの認証状態とログイン手順を構造化して返す。"""
    items = []
    for p in data.get("providers") or []:
        pid = p.get("id")
        guide = AUTH_GUIDES.get(pid) or {}
        st = p.get("status")
        entry = {
            "id": pid,
            "name": p.get("name"),
            "status": st,
            "authenticated": st == "ok",
            "fetchedAt": p.get("fetchedAt"),
        }
        if st != "ok":
            entry["error"] = p.get("error")
            if p.get("hint"):
                entry["hint"] = p["hint"]
            if guide.get("loginCommand"):
                entry["loginCommand"] = guide["loginCommand"]
            if guide.get("steps"):
                entry["steps"] = list(guide["steps"])
        items.append(entry)
    return {
        "generatedAt": data.get("generatedAt"),
        "allOk": all(x["authenticated"] for x in items),
        "providers": items,
    }


def format_auth_report(data: dict) -> str:
    """人間が読める形式で認証状態とログイン手順を返す。"""
    st = auth_status(data)
    lines = ["AI Usage Dashboard 認証チェック"]
    for p in st["providers"]:
        if p["authenticated"]:
            lines.append(f"  [OK] {p['name']}")
            continue
        label = {"auth": "要ログイン", "offline": "未起動/オフライン", "rate_limit": "レート制限"}.get(
            p["status"], "エラー"
        )
        lines.append(f"  [{label}] {p['name']}: {p.get('error') or p['status']}")
        if p.get("loginCommand"):
            lines.append(f"    コマンド: {p['loginCommand']}")
        for step in p.get("steps") or []:
            lines.append(f"    - {step}")
        if not p.get("steps") and p.get("hint"):
            lines.append(f"    - {p['hint']}")
    return "\n".join(lines)


def render_dashboard_html(data: dict, manifest: dict | None = None) -> str:
    """dashboard.html にスナップショット JSON（および任意の GooseApp manifest）を埋め込んで返す。"""
    snap = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = ui_html()
    parts = []
    if manifest is not None:
        parts.append(
            '  <script type="application/ld+json">\n'
            + json.dumps(manifest, ensure_ascii=False, indent=2)
            + "\n  </script>\n"
        )
    parts.append(f'  <script type="application/json" id="usage-snapshot">{snap}</script>\n</head>')
    if html.count("</head>") != 1:
        raise ValueError("dashboard.html must contain exactly one </head> tag")
    return html.replace("</head>", "".join(parts))


def summary_text(d: dict) -> str:
    lines = ["AI 使用量（5時間ウィンドウ）"]
    for p in d["providers"]:
        if p["status"] != "ok":
            lines.append(f"- {p['name']}: 取得失敗 — {p.get('error')}")
            continue
        prim = [w for w in p["windows"] if w.get("primary")]
        if not prim:
            lines.append(f"- {p['name']}: 5時間枠なし")
            continue
        multi = p.get("perModel") or len(prim) > 1
        for w in prim[:4]:
            label = f"{p['name']} / {w['label']}" if multi else p["name"]
            pct = "不明" if w.get("usedPercent") is None else f"{w['usedPercent']:.0f}% 使用"
            reset = f", リセット {w['resetsAt']}" if w.get("resetsAt") else ""
            lines.append(f"- {label}: {pct}{reset}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- MCP (JSON-RPC over stdio)
def ui_html() -> str:
    return (HERE / "dashboard.html").read_text(encoding="utf-8")


TOOLS = [
    {
        "name": "get_ai_usage",
        "title": "AI 使用量を取得",
        "description": "ChatGPT (Codex) / Claude / Google AI Pro (Antigravity) の 5 時間ウィンドウおよび週間の使用率とリセット時刻を取得し、ダッシュボードを表示する。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "description": "キャッシュ(5分)を無視して再取得する。レート制限を招くため、最新値が必要なときだけ使う"}
            },
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
        "_meta": {"ui": {"resourceUri": UI_URI}, "ui/resourceUri": UI_URI},
    }
]

RESOURCE_META = {
    "window": {"width": 1120, "height": 880, "resizable": True},
    "ui": {"prefersBorder": False},
}


def handle(method: str, params: dict):
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": SERVER_NAME, "title": "AI Usage Dashboard", "version": SERVER_VERSION},
            "instructions": "get_ai_usage で ChatGPT / Claude / Google AI Pro の 5 時間使用量を取得できる。",
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        if name != "get_ai_usage":
            raise ValueError(f"unknown tool: {name}")
        d = apply_account_policy(snapshot(force=bool((params.get("arguments") or {}).get("force"))),
                                 account_overrides=ACCOUNT_OVERRIDES)
        return {"content": [{"type": "text", "text": summary_text(d)}], "structuredContent": d,
                "_meta": {"ui": {"resourceUri": UI_URI}, "ui/resourceUri": UI_URI}}
    if method == "resources/list":
        return {"resources": [{
            "uri": UI_URI,
            "name": "AI Usage Dashboard",
            "description": "ChatGPT / Claude / Google AI Pro の 5 時間ウィンドウ使用量ダッシュボード",
            "mimeType": "text/html;profile=mcp-app",
            "_meta": RESOURCE_META,
        }]}
    if method == "resources/read":
        if params.get("uri") != UI_URI:
            raise ValueError("resource not found")
        return {"contents": [{
            "uri": UI_URI,
            "mimeType": "text/html;profile=mcp-app",
            "text": ui_html(),
            "_meta": RESOURCE_META,
        }]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "prompts/list":
        return {"prompts": []}
    raise KeyError(method)


_out_lock = threading.Lock()
ACCOUNT_OVERRIDES: dict = {}


def send(msg: dict):
    with _out_lock:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def process(msg: dict):
    mid = msg.get("id")
    method = msg.get("method")
    if method is None or mid is None:
        return  # notification / response は無視
    try:
        send({"jsonrpc": "2.0", "id": mid, "result": handle(method, msg.get("params") or {})})
    except KeyError:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    except Exception as e:  # noqa: BLE001
        log("error", method, e)
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})


def build_parser():
    import argparse

    ap = argparse.ArgumentParser(
        description="AI Usage Dashboard: MCP サーバー (stdio) / CLI。引数なしで MCP サーバーとして動く。")
    ap.add_argument("--print", dest="do_print", action="store_true", help="最新スナップショットを JSON で出力")
    ap.add_argument("--cached", action="store_true",
                    help="--print と併用。--min-fetch-interval 秒以内に取得した値があれば、上流に問い合わせずに使う")
    ap.add_argument("--check-auth", action="store_true", help="各サービスの認証状態とログイン手順を表示")
    ap.add_argument(
        "--email",
        action="append",
        metavar="PROVIDER=ADDRESS",
        help="プロバイダ別の表示メールアドレスを上書き (chatgpt|claude|google)",
    )
    add_config_args(ap)
    return ap


def main(argv=None):
    global ACCOUNT_OVERRIDES
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cached and not args.do_print:
        ap.error("--cached は --print と併用してください")
    try:
        configure(config_from_args(args))
        ACCOUNT_OVERRIDES = parse_email_overrides(args.email)
    except ValueError as e:
        ap.error(str(e))
    if args.check_auth:
        d = snapshot(force=True)
        print(format_auth_report(d))
        sys.exit(0 if auth_status(d)["allOk"] else 1)
    if args.do_print:
        d = apply_account_policy(snapshot(force=not args.cached), account_overrides=ACCOUNT_OVERRIDES)
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    serve()


def serve():
    pool = ThreadPoolExecutor(max_workers=4)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        for m in msg if isinstance(msg, list) else [msg]:
            pool.submit(process, m)
    pool.shutdown(wait=True)  # 標準入力が閉じても、処理中の応答は返し切る


if __name__ == "__main__":
    main()
