#!/usr/bin/env python3
"""部署后清理 Cloudflare 首页 HTML 边缘缓存。

首页只在 Cloudflare 边缘缓存 60 秒（Cache Rule: edge-cache homepage HTML 60s），
浏览器仍是 no-cache。正常发版等 60 秒也会自动过期；想立即生效就在这里主动 purge。

用法：
    python tools/purge_cf_html.py                 # 清 / 和 /index.html
    python tools/purge_cf_html.py --dry-run       # 只打印，不调用 API
    python tools/purge_cf_html.py --url https://zq168ai.com/foo.html

Token 读取顺序：CLOUDFLARE_API_TOKEN 环境变量 → ~/.cloudflare/zq168ai.token。
Zone ID 可用 CF_ZONE_ID 覆盖。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.request

DEFAULT_ZONE = "e8b43063a9f0d8c65c078cef0a3a891f"
DEFAULT_TOKEN_FILE = "~/.cloudflare/zq168ai.token"
DEFAULT_URLS = ["https://zq168ai.com/", "https://zq168ai.com/index.html"]


def _token() -> str:
    token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if token:
        return token
    p = pathlib.Path(os.environ.get("CF_TOKEN_FILE", DEFAULT_TOKEN_FILE)).expanduser()
    if not p.is_file():
        raise SystemExit(f"找不到 Cloudflare token：{p}")
    token = p.read_text().strip()
    if not token:
        raise SystemExit(f"Cloudflare token 为空：{p}")
    return token


def main() -> int:
    ap = argparse.ArgumentParser(description="Purge Cloudflare HTML edge cache")
    ap.add_argument("--url", action="append", dest="urls",
                    help="要清理的完整 URL，可重复；默认清首页")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    urls = args.urls or DEFAULT_URLS
    zone = (os.environ.get("CF_ZONE_ID") or DEFAULT_ZONE).strip()
    if args.dry_run:
        print(json.dumps({"zone": zone, "files": urls}, ensure_ascii=False, indent=2))
        return 0

    body = json.dumps({"files": urls}).encode()
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache",
        data=body,
        headers={
            "Authorization": f"Bearer {_token()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.load(resp)
    except Exception as e:
        print(f"purge 失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if not data.get("success"):
        print(json.dumps(data, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(f"purged: {', '.join(urls)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
