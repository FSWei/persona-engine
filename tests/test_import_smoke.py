#!/usr/bin/env python3
"""import 冒烟：不连网关、不连 state.db、不发任何 LLM 请求。

做法：把 ``__init__.py`` 复制到临时目录再 import——这样插件在真实布局里会写的
``state/`` ``logs/`` 只落在 tempdir，仓库保持干净；同时用 ``skill_dir`` 配置项把
档案输出也指到 tempdir。

覆盖项（每条都会打印 PASS）：
  1. import guard：模块能加载（无 Hermes 也能 import，内部 Hermes 依赖全在 try 里）
  2. 文档/代码一致性：config.example.json 的每个键都在 DEFAULTS 里
  3. hook 注册契约：register(ctx) 注册 pre_llm_call + /persona 命令
  4. 作用域闸门：chat_id 不在 chat_ids 时 hook 返回 None（不注入引导）
  5. 降级：没有 state.db 时 settle 直接返回「没有新内容可沉淀」，不抛异常
  6. 深谈引导：命中 chat_id 后 hook 返回 {"context": ...}
  7. 工作模式：/persona work 后 hook 重新返回 None
  8. 路径参数化：skill_dir 配置生效
  9. 卸载：on_unload 能停掉后台线程

用法：``python3 tests/test_import_smoke.py``（也可被 pytest 收集）。
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SRC = ROOT / "__init__.py"
EXAMPLE = ROOT / "config.example.json"

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"FAIL {name}{(' :: ' + detail) if detail else ''}")
    _ok += 1
    print(f"PASS {name}{(' :: ' + detail) if detail else ''}")


class FakeCtx:
    """只实现插件真正用到的 ctx 面：注册 hook / 命令、卸载、软依赖探测。"""

    def __init__(self) -> None:
        self.hooks: dict = {}
        self.commands: dict = {}
        self.unload_handlers: list = []
        self.llm = None  # 冒烟里任何 LLM 调用都应当是不可达的

    def register_hook(self, name, fn):
        self.hooks[name] = fn

    def register_command(self, name, fn, description="", args_hint=""):
        self.commands[name] = (fn, description, args_hint)

    def on_unload(self, fn):
        self.unload_handlers.append(fn)

    def has_plugin(self, name):
        return False

    def dispatch_tool(self, *args, **kwargs):
        raise AssertionError("smoke test must not dispatch tools")


def load_plugin(tmp: Path):
    plugin_dir = tmp / "plugin"
    plugin_dir.mkdir()
    shutil.copy2(PLUGIN_SRC, plugin_dir / "__init__.py")
    cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    cfg.pop("_comment", None)
    cfg["chat_ids"] = ["chat-smoke-0001"]
    cfg["skill_dir"] = str(tmp / "archive")
    (plugin_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("persona_engine_smoke", plugin_dir / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod, cfg


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="persona-smoke-"))
    mod = None
    try:
        # 1) import guard
        mod, cfg = load_plugin(tmp)
        check("import_guard", mod is not None, "模块加载成功（无网关/无 Hermes 运行环境）")

        # 2) 文档 ↔ 代码：示例配置的键必须真的被代码认识
        unknown = sorted(k for k in cfg if k not in mod.DEFAULTS)
        check("config_keys_known", not unknown, f"config.example.json 键 ⊆ DEFAULTS（未知键 {unknown}）")
        check("prompt_loaded", "facts" in mod.PROMPT and "identity_changes" in mod.PROMPT,
              "PROMPT 模板含 facts / identity_changes 字段")

        # 3) 作用域闸门：未命中 chat_ids 时不注入
        ctx = FakeCtx()
        mod.register(ctx)
        check("hook_registered", "pre_llm_call" in ctx.hooks, "注册 pre_llm_call")
        check("command_registered", "persona" in ctx.commands, "注册 /persona 命令")
        check("hook_out_of_scope", ctx.hooks["pre_llm_call"]() is None,
              "chat_id 不在 chat_ids → 返回 None")

        # 4) 降级：没有 state.db 也不炸
        check("settle_no_db", mod._settle(ctx, "sess-smoke") == "没有新内容可沉淀。",
              "缺 state.db → 直接返回，无异常")

        # 5) 进作用域后用假 session env 驱动 hook（不起网关）
        mod._session_env = lambda key: {
            "HERMES_SESSION_CHAT_ID": "chat-smoke-0001",
            "HERMES_SESSION_ID": "sess-smoke-0001",
        }.get(key, "")
        out = ctx.hooks["pre_llm_call"]()
        check("hook_in_scope", isinstance(out, dict) and "人格分析模式" in out.get("context", ""),
              "命中 chat_id → 返回 {'context': 人格分析引导}")

        # 6) 路径参数化
        check("skill_dir_override", mod._skill_dir() == Path(cfg["skill_dir"]),
              "config.skill_dir 覆盖默认档案目录")

        # 7) 工作模式压掉深谈引导
        persona = ctx.commands["persona"][0]
        check("cmd_work", "工作模式" in persona("work"), "/persona work 成功")
        check("hook_work_mode", ctx.hooks["pre_llm_call"]() is None, "工作模式下 hook 返回 None")
        check("cmd_talk", "深谈" in persona("talk"), "/persona talk 恢复")
        check("hook_back", isinstance(ctx.hooks["pre_llm_call"](), dict), "恢复后 hook 再注入")

        # 8) 命令面无网关可跑
        check("cmd_help", "人格分析引擎" in persona("help"), "/persona help 返回帮助")
        check("cmd_settle_no_db", "没有新内容可沉淀" in persona("settle"), "/persona settle 降级")
        check("cmd_archive", "归档" in persona("archive"), "/persona archive 可读（空归档）")
        check("cmd_self_guard", isinstance(persona("self"), str), "/persona self 返回字符串")

        # 9) 卸载
        check("unload_registered", bool(ctx.unload_handlers), "注册了 on_unload")
        for fn in ctx.unload_handlers:
            fn()
        check("stop_event", mod._STOP.is_set(), "on_unload 置位 _STOP，后台线程退出")

        print(f"import-smoke: FAIL=0 PASS={_ok}")
        return 0
    finally:
        if mod is not None:
            mod._STOP.set()
        shutil.rmtree(tmp, ignore_errors=True)


def test_import_smoke() -> None:
    """pytest 入口。"""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
