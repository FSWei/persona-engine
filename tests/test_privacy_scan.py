#!/usr/bin/env python3
"""扫描闸门的自检：证明 privacy_scan.py 真的会抓，且不误报占位符。

只有「扫描器能抓住真东西」时，仓库里的「0 命中」才有意义。夹具全部在 tempdir 里
运行时拼出来——仓库里不留任何假敏感串，否则扫描器会先抓仓库自己。

用法：``python3 tests/test_privacy_scan.py``（也可被 pytest 收集）。
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "scripts" / "privacy_scan.py"

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"FAIL {name}{(' :: ' + detail) if detail else ''}")
    _ok += 1
    print(f"PASS {name}{(' :: ' + detail) if detail else ''}")


def load_scanner():
    spec = importlib.util.spec_from_file_location("privacy_scan_under_test", SCANNER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# 假样本运行时拼接，避免本文件自己命中规则
LEAKY = [
    ("chat_id", "oc_" + "0123456789abcdef" * 2),
    ("phone_cn", "138" + "0013" + "8000"),
    ("email", "zhangsan" + "@" + "corp.cn"),
    ("win_abs_path", "C" + ":" + "/op" + "t/persona-archive"),
    ("posix_home", "/Us" + "ers/someone/persona"),
    ("api_key", "sk-" + "abcdefghijklmnopqrstuvwx"),
    ("ipv4", "203" + ".0.113.9"),
]
PLACEHOLDER = [
    "oc_" + "x" * 32,
    "you" + "@" + "example.com",
    "/abs" + "/path/to/archive",
    "127" + ".0.0.1",
    "<your" + "-token>",
]
WL_WORD = "acme" + "-corp"


def main() -> int:
    scanner = load_scanner()
    tmp = Path(tempfile.mkdtemp(prefix="persona-scan-selftest-"))
    try:
        repo = tmp / "repo"
        repo.mkdir()
        (repo / "leaky.py").write_text(
            "\n".join(f"V = {v!r}" for _rule, v in LEAKY) + "\n", encoding="utf-8")
        (repo / "safe.py").write_text(
            "\n".join(f"V = {v!r}" for v in PLACEHOLDER) + "\n", encoding="utf-8")
        (repo / "words.py").write_text(f'NAME = "{WL_WORD}"\n', encoding="utf-8")

        # 1) 真身样本：每条规则都必须触发
        hits = scanner.scan(repo, [])
        got = {(h["file"], h["rule"]) for h in hits}
        want = {("leaky.py", rule) for rule, _v in LEAKY}
        check("rules_fire", got == want,
              f"漏报 {sorted(want - got)} / 多报 {sorted(got - want)}")

        # 2) 占位符样本：白名单必须全部豁免
        check("placeholders_allowed", not [h for h in hits if h["file"] == "safe.py"],
              f"{len(PLACEHOLDER)} 个占位符 0 命中")

        # 3) 仓库外词表：业务词（姓名/网名）也必须能抓到
        wl = scanner.scan(repo, [WL_WORD])
        check("wordlist_fires", any(h["rule"] == "wordlist" and h["file"] == "words.py" for h in wl),
              "词表命中 words.py")

        # 4) 命中片段必须打码，报告自己不能成为泄露源
        masked = all("*" in h["match"] for h in hits)
        check("masked_output", masked, "命中片段已打码")

        # 5) 退出码契约：命中 exit 1 / 干净 exit 0（输出吞掉，保持自检 stdout 干净）
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_dirty = scanner.main(["--root", str(repo)])
            clean = tmp / "clean"
            clean.mkdir()
            (clean / "ok.py").write_text("V = 1\n", encoding="utf-8")
            rc_clean = scanner.main(["--root", str(clean)])
        check("exit_codes", rc_dirty == 1 and rc_clean == 0,
              f"dirty={rc_dirty} clean={rc_clean}")

        print(f"privacy-scan-selftest: FAIL=0 PASS={_ok}")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_privacy_scan_selftest() -> None:
    """pytest 入口。"""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
