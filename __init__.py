"""persona-engine — 人格分析插件（profile 级，独立运行）。

职责：在专属窗口开启深谈 → 沉淀为五层人格模型（L1 事实 / L2 主题 / L3 日记 /
L4 假设 / L5 成长），写入 skill 文件；输出 persona-summary.json 供 chitchat 只读。

独立原则：
- 不 import 其他插件；MIS 通过与否只影响校验强度（缺失则内置轻量校验）
- 所有 hook 全包 try/except，失败即放行
- 不写 state.db，只读（mode=ro）
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

BASE = Path(__file__).resolve().parent
STATE = BASE / "state"
LOGS = BASE / "logs"
STATE.mkdir(exist_ok=True)
LOGS.mkdir(exist_ok=True)
FLAG = STATE / "talk.flag"
WORK = STATE / "work.flag"
ACTIVE = STATE / "active.json"
WATERMARK = STATE / "watermark.json"
# 跨进程单实例：网关 + cron 子进程会各加载一次插件，后台线程只能有一个持有者
LOCK = STATE / "loops.lock"
SETTLELOCK = STATE / "settle.lock"
_lock_handles: dict = {}
SUMMARY = STATE / "persona-summary.json"
PENDING = STATE / "pending-identity.json"
ARCHIVE = STATE / "archive"
CONFIG_PATH = BASE / "config.json"
def _skill_dir() -> Path:
    """档案目录。

    优先取 config 的 skill_dir（绝对路径，或相对本插件目录的路径）；
    缺省时从插件位置反推 profile/skills/<skill_name>/references（不含用户名）。
    """
    raw = str(_cfg().get("skill_dir") or "").strip()
    if raw:
        p = Path(os.path.expanduser(raw))
        return p if p.is_absolute() else (BASE / p)
    name = str(_cfg().get("skill_name", "persona-engine"))
    return BASE.parent.parent / "skills" / name / "references"

DEFAULTS = {
    "enabled": True,
    "chat_ids": [],
    "skill_name": "persona-engine",
    "work_ttl_hours": 12,
    "max_messages_per_settle": 120,
    "idle_settle_minutes": 20,
    "idle_tick_seconds": 60,
    "self_any_chat": False,
    "use_digest": True,
    "cross_window_evidence": True,
    "evidence_days": 7,
    "auto_interval_minutes": 60,
    "auto_min_idle_minutes": 20,
    "auto_max_days_back": 7,
    "auto_sessions_per_chat": 3,
    "archive_enabled": True,
    "skill_dir": None,
}

_cfg_cache: dict = {"mtime": 0.0, "cfg": DEFAULTS}



@contextmanager
def _profile_scope():
    """后台线程里调用 host LLM 前，必须安装当前 profile 的密钥作用域；
    multiplex 网关下没有作用域会报 UnscopedSecretError。"""
    home = BASE.parent.parent
    try:
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from agent.secret_scope import build_profile_secret_scope, set_secret_scope, reset_secret_scope
        htok = set_hermes_home_override(str(home))
        secrets = build_profile_secret_scope(home)
        stok = set_secret_scope(secrets, profile_home=str(home))
        try:
            yield
        finally:
            reset_secret_scope(stok)
            reset_hermes_home_override(htok)
    except Exception:
        # 旧版本没有这些 API 时直接执行（不会更糟）
        yield

def _cfg() -> dict:
    try:
        m = CONFIG_PATH.stat().st_mtime
        if m != _cfg_cache["mtime"]:
            _cfg_cache["mtime"] = m
            _cfg_cache["cfg"] = {**DEFAULTS, **json.loads(CONFIG_PATH.read_text("utf-8"))}
    except Exception:
        pass
    return _cfg_cache["cfg"]


def _log(line: str) -> None:
    try:
        with open(LOGS / "persona.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except Exception:
        pass


def _session_env(key: str) -> str:
    try:
        from gateway.session_context import get_session_env

        return (get_session_env(key) or "").strip()
    except Exception:
        return os.environ.get(key, "").strip()


def _in_scope() -> bool:
    if not _cfg().get("enabled", True):
        return False
    cid = _session_env("HERMES_SESSION_CHAT_ID")
    return bool(cid) and cid in _cfg().get("chat_ids", [])


def _flag_data() -> dict:
    try:
        raw = FLAG.read_text().strip()
        if raw.startswith("{"):
            return json.loads(raw)
        return {"ts": float(raw or 0)}
    except Exception:
        return {}


def _work_mode() -> bool:
    """工作模式：临时干活，暂停深谈与沉淀。"""
    try:
        data = json.loads(WORK.read_text("utf-8"))
        ts = float(data.get("ts") or 0)
    except Exception:
        return False
    ttl = float(_cfg().get("work_ttl_hours", 12)) * 3600
    return (time.time() - ts) < ttl


def _talk_active() -> bool:
    """persona 窗口默认就是深谈模式；只有工作模式会暂停它。"""
    return _in_scope() and not _work_mode()


def _set_flag(on: bool) -> None:
    try:
        if on:
            FLAG.write_text(json.dumps({
                "ts": time.time(),
                "session_id": _session_env("HERMES_SESSION_ID"),
                "chat_id": _session_env("HERMES_SESSION_CHAT_ID"),
            }, ensure_ascii=False))
        elif FLAG.exists():
            FLAG.unlink()
    except Exception:
        pass


def _acquire_lock(path: Path) -> bool:
    """拿一把常驻锁（句柄保持打开，锁随进程存活）。"""
    key = str(path)
    if key in _lock_handles:
        return True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_handles[key] = fh
        return True
    except Exception:
        return False


@contextmanager
def _settle_guard():
    """沉淀的跨进程互斥：并发实例直接跳过，避免同一段深谈被提取两遍。"""
    fh = None
    try:
        fh = open(SETTLELOCK, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        yield False
        return
    try:
        yield True
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass


def _db_path() -> Path:
    # 用插件自身位置定位 profile 目录（plugins/<name>/ → profiles/<profile>/），
    # 不依赖 HERMES_HOME（gateway 进程里它指向 hermes 根目录，不是 profile 目录）
    return BASE.parent.parent / "state.db"


def _read_messages(session_id: str, after_ts: float, limit: int) -> list[dict]:
    """只读打开 state.db，取指定会话 after_ts 之后的消息。"""
    db = _db_path()
    if not db.exists():
        return []
    uri = f"file:{db}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        con.execute("PRAGMA busy_timeout=3000")
        rows = con.execute(
            "SELECT role, content, timestamp FROM messages "
            "WHERE session_id=? AND role IN ('user','assistant') AND timestamp>? "
            "AND content IS NOT NULL AND length(trim(content))>0 "
            "ORDER BY timestamp LIMIT ?",
            (session_id, after_ts, limit),
        ).fetchall()
        return [{"role": r[0], "content": r[1], "ts": r[2]} for r in rows]
    finally:
        con.close()


def _latest_msg_ts(session_id: str) -> float:
    db = _db_path()
    if not session_id or not db.exists():
        return 0.0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute("SELECT MAX(timestamp) FROM messages WHERE session_id=? AND role='user'", (session_id,)).fetchone()
            return float(row[0] or 0)
        finally:
            con.close()
    except Exception:
        return 0.0


def _session_belongs_to(session_id: str, chat_id: str) -> bool:
    db = _db_path()
    if not session_id or not chat_id or not db.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute("SELECT chat_id FROM sessions WHERE id=?", (session_id,)).fetchone()
            return bool(row and row[0] == chat_id)
        finally:
            con.close()
    except Exception:
        return False


def _load_wm() -> dict:
    try:
        return json.loads(WATERMARK.read_text("utf-8"))
    except Exception:
        return {}


def _save_wm(data: dict) -> None:
    try:
        WATERMARK.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    except Exception:
        pass


PROMPT = """你是一个严谨的人格分析引擎。下面是用户与 AI 的一段深度对话（JSON 行）。请从中提取增量分析，输出**严格 JSON**（无 markdown 代码块、无解释），字段：

