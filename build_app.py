#!/usr/bin/env python3
"""Apps 画面用の ai-usage-dashboard.html を、最新の使用量スナップショット入りで書き出す。"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server  # noqa: E402

DEFAULT_OUT = Path.home() / ".local/share/goose/apps/ai-usage-dashboard.html"
MANIFEST = {
    "@context": "urn:goose.ai:schema",
    "@type": "GooseApp",
    "name": "ai-usage-dashboard",
    "description": "ChatGPT / Claude / Google AI Pro の 5 時間ウィンドウ使用量ダッシュボード",
    "width": 1360,
    "height": 860,
    "resizable": True,
}


def write_app_html(data: dict, out_path: Path = DEFAULT_OUT) -> Path:
    html = server.render_dashboard_html(data, manifest=MANIFEST)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out_path.parent, prefix=".ai-usage-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(html)
    os.chmod(tmp, 0o644)
    os.replace(tmp, out_path)
    return out_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="Goose Apps 用の ai-usage-dashboard.html を生成")
    ap.add_argument("--out", default=os.environ.get("AI_USAGE_APP_OUT", str(DEFAULT_OUT)),
                    help=f"出力先パス（環境変数 AI_USAGE_APP_OUT。既定: {DEFAULT_OUT}）")
    ap.add_argument(
        "--email",
        action="append",
        metavar="PROVIDER=ADDRESS",
        help="プロバイダ別の表示メールアドレスを上書き (chatgpt|claude|google)",
    )
    server.add_config_args(ap)
    args = ap.parse_args(argv)
    try:
        server.configure(server.config_from_args(args))
        overrides = server.parse_email_overrides(args.email)
    except ValueError as e:
        ap.error(str(e))
    d = server.apply_account_policy(server.snapshot(force=True), account_overrides=overrides)
    out = write_app_html(d, Path(args.out).expanduser())
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
