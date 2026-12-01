#!/usr/bin/env python3
"""privacy_scan.py — 本仓库的开源扫描闸门。

机制全开、实例零开：仓库里只放机制，真实姓名 / 网名 / chat_id / 个人绝对路径 /
邮箱 / 手机号 / 密钥一律不进 git。本脚本就是那道闸门，命中即 exit 1。

用法::

    python3 scripts/privacy_scan.py
    python3 scripts/privacy_scan.py --root . --wordlist /abs/path/to/words.txt
    python3 scripts/privacy_scan.py --json

词表（姓名 / 网名 / 学校 / 城市 / 内部仓库名等业务词）**不进仓库**：用 ``--wordlist``
或环境变量 ``PERSONA_SCAN_WORDLIST`` 指向仓库外的文件，每行一个词，``#`` 开头为注释。
词表按「不分大小写的子串」匹配（中文里 ``\\b`` 无效，见 docs/PACKAGING.md）。

白名单（``ALLOW``）：占位符与 RFC 2606 保留域名不算命中，例如 ``<abs>``、
``oc_xxxx``、保留域名下的示例地址、``127.0.0.1``。白名单只豁免**规则命中片段**，
不整行豁免，避免把真实值藏在占位符同一行里蒙混过关。

退出码：0 = 零命中；1 = 有命中；2 = 用法错误（词表不存在等）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".venv", "venv", "env", "node_modules", "dist", "build", ".idea", ".vscode",
}
MAX_BYTES = 4 * 1024 * 1024

# (规则名, 正则, 该规则的额外白名单)
# 一律用 lookaround，不用 \b：中文字符属 \w，中英交界处没有 word boundary。
RULES = [
    ("chat_id", re.compile(r"(?<![0-9A-Za-z])(?:oc|ou|on|om)_[0-9a-fA-F]{16,}"), ()),
    ("open_id", re.compile(r"(?<![0-9A-Za-z])(?:ou|on)_[0-9a-fA-F]{16,}"), ()),
    ("email", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), ()),
    ("phone_cn", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), ()),
    ("id_card", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), ()),
    ("ipv4", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), ()),
    ("win_abs_path", re.compile(r"(?<![0-9A-Za-z])[A-Za-z]:[\\/][^\s\"'<>|]{1,200}"), ()),
    ("posix_home", re.compile(r"/(?:mnt/[a-z]|root|home|Users)/[^\s\"'<>|]{1,200}"), ()),
    ("api_key", re.compile(r"(?<![0-9A-Za-z])sk-[A-Za-z0-9_-]{16,}"), ()),
    ("github_token", re.compile(r"(?<![0-9A-Za-z])gh[pousr]_[A-Za-z0-9]{20,}"), ()),
    ("cloud_ak", re.compile(r"(?<![0-9A-Za-z])(?:LTAI[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16})"), ()),
    ("private_key", re.compile(r"BEGIN (?:RSA |OPENSSH |EC |PGP |ENCRYPTED )?PRIVATE KEY"), ()),
    ("conn_string", re.compile(r"(?i)(?:mysql|mariadb|postgres(?:ql)?|redis|mongodb(?:\+srv)?)://[^\s\"'<>]+"), ()),
    ("secret_assign", re.compile(
        r"(?i)(?:api[_-]?key|access[_-]?key|secret[_-]?key|secret|password|passwd|token|appsecret)"
        r"\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{8,}"), ()),
]

# 占位符白名单：命中片段整体形如占位符时豁免
ALLOW_FRAGMENT = [
    re.compile(r"(?i)^(?:x{3,}|\*{3,}|\.{3,}|-{3,}|_{3,})$"),
    re.compile(r"^<[^<>]{1,64}>$"),
    re.compile(r"^\$\{[^}]{1,64}\}$"),
    re.compile(r"(?i)^(?:oc|ou|on|om)_x{4,}$"),
    re.compile(r"(?i)^(?:sk|ghp|gho|LTAI)-?x{4,}$"),
    re.compile(r"(?i)^(?:your|example|placeholder|replace|redacted|todo|dummy)[-_a-z0-9]*$"),
    re.compile(r"(?i)^[a-z0-9._%+-]+@(?:example\.(?:com|org|net)|localhost)$"),
    re.compile(r"^(?:0\.0\.0\.0|127\.0\.0\.1|255\.255\.255\.255)$"),
    re.compile(r"^/abs(?:/|$)|^/(?:path|path/to)/|^<abs"),
]

DEFAULT_WORDLIST_HINT = "PERSONA_SCAN_WORDLIST"


def _mask(text: str) -> str:
    """命中片段打码后再输出，避免扫描报告自己成为泄露源。"""
    if len(text) <= 6:
        return text[:1] + "***"
    return text[:3] + "***" + text[-2:]


def _iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                if p.is_symlink() or p.stat().st_size > MAX_BYTES:
                    continue
            except OSError:
                continue
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            yield p, raw.decode("utf-8", errors="replace")


def _allowed(fragment: str, extra) -> bool:
    for pat in extra:
        if pat.search(fragment):
            return True
    return any(pat.search(fragment) for pat in ALLOW_FRAGMENT)


def scan(root: Path, words: list[str]) -> list[dict]:
    hits: list[dict] = []
    for path, text in _iter_files(root):
        rel = path.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pat, extra in RULES:
                for m in pat.finditer(line):
                    frag = m.group(0)
                    if _allowed(frag, extra):
                        continue
                    hits.append({
                        "file": rel, "line": lineno, "rule": name,
                        "match": _mask(frag),
                    })
            low = line.lower()
            for w in words:
                if w in low:
                    hits.append({
                        "file": rel, "line": lineno, "rule": "wordlist",
                        "match": _mask(w),
                    })
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="仓库个人信息扫描闸门（命中即 exit 1）")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]),
                    help="仓库根目录，默认取脚本上一级")
    ap.add_argument("--wordlist", default=os.environ.get(DEFAULT_WORDLIST_HINT, ""),
                    help="仓库外的词表文件（姓名/网名等），每行一个词")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"用法错误：--root 不是目录：{root}", file=sys.stderr)
        return 2

    words: list[str] = []
    if args.wordlist:
        wl = Path(args.wordlist).expanduser()
        if not wl.is_file():
            print(f"用法错误：词表不存在：{wl}", file=sys.stderr)
            return 2
        for line in wl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                words.append(line.lower())

    hits = scan(root, words)
    files = sum(1 for _ in _iter_files(root))
    # 报告里的 root 用相对形式：同一个命令在任何机器上输出一致，也不会把本机路径写进文档
    shown = "." if root == Path.cwd().resolve() else root.as_posix()

    if args.json:
        print(json.dumps({"root": shown, "files": files,
                          "rules": len(RULES), "wordlist": len(words),
                          "hits": hits}, ensure_ascii=False, indent=2))
    else:
        print(f"privacy_scan: root={shown}")
        print(f"privacy_scan: files={files} rules={len(RULES)} wordlist={len(words)}")
        for h in hits:
            print(f"{h['file']}:{h['line']}: [{h['rule']}] {h['match']}")
        print(f"privacy_scan: hits={len(hits)} -> {'FAIL' if hits else 'PASS'}")

    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