{
  "facts":   [{"key": "简短事实键", "value": "事实内容", "evidence": "用户原话短引<=40字"}],
  "themes":  [{"theme": "主题名", "pattern": "他的行为/心理模式，<=50字", "evidence": "原话短引<=40字", "confidence": 0.0-1.0}],
  "diary":   {"title": "本次谈话标题<=20字", "summary": "200字以内纪要，第一人称观察"},
  "hypotheses": [{"claim": "关于人格的推测<=50字", "basis": "证据<=60字", "confidence": 0.0-1.0, "falsify": "什么情况能证伪"}],
  "growth":  [{"point": "待完善点<=30字", "action": "可执行建议<=40字"}],
  "identity_changes": [{"key": "姓名/年龄/城市/学历/联系方式/职业等", "value": "新值", "reason": "依据<=40字"}]
}

规则：
1. 只写对话里**有证据**的内容；没有就返回空数组。
2. facts 是稳定事实（经历/关系/偏好），不是情绪；同一 key 只保留最新。
3. themes 是"他是怎样的人"，要具体、可观察，不要心理学术语堆砌。
4. hypotheses 必须有置信度和证伪方式；置信度<0.4 不要写。
5. 不要复述对话，不要编造。
6. identity_changes 只填**客观身份事实**（姓名/年龄/城市/学历/学校/联系方式/职业/家庭结构），
   且必须由用户本轮明确说出；不要根据推断填。没有就返回 []。"""


def _digest_context() -> str:
    """读兄弟插件的跨会话摘要（只读契约；缺失即空）。"""
    try:
        if not _cfg().get("use_digest", True):
            return ""
        p = BASE.parent / "session-digest" / "state" / "digest.json"
        d = json.loads(p.read_text("utf-8"))
        lines = []
        if d.get("summary"):
            lines.append("最近动向：" + str(d["summary"])[:100])
        rows = d.get("sessions")
        for s in (rows if isinstance(rows, list) else [])[:6]:
            if isinstance(s, dict) and s.get("gist"):
                lines.append(f"- [{s.get('chat_type','')}] {str(s.get('title',''))[:20]}：{str(s['gist'])[:60]}")
        return "\n".join(lines)
    except Exception:
        return ""


def _window_index(days: int = 7, max_per_day: int = 4) -> str:
    """近 N 天跨窗口索引：日期 → 会话主题（只给主题，不给原文）。

    用途：settle 时让模型能给 L2 主题挂上「带日期的证据」，
    而不是只能引用人格窗口里的原话。
    """
    try:
        cfg = _cfg()
        if not cfg.get("cross_window_evidence", True):
            return ""
        days = int(cfg.get("evidence_days", days))
        db = BASE.parent.parent / "state.db"
        if not db.exists():
            return ""
        start = time.time() - days * 86400
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            con.execute("PRAGMA busy_timeout=3000")
            rows = con.execute(
                "SELECT date(m.timestamp,'unixepoch','localtime') d, s.title, COUNT(*) n "
                "FROM messages m JOIN sessions s ON s.id = m.session_id "
                "WHERE m.timestamp >= ? AND m.role = 'user' AND s.source != 'cron' "
                "AND m.content IS NOT NULL AND length(trim(m.content)) > 1 "
                "AND m.content NOT LIKE '[%' "
                "GROUP BY d, s.id HAVING n >= 2 ORDER BY d DESC, n DESC",
                (start,),
            ).fetchall()
        finally:
            con.close()
        if not rows:
            return ""
        by_day: dict = {}
        for day, title, n in rows:
            bucket = by_day.setdefault(str(day), [])
            if len(bucket) < max_per_day:
                bucket.append(f"{(title or '未命名')[:18]}({n})")
        lines = ["【跨窗口索引（近 %d 天；可作证据，引用必须带日期，只写主题）】" % days]
        for day in sorted(by_day, reverse=True):
            lines.append(f"{day}：" + "、".join(by_day[day]))
        return "\n".join(lines)
    except Exception as e:
        _log(f"window-index-fail {type(e).__name__}: {e}")
        return ""


def _distill(text_messages: list[dict], chat_ctx) -> dict | None:
    if not text_messages:
        return None
    lines = [json.dumps({"role": m["role"], "text": m["content"][:1200]}, ensure_ascii=False) for m in text_messages]
    context = _digest_context()
    widx = _window_index()
    if widx:
        context = (context + "\n\n" if context else "") + widx
    user_content = "\n".join(lines)
    if context:
        user_content = (
            "【背景：他在其他窗口的动态（只作上下文，不要当成本次对话内容；"
            "带日期的窗口主题可以引用成人格证据，但必须写明日期）】\n" + context
            + "\n\n【本次深谈】\n" + user_content
        )
    messages = [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": user_content},
    ]
    try:
        res = chat_ctx.llm.complete(messages=messages, temperature=0.2, max_tokens=4000, timeout=240)
        raw = (res.text or "").strip()
        if not raw:
            _log("distill-empty (reasoning-only output; raise max_tokens)")
            return None
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
        return json.loads(raw)
    except Exception as e:
        _log(f"distill-failed {type(e).__name__}: {e}")
        return None


def _mis_check(ctx, content: str) -> bool:
    """有 MIS 就用它的代码级校验；没有则用内置轻量校验。"""
    try:
        if ctx.has_plugin("mis"):
            out = ctx.dispatch_tool("mis", {"action": "check", "content": content[:4000], "target": "memory"})
            if isinstance(out, str) and out.strip().startswith("{"):
                data = json.loads(out)
                # MIS check 返回 pass/fail 语义；明确的 blocked/fail 才拒绝
                if data.get("success") is False or data.get("blocked") is True or data.get("pass") is False:
                    return False
                return True
    except Exception:
        pass
    # 内置兜底：长度上限 + 拒绝箭头链（索引层规则不适用于档案，只挡明显噪声）
    return len(content) < 20000


def _append(path: Path, block: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(block.rstrip() + "\n\n")


# ---------------- 独立归档（只写本插件目录，不碰 chitchat） ----------------

def _archive_record(result: dict, session_id: str, when: datetime) -> None:
    """每次沉淀成功后追加一条归档记录（jsonl 按月分档）。"""
    if not _cfg().get("archive_enabled", True):
        return
    try:
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        diary = result.get("diary") or {}
        rec = {
            "at": when.isoformat(timespec="seconds"),
            "session_id": session_id,
            "title": str(diary.get("title", ""))[:40],
            "summary": str(diary.get("summary", ""))[:300],
            "counts": {
                "facts": len(result.get("facts") or []),
                "themes": len(result.get("themes") or []),
                "hypotheses": len(result.get("hypotheses") or []),
                "growth": len(result.get("growth") or []),
            },
        }
        with open(ARCHIVE / f"{when:%Y-%m}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        _log(f"archive-failed {type(e).__name__}: {e}")


def _write_archive_index() -> None:
    """把月度 jsonl 汇总成可读 md 索引（纪要层，不含原文）。"""
    try:
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        for jl in sorted(ARCHIVE.glob("*.jsonl")):
            recs = []
            for line in jl.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    recs.append(json.loads(line))
                except Exception:
                    continue
            if not recs:
                continue
            lines = [
                f"# 人格分析归档 · {jl.stem}",
                "",
                "> persona-engine 每次沉淀后自动追加。只留标题与纪要，原文在 state.db。",
                "",
            ]
            for r in recs:
                c = r.get("counts") or {}
                lines.append(f"## {str(r.get('at', '')).replace('T', ' ')[:16]}")
                if r.get("title"):
                    lines.append(f"**{r['title']}**")
                if r.get("summary"):
                    lines.append(str(r["summary"]))
                lines.append(
                    f"新增：事实 {c.get('facts', 0)} ｜ 主题 {c.get('themes', 0)} ｜ "
                    f"假设 {c.get('hypotheses', 0)} ｜ 成长 {c.get('growth', 0)}"
                )
                lines.append("")
            (ARCHIVE / f"{jl.stem}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception as e:
        _log(f"archive-index-failed {type(e).__name__}: {e}")


def _archive_latest(limit: int = 3) -> str:
    """最近若干条归档，供 /persona archive 查看。"""
    try:
        files = sorted(ARCHIVE.glob("*.jsonl"))
        if not files:
            return "还没有归档记录（沉默方案：沉淀过才会有）。"
        recs = []
        for p in files:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        continue
        if not recs:
            return "归档文件为空。"
        out = [f"🗂 归档 {len(recs)} 条（最近 {min(limit, len(recs))} 条）"]
        for r in recs[-limit:]:
            out.append(f"· {str(r.get('at', '')).replace('T', ' ')[:16]} {r.get('title') or '（无标题）'}")
            if r.get("summary"):
                out.append("  " + str(r["summary"])[:80])
        return "\n".join(out)
    except Exception as e:
        return f"读取归档失败：{type(e).__name__}"



# ---------------- L0 身份事实：待确认队列 ----------------

def _pending_raw() -> dict:
    try:
        data = json.loads(PENDING.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_pending() -> list[dict]:
    return _pending_raw().get("items") or []


def _save_pending(items: list[dict], confirmed: list[dict] | None = None) -> None:
    try:
        raw = _pending_raw()
        log = list(raw.get("confirmed_log") or [])
        if confirmed:
            log.extend(confirmed)
        for i, it in enumerate(items, 1):
            it["id"] = i
        PENDING.write_text(json.dumps({"items": items, "confirmed_log": log[-300:]},
                                      ensure_ascii=False, indent=1), "utf-8")
    except Exception:
        pass


def _l0_text() -> str:
    try:
        return (_skill_dir() / "L0-identity.md").read_text("utf-8")
    except Exception:
        return ""


def _already_in_l0(item: dict, text: str = "") -> bool:
    """值（或值里足够长的片段）已出现在 L0，就视为早已确认，不再排队。"""
    text = text or _l0_text()
    val = str(item.get("value") or "").strip()
    if not val or not text:
        return False
    if len(val) >= 8 and val in text:
        return True
    toks = [t for t in re.split(r"[（）()、，,；;：:\s/｜]+", val) if len(t) >= 5]
    return any(t in text for t in toks)


def _dedupe_pending() -> int:
    """清掉“L0 里已经有”的待确认项，写进 confirmed_log，避免重复追问。"""
    items = _load_pending()
    if not items:
        return 0
    text = _l0_text()
    keep, moved = [], []
    for it in items:
        if _already_in_l0(it, text):
            moved.append({**it,
                          "confirmed_at": datetime.now().isoformat(timespec="seconds"),
                          "channel": "auto-dedupe-l0",
                          "written_to": "L0-identity.md（已有，未重复写）"})
        else:
            keep.append(it)
    if moved:
        _save_pending(keep, confirmed=moved)
        _log(f"identity-auto-dedupe {len(moved)}")
    return len(moved)


def _fmt_pending(items: list[dict]) -> str:
    if not items:
        return "没有待确认的身份事实。"
    lines = [f"📌 {len(items)} 条身份事实待确认："]
    for it in items:
        lines.append(f"{it.get('id', '?')}. {it.get('key')}：{it.get('value')}")
        if it.get("reason"):
            lines.append(f"   依据：{str(it['reason'])[:60]}")
    lines.append("\n/persona confirm all 全部确认 ｜ /persona confirm 1 2 确认指定编号 ｜ /persona reject all 全部丢弃")
    return "\n".join(lines)


def _propose_identity(changes: list[dict], when: datetime) -> int:
    """写入待确认队列；不直接改 L0。返回新增条数。"""
    items = _load_pending()
    l0 = _l0_text()
    existing = {(i.get("key"), i.get("value")) for i in items}
    added = 0
    for c in changes or []:
        key = str(c.get("key", "")).strip()
        val = str(c.get("value", "")).strip()
        if not key or not val or (key, val) in existing:
            continue
        if _already_in_l0({"value": val}, l0):
            continue
        items.append({
            "key": key,
            "value": val,
            "reason": str(c.get("reason", ""))[:80],
            "created_at": when.isoformat(timespec="seconds"),
        })
        existing.add((key, val))
        added += 1
    if added:
        _save_pending(items)
        _log(f"identity-proposed +{added}")
    return added


def _apply_identity(items: list[dict], when: datetime) -> None:
    if not items:
        return
    block = [f"## {when:%Y-%m-%d %H:%M} 用户确认的身份更新"]
    for it in items:
        line = f"- **{it.get('key')}**：{it.get('value')}"
        if it.get("reason"):
            line += f"（依据：{it['reason']}）"
        block.append(line)
    _append(_skill_dir() / "L0-identity.md", "\n".join(block))


def _count_archive() -> dict:
    """按档案文件实际条数统计累计量（不是本次沉淀增量）。"""
    out = {}
    try:
        pairs = (("facts", "L1-facts.md"), ("themes", "L2-themes.md"),
                 ("hypotheses", "L4-hypotheses.md"), ("growth", "L5-growth.md"))
        for key, fname in pairs:
            p = _skill_dir() / fname
            if not p.exists():
                out[key] = 0
                continue
            n = 0
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.startswith("- "):
                    n += 1
            out[key] = n
    except Exception as e:
        _log(f"count-failed {type(e).__name__}: {e}")
    return out


def _write_model(result: dict, when: datetime) -> None:
    _skill_dir().mkdir(parents=True, exist_ok=True)
    stamp = when.strftime("%Y-%m-%d %H:%M")
    day = when.strftime("%Y-%m-%d")

    facts = result.get("facts") or []
    if facts:
        block = [f"## {stamp}"]
        for f in facts[:20]:
            key = str(f.get("key", "")).strip()
            val = str(f.get("value", "")).strip()
            ev = str(f.get("evidence", "")).strip()
            if not key or not val:
                continue
            line = f"- **{key}**：{val}"
            if ev:
                line += f"（依据：「{ev}」）"
            block.append(line)
        if len(block) > 1:
            _append(_skill_dir() / "L1-facts.md", "\n".join(block))

    themes = result.get("themes") or []
    if themes:
        block = [f"## {stamp}"]
        for t in themes[:12]:
            name = str(t.get("theme", "")).strip()
            pat = str(t.get("pattern", "")).strip()
            ev = str(t.get("evidence", "")).strip()
            conf = t.get("confidence")
            if not name or not pat:
                continue
            line = f"- **{name}**：{pat}"
            if ev:
                line += f"（原话：「{ev}」）"
            if isinstance(conf, (int, float)):
                line += f" ｜置信 {conf:.2f}"
            block.append(line)
        if len(block) > 1:
            _append(_skill_dir() / "L2-themes.md", "\n".join(block))

    diary = result.get("diary") or {}
    if diary.get("summary"):
        _append(
            _skill_dir() / "L3-diary" / f"{when:%Y-%m}.md",
            f"## {stamp} · {str(diary.get('title', '深谈'))[:30]}\n{str(diary.get('summary'))[:400]}",
        )

    hyps = result.get("hypotheses") or []
    if hyps:
        block = [f"## {stamp}（待确认）"]
        for h in hyps[:8]:
            claim = str(h.get("claim", "")).strip()
            if not claim:
                continue
            line = f"- {claim}"
            if h.get("basis"):
                line += f"（依据：{h['basis']}）"
            if isinstance(h.get("confidence"), (int, float)):
                line += f" ｜置信 {h['confidence']:.2f}"
            if h.get("falsify"):
                line += f" ｜可证伪：{h['falsify']}"
            block.append(line)
        if len(block) > 1:
            _append(_skill_dir() / "L4-hypotheses.md", "\n".join(block))

    growth = result.get("growth") or []
    if growth:
        block = [f"## {stamp}"]
        for g in growth[:8]:
            point = str(g.get("point", "")).strip()
            action = str(g.get("action", "")).strip()
            if point:
                block.append(f"- **{point}** → {action}")
        if len(block) > 1:
            _append(_skill_dir() / "L5-growth.md", "\n".join(block))

    # L0 身份：只进待确认队列，绝不自动改事实
    _propose_identity(result.get("identity_changes") or [], when)

    # 摘要契约（供 chitchat 只读）
    conclusions = []
    for t in themes[:3]:
        if t.get("pattern"):
            conclusions.append(str(t["pattern"])[:40])
    for h in hyps[:2]:
        if h.get("claim"):
            conclusions.append("待确认：" + str(h["claim"])[:30])
    payload = {
        "v": 1,
        "updated_at": when.isoformat(timespec="seconds"),
        "last_talk_at": when.isoformat(timespec="seconds"),
        "conclusions": conclusions[:5],
        "counts": _count_archive(),
        "last_settle_counts": {
            "facts": len(facts),
            "themes": len(themes),
            "hypotheses": len(hyps),
            "growth": len(growth),
        },
    }
    try:
        SUMMARY.write_text(json.dumps(payload, ensure_ascii=False, indent=1), "utf-8")
    except Exception:
        pass


def _settle(ctx, session_id: str, messages: list[dict] | None = None) -> str:
    """对外入口：跨进程互斥，避免同一段深谈被多实例提取两遍。"""
    with _settle_guard() as ok:
        if not ok:
            _log("settle skip=busy")
            return "另一个实例正在沉淀，本次跳过。"
        return _settle_impl(ctx, session_id, messages)


def _settle_impl(ctx, session_id: str, messages: list[dict] | None = None) -> str:
    sid = session_id or _session_env("HERMES_SESSION_ID")
    if not sid:
        return "没有会话上下文，无法沉淀。"
    wm = _load_wm()
    after = float(wm.get(sid, 0))
    msgs = messages or _read_messages(sid, after, int(_cfg().get("max_messages_per_settle", 120)))
    if not msgs:
        return "没有新内容可沉淀。"
    latest_ts = max(m["ts"] for m in msgs)
    with _profile_scope():
        result = _distill(msgs, ctx)
    if not result:
        return "沉淀失败：模型输出无法解析（已记日志），稍后重试 /persona settle。"
    # 治理：有 MIS 就校验日记正文
    diary_text = json.dumps(result.get("diary", {}), ensure_ascii=False)
    if not _mis_check(ctx, diary_text):
        _log("mis-check-rejected")
        return "沉淀被 MIS 规则拒绝（内容不合规），已记日志。"
    _write_model(result, datetime.now())
    _archive_record(result, sid, datetime.now())
    wm[sid] = latest_ts
    _save_wm(wm)
    _write_archive_index()
    _log(f"settle ok sid={sid} msgs={len(msgs)}")
    c = result.get("counts") or {
        "facts": len(result.get("facts") or []),
        "themes": len(result.get("themes") or []),
        "hypotheses": len(result.get("hypotheses") or []),
        "growth": len(result.get("growth") or []),
    }
    return (
        "已沉淀到五层人格档案：\n"
        f"- 事实 {c.get('facts', 0)} · 主题 {c.get('themes', 0)} · 假设 {c.get('hypotheses', 0)} · 成长 {c.get('growth', 0)}\n"
        "（日记当天一条已写入）"
    )


# ---------------- hooks ----------------

GUIDE = (
    "【人格分析模式】本窗口默认做长期人格建模，但只在「聊他自己」时适用——情绪、关系、过去、"
    "自我评价、人生方向。\n"
    "0. 先判场景：他在要答案、查资料、改代码、查插件，或明确说不想被追问时，直接给结论，"
    "不要用提问收尾。\n"
    "1. 属于聊他自己的话题时，一次只问一个具体问题，顺着他的原话往下挖，不换话题。\n"
    "2. 不急着下结论、不贴标签、不用心理学术语；先让他把具体场景讲清楚。\n"
    "3. 区分「事实」和「解读」：他说“我废了”时先问发生了什么，而不是接受这个判断。\n"
    "4. 遇到矛盾（前后说法不一致）指出来，请他自己解释，不替他圆。\n"
    "5. 可以温和挑战，但不评判、不安慰式敷衍。"
)


def _on_pre_llm(**kwargs):
    try:
        if not _in_scope():
            return None
        try:
            ACTIVE.write_text(json.dumps({
                "session_id": _session_env("HERMES_SESSION_ID"),
                "chat_id": _session_env("HERMES_SESSION_CHAT_ID"),
                "ts": time.time(),
            }, ensure_ascii=False))
        except Exception:
            pass
        if not _talk_active():
            return None
        ctx_text = GUIDE
        _dedupe_pending()
        pending = _load_pending()
        if pending:
            oldest = min((p.get("created_at") or "") for p in pending) or "?"
            ctx_text += (
                f"\n\n【待确认身份事实 {len(pending)} 条】最早一条 {oldest}。"
                "若已超过 24 小时，先用一句话提醒用户发 /persona confirm 处理；不确认就不要写进档案。"
            )
        return {"context": ctx_text}
    except Exception:
        return None


def _idle_settle_tick() -> None:
    """真正的结束信号：用户闲置超过 idle_settle_minutes 且有未沉淀内容。"""
    try:
        if _work_mode():
            return
        try:
            data = json.loads(ACTIVE.read_text("utf-8"))
        except Exception:
            data = _flag_data()
        sid = data.get("session_id") or ""
        chat_id = data.get("chat_id") or ""
        if not sid or chat_id not in _cfg().get("chat_ids", []):
            return
        if not _session_belongs_to(sid, chat_id):
            _log(f"idle-skip foreign session={sid}")
            return
        latest = _latest_msg_ts(sid)
        wm = _load_wm()
        if latest <= float(wm.get(sid, 0)):
            return
        idle_min = max(5.0, float(_cfg().get("idle_settle_minutes", 20)))
        if (time.time() - latest) < idle_min * 60:
            return
        ctx = _LAST_CTX.get("ctx")
        if ctx is None:
            return
        _log(f"idle-settle sid={sid} idle_min={idle_min}")
        _settle(ctx, sid, None)
    except Exception as e:
        _log(f"idle-tick-crash {type(e).__name__}: {e}")


def _idle_loop() -> None:
    while not _STOP.is_set():
        _idle_settle_tick()
        _STOP.wait(max(30, int(_cfg().get("idle_tick_seconds", 60))))


def _settle_safe(ctx, sid, msgs):
    try:
        if ctx is None:
            return
        _settle(ctx, sid, msgs)
    except Exception as e:
        _log(f"settle-crash {type(e).__name__}: {e}")


_LAST_CTX: dict = {"ctx": None}
_STOP = threading.Event()


# ---------------- 独立定时蒸馏（不依赖 chitchat / digest） ----------------

_AUTO_LOCK = threading.Lock()


def _recent_sessions(chat_id: str, days: float, limit: int = 3) -> list[tuple[str, str, float]]:
    """只读 state.db：该 chat_id 最近 N 天有活动的会话。"""
    db = _db_path()
    if not db.exists() or not chat_id:
        return []
    cutoff = time.time() - days * 86400
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            con.execute("PRAGMA busy_timeout=3000")
            rows = con.execute(
                "SELECT id, title, last_activity_at FROM sessions "
                "WHERE chat_id=? AND hidden=0 AND source!='cron' AND last_activity_at>? "
                "ORDER BY last_activity_at DESC LIMIT ?",
                (chat_id, cutoff, limit),
            ).fetchall()
            return [(r[0], r[1] or "", float(r[2] or 0)) for r in rows]
        finally:
            con.close()
    except Exception:
        return []


def run_auto_pass(reason: str = "timer") -> dict:
    """定时蒸馏：扫本插件自己的 chat_ids，把闲置且未沉淀的深谈补沉淀。

    与 chitchat / session-digest 无耦合：只读 state.db，只写本插件 state/ 与
    persona-engine skill 的档案文件。归档由 _archive_record 在沉淀成功后落盘。
    """
    cfg = _cfg()
    if not cfg.get("enabled", True):
        _log(f"auto-pass reason={reason} skip=disabled")
        return {"ok": False, "reason": "disabled"}
    if _work_mode():
        _log(f"auto-pass reason={reason} skip=work-mode")
        return {"ok": False, "reason": "work-mode"}
    ctx = _LAST_CTX.get("ctx")
    if ctx is None:
        _log(f"auto-pass reason={reason} skip=no-ctx")
        return {"ok": False, "reason": "no-ctx"}
    if not _AUTO_LOCK.acquire(blocking=False):
        _log(f"auto-pass reason={reason} skip=busy")
        return {"ok": False, "reason": "busy"}
    settled: list[dict] = []
    try:
        min_idle = max(
            5.0, float(cfg.get("auto_min_idle_minutes", cfg.get("idle_settle_minutes", 20)))
        ) * 60
        days = float(cfg.get("auto_max_days_back", 7))
        per_chat = max(1, int(cfg.get("auto_sessions_per_chat", 3)))
        now = time.time()
        for cid in cfg.get("chat_ids", []):
            for sid, title, _last in _recent_sessions(cid, days, per_chat):
                latest_user = _latest_msg_ts(sid)
                if not latest_user:
                    continue
                wm = _load_wm()
                if latest_user <= float(wm.get(sid, 0)):
                    continue          # 已沉淀到最新
                if (now - latest_user) < min_idle:
                    continue          # 还在聊，别插队
                if not _session_belongs_to(sid, cid):
                    continue
                out = _settle(ctx, sid, None)
                ok = str(out).startswith("已沉淀")
                settled.append({"session_id": sid, "title": title, "ok": ok, "result": out})
                _log(f"auto-settle reason={reason} sid={sid} ok={ok} -> {str(out)[:60]}")
    finally:
        _AUTO_LOCK.release()
    try:
        _write_archive_index()
    except Exception as e:
        _log(f"archive-index-failed {type(e).__name__}: {e}")
    _log(f"auto-pass reason={reason} settled={len(settled)} ok={sum(1 for s in settled if s.get('ok'))}")
    return {"ok": True, "reason": reason, "settled": settled}


def _auto_loop() -> None:
    while not _STOP.is_set():
        try:
            interval = max(10.0, float(_cfg().get("auto_interval_minutes", 60)) * 60)
        except Exception:
            interval = 3600.0
        _STOP.wait(interval)
        if _STOP.is_set():
            return
        try:
            run_auto_pass("timer")
        except Exception as e:
            _log(f"auto-crash {type(e).__name__}: {e}")


# ---------------- commands ----------------

def _cmd_talk(raw_args: str):
    try:
        if not _in_scope():
            return "当前窗口不是人格分析窗口，/persona talk 不可用。"
        _set_flag(True)
        try:
            if WORK.exists():
                WORK.unlink()
        except Exception:
            pass
        _log("deep-talk-on")
        return "已回到深谈模式（本窗口默认即为深谈）。发 /persona work 可临时切到工作模式。"
    except Exception as e:
        return f"操作失败：{e}"


def _cmd_work(raw_args: str):
    try:
        if not _in_scope():
            return "当前窗口不是人格分析窗口，/persona work 不可用。"
        WORK.write_text(json.dumps({"ts": time.time(), "session_id": _session_env("HERMES_SESSION_ID")}, ensure_ascii=False))
        _log("work-on")
        return "已切到工作模式：深谈引导和自动沉淀暂停（12 小时后自动恢复）。发 /persona talk 回到深谈。"
    except Exception:
        return "操作失败。"


def _cmd_talkoff(raw_args: str):
    return _cmd_work(raw_args)


def _cmd_settle(raw_args: str):
    try:
        if not _in_scope():
            return "当前窗口不是人格分析窗口，/persona settle 不可用。"
        return _settle(_LAST_CTX.get("ctx"), _session_env("HERMES_SESSION_ID"))
    except Exception as e:
        return f"沉淀失败：{type(e).__name__}"


def _bullets(fname: str) -> list[str]:
    try:
        p = _skill_dir() / fname
        if not p.exists():
            return []
        return [ln[2:].strip() for ln in p.read_text("utf-8").splitlines() if ln.startswith("- ")]
    except Exception:
        return []


def _parse_theme(line: str) -> tuple[str, str, str]:
    m = re.match(r"\*\*(.+?)\*\*：(.+)$", line)
    if not m:
        return (line[:20], line[:50], "")
    name, rest = m.group(1), m.group(2)
    conf = ""
    mc = re.search(r"｜置信 ([\d.]+)", rest)
    if mc:
        conf = mc.group(1)
        rest = rest[:mc.start()]
    ev = ""
    if "（原话：「" in rest:
        rest, ev = rest.split("（原话：「", 1)
        ev = ev.split("」", 1)[0]
    pat = rest.strip()[:70]
    return (name, pat, conf)


def _parse_hyp(line: str) -> tuple[str, str, str]:
    conf = re.search(r"｜置信 ([\d.]+)", line)
    fals = re.search(r"｜可证伪：(.+)$", line)
    claim = line.split("（依据：")[0]
    return (claim[:60], conf.group(1) if conf else "", fals.group(1)[:40] if fals else "")


def _parse_growth(line: str) -> tuple[str, str]:
    m = re.match(r"\*\*(.+?)\*\* → (.+)$", line)
    return (m.group(1), m.group(2)[:60]) if m else (line[:20], line[:60])


def _cmd_self(raw_args: str):
    try:
        if not _in_scope() and not _cfg().get("self_any_chat", False):
            return "人格画像是私密内容，只在分析窗口展示。"
        arg = (raw_args or "").strip().lower()
        themes = [_parse_theme(x) for x in _bullets("L2-themes.md")]
        hyps = [_parse_hyp(x) for x in _bullets("L4-hypotheses.md")]
        growth = [_parse_growth(x) for x in _bullets("L5-growth.md")]
        facts = _bullets("L1-facts.md")
        pending = _load_pending()

        if arg in ("themes", "主题"):
            lines = [f"🧬 主题层（{len(themes)} 条，按置信排序）"]
            for name, pat, conf in sorted(themes, key=lambda x: float(x[2] or 0), reverse=True)[:12]:
                lines.append(f"• {name}（{conf or '—'}）{pat}")
            return "\n".join(lines)
        if arg in ("hyp", "hypotheses", "假设"):
            lines = [f"🔍 假设层（{len(hyps)} 条，待验证）"]
            for claim, conf, fals in hyps[:10]:
                line = f"• {claim}（{conf or '—'}）"
                if fals:
                    line += f"｜证伪：{fals}"
                lines.append(line)
            return "\n".join(lines)
        if arg in ("growth", "成长"):
            lines = [f"🌱 成长层（{len(growth)} 条）"]
            for point, action in growth[:10]:
                lines.append(f"→ {point}：{action}")
            return "\n".join(lines)
        if arg in ("facts", "事实"):
            lines = [f"📋 事实层（{len(facts)} 条）"]
            for f in facts[:15]:
                lines.append(f"• {f[:80]}")
            return "\n".join(lines)
        if arg in ("diary", "日记"):
            try:
                d = sorted((_skill_dir() / "L3-diary").glob("*.md"))[-1]
                entries = [x for x in d.read_text("utf-8").splitlines() if x.startswith("## ")]
                return f"📔 日记 {d.stem}（{len(entries)} 篇）\n" + "\n".join("• " + e[3:] for e in entries[-6:])
            except Exception:
                return "还没有日记。"

        # 概览卡片
        data = {}
        if SUMMARY.exists():
            try:
                data = json.loads(SUMMARY.read_text("utf-8"))
            except Exception:
                data = {}
        updated = data.get("updated_at", "")
        head = "🧬 人格画像"
        if updated:
            head += f" · 更新于 {updated[5:16].replace('T', ' ')}"
        lines = [head]
        lines.append(f"事实 {len(facts)} ｜ 主题 {len(themes)} ｜ 假设 {len(hyps)} ｜ 成长 {len(growth)} ｜ 待确认身份 {len(pending)}")
        if themes:
            lines.append("\n🪞 核心模式")
            for name, pat, conf in sorted(themes, key=lambda x: float(x[2] or 0), reverse=True)[:3]:
                lines.append(f"{name}（{conf or '—'}）— {pat}")
        if hyps:
            lines.append("\n🔍 待验证")
            for claim, conf, _f in hyps[:2]:
                lines.append(f"▸ {claim}（{conf or '—'}）")
        if growth:
            lines.append("\n🌱 成长中")
            for point, action in growth[:2]:
                lines.append(f"→ {point}：{action}")
        if pending:
            lines.append(f"\n📌 {len(pending)} 条身份事实待确认：/persona confirm")
        try:
            from datetime import datetime as _dt
            age = (_dt.now() - _dt.fromisoformat(updated)).days
            if age >= 14:
                lines.append(f"⚠️ 已 {age} 天没有新的深谈，画像可能过期")
        except Exception:
            pass
        lines.append("\n细分：/persona self themes|hyp|growth|facts|diary")
        return "\n".join(lines)
    except Exception as e:
        return f"读取失败：{type(e).__name__}"


def _cmd_archive(raw_args: str):
    try:
        if not _in_scope():
            return "当前窗口不是人格分析窗口。"
        arg = (raw_args or "").strip()
        n = int(arg) if arg.isdigit() else 3
        return _archive_latest(max(1, min(20, n)))
    except Exception as e:
        return f"读取归档失败：{type(e).__name__}"


PERSONA_HELP = """人格分析引擎
/persona talk          回到深谈模式（本窗口默认）
/persona work          临时切到工作模式（12h，暂停深谈与沉淀）
/persona settle        立刻沉淀本次深谈
/persona archive [N]   查看最近 N 条归档（默认 3）
/persona self [themes|hyp|growth|facts|diary]  查看画像
/persona confirm [all|编号]  确认身份事实
/persona reject [all|编号]   丢弃身份事实
/persona help          本说明"""


def _cmd_persona(raw_args: str):
    _dedupe_pending()
    arg = (raw_args or "").strip()
    sub, _, rest = arg.partition(" ")
    sub = sub.lower().strip()
    if sub in ("", "help", "?"):
        return PERSONA_HELP
    handlers = {
        "talk": _cmd_talk, "chat": _cmd_talk, "work": _cmd_work,
        "talkoff": _cmd_talkoff, "settle": _cmd_settle,
        "self": _cmd_self, "confirm": _cmd_confirm, "reject": _cmd_reject,
        "archive": _cmd_archive,
    }
    fn = handlers.get(sub)
    if not fn:
        return f"未知子命令：{sub}\n\n" + PERSONA_HELP
    return fn(rest)


def _cmd_confirm(raw_args: str):
    try:
        if not _in_scope():
            return "当前窗口不是人格分析窗口。"
        items = _load_pending()
        if not items:
            return "没有待确认的身份事实。"
        arg = (raw_args or "").strip()
        if not arg:
            return _fmt_pending(items)
        if arg.lower() == "all":
            chosen, rest = items, []
        else:
            ids = {int(x) for x in re.findall(r"\d+", arg)}
            chosen = [i for i in items if i.get("id") in ids]
            rest = [i for i in items if i.get("id") not in ids]
        if not chosen:
            return _fmt_pending(items)
        _apply_identity(chosen, datetime.now())
        _save_pending(rest)
        _log(f"identity-confirmed {len(chosen)}")
        return f"已写入 L0：{len(chosen)} 条；剩余待确认 {len(rest)} 条。"
    except Exception as e:
        return f"操作失败：{type(e).__name__}"


def _cmd_reject(raw_args: str):
    try:
        if not _in_scope():
            return "当前窗口不是人格分析窗口。"
        items = _load_pending()
        if not items:
            return "没有待确认的身份事实。"
        arg = (raw_args or "").strip()
        if not arg:
            return _fmt_pending(items)
        if arg.lower() == "all":
            _save_pending([])
            return f"已丢弃全部 {len(items)} 条待确认事实。"
        ids = {int(x) for x in re.findall(r"\d+", arg)}
        rest = [i for i in items if i.get("id") not in ids]
        _save_pending(rest)
        return f"已丢弃 {len(items)-len(rest)} 条；剩余 {len(rest)} 条。"
    except Exception as e:
        return f"操作失败：{type(e).__name__}"

def register(ctx) -> None:
    _LAST_CTX["ctx"] = ctx
    ctx.register_hook("pre_llm_call", _on_pre_llm)
    # 单实例：只有抢到锁的进程才起后台循环（网关常驻进程持有；cron 子进程拿不到就跳过）
    if _acquire_lock(LOCK):
        threading.Thread(target=_idle_loop, name="persona-idle", daemon=True).start()
        threading.Thread(target=_auto_loop, name="persona-auto", daemon=True).start()
        _log("loops-owner")
    else:
        _log("loops-skip (lock held elsewhere)")
    ctx.register_command("persona", _cmd_persona, description="人格分析：talk/settle/self/confirm",
                         args_hint="<talk|settle|self|confirm|reject|help>")
    try:
        ctx.on_unload(lambda: _STOP.set())
    except Exception:
        pass
    _log("registered")
