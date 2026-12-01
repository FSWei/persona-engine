# persona-engine

> GitHub: https://github.com/FSWei/persona-engine · Gitee: https://gitee.com/FSW_ei/persona-engine

**Hermes profile 插件：把「聊他自己」的深谈沉淀成可累积的五层人格档案。**

它不聊天、不做诊断、不发请求；它只做一件事——在你指定的那个窗口里注入提问引导，
把谈过的内容整理成 `事实 / 主题 / 日记 / 假设 / 成长` 五层 markdown，并给身份事实
留一道「必须你确认才写」的闸门。

**机制全开、实例零开**：这个仓库只有机制。真实人格档案、会话记录、`config.json`、
运行状态一律不在仓库里，也从不进 git。示例配置只放占位值。

---

## 适配状态（先看这张表，避免误解）

| 宿主 | 状态 | 说明 |
|---|---|---|
| **Hermes** | ✅ 本仓库就是它 | 单端实现：profile 插件 + `pre_llm_call` hook + `/persona` 命令 |
| **DeepSeek Harness (DSH)** | ❌ **未做** | 仓库里**没有**任何 DSH 适配代码。README 提到 DSH 只为说明边界，不代表支持 |
| 其他 agent 框架 | ❌ 未做 | 契约见 [docs/ADAPTERS.md](docs/ADAPTERS.md)，照它写适配器才能接 |

**不要说这个项目「支持多端」**——它只有 Hermes 一端。DSH 适配需要另写薄适配器，
接口清单列在 `docs/ADAPTERS.md` 的「若要适配 DSH」一节。

---

## 这个仓库有什么

| 定位句里的词 | 仓库里的对应物 |
|---|---|
| Hermes profile 插件 | [`plugin.yaml`](plugin.yaml)（`hooks: [pre_llm_call]`）+ [`__init__.py`](__init__.py)（`register(ctx)`） |
| 指定窗口 | `config.example.json` 的 `chat_ids`；命中才生效，留空即整个插件停摆 |
| 提问引导 | `__init__.py` 的 `GUIDE`，经 `pre_llm_call` 返回 `{"context": ...}` 注入 |
| 五层人格档案 | `_write_model()` → `L1-facts.md` / `L2-themes.md` / `L3-diary/<YYYY-MM>.md` / `L4-hypotheses.md` / `L5-growth.md`；`L0-identity.md` 单独走确认闸门 |
| 可累积 | `state/watermark.json` 记录每个会话已沉淀到的时间戳，只处理增量 |
| 可确认 | `state/pending-identity.json` 待确认队列 + `/persona confirm` / `/persona reject` |
| 隐私闸门 | [`scripts/privacy_scan.py`](scripts/privacy_scan.py) + [`docs/PACKAGING.md`](docs/PACKAGING.md) 的扫描记录 |
| 自检 | [`tests/test_import_smoke.py`](tests/test_import_smoke.py)：mock ctx + import guard，不连网关 |

---

## 机制（四步，全部可在代码里指到）

1. **注入引导**。`pre_llm_call` 触发 `_on_pre_llm()`：仅当 `enabled`、当前会话
   `chat_id ∈ chat_ids`、且不处于工作模式时，返回 `{"context": GUIDE}`。其余情况一律
   返回 `None`（不改动宿主行为）。
2. **沉淀**。三个入口：`/persona settle` 手动、闲置 `idle_settle_minutes` 后自动、
   定时 `auto_interval_minutes` 扫最近会话补沉淀。都走 `_settle()` → 跨进程文件锁去重 →
   从 profile 的 `state.db` **只读**取增量消息 → 调宿主 LLM（`ctx.llm.complete`）→
   严格 JSON 解析。
3. **落盘**。五层档案写进 `skill_dir`（默认从插件位置反推
   `<profile>/skills/<skill_name>/references`）；月度归档写 `state/archive/<YYYY-MM>.jsonl`
   并汇总出 `.md` 索引；`state/persona-summary.json` 作为对外只读摘要契约。
4. **身份闸门**。模型提取到的 `identity_changes` **不直接写档案**，只进待确认队列；
   用户 `/persona confirm` 后才追加到 `L0-identity.md`。已在 L0 里的值会自动去重，
   避免反复追问。

单实例：`state/loops.lock` 用 `fcntl` 常驻锁，只有抢到锁的进程起后台线程
（`persona-idle` / `persona-auto`），cron 子进程或第二个网关进程只注册不跑循环。

---

## 安装（Hermes）

```bash
# 1) 克隆进 profile 的 plugins 目录（目录名就是插件名）
git clone <repo-url> <profile>/plugins/persona-engine

# 2) 生成配置，填你自己的专属窗口 chat_id
cp <profile>/plugins/persona-engine/config.example.json \
   <profile>/plugins/persona-engine/config.json

# 3) 重启网关让插件加载（Hermes 的插件加载发生在进程启动时）
```

`chat_ids` 留空时插件完全不生效——这是故意的安全默认。

插件也会自己建 `state/` 与 `logs/`（首次 import 时 `mkdir`），两者都在 `.gitignore` 里。

---

## 配置项（全部来自 `config.example.json`；缺省值来自 `__init__.py` 的 `DEFAULTS`）

| 键 | 默认 | 作用 |
|---|---|---|
| `enabled` | `true` | 总开关；`false` 时 hook 与命令全部静默 |
| `chat_ids` | `[]` | 生效窗口列表。**留空 = 不启用**。真实值形如 `oc_<32位十六进制>`，只写进 `config.json` |
| `skill_name` | `"persona-engine"` | 档案落在 `<profile>/skills/<skill_name>/references` |
| `skill_dir` | `null` | 档案目录覆盖：绝对路径，或相对本插件目录的路径；`null` = 按位置反推 |
| `work_ttl_hours` | `12` | `/persona work` 工作模式的有效时长；期间暂停引导与沉淀 |
| `max_messages_per_settle` | `120` | 单次沉淀最多取多少条消息 |
| `idle_settle_minutes` | `20` | 用户闲置多久后自动沉淀（下限 5） |
| `idle_tick_seconds` | `60` | 闲置检查线程的轮询间隔（下限 30） |
| `self_any_chat` | `false` | `/persona self` 是否允许在非专属窗口查看画像（默认禁止，画像属私密内容） |
| `use_digest` | `true` | 是否读 `session-digest` 的跨会话摘要做上下文（软依赖，缺了就空） |
| `cross_window_evidence` | `true` | 是否把近几天其他窗口的主题作为带日期的证据 |
| `evidence_days` | `7` | 跨窗口证据回看天数 |
| `auto_interval_minutes` | `60` | 定时补沉淀的间隔（下限 10 分钟） |
| `auto_min_idle_minutes` | `20` | 定时补沉淀要求的最小闲置时长 |
| `auto_max_days_back` | `7` | 只扫最近 N 天有活动的会话 |
| `auto_sessions_per_chat` | `3` | 每个 chat_id 每次最多补沉淀几个会话 |
| `archive_enabled` | `true` | 是否写月度归档（关掉只写五层档案） |

---

## 命令

| 命令 | 作用 |
|---|---|
| `/persona talk` | 回到深谈模式（专属窗口默认就是深谈）；别名 `/persona chat` |
| `/persona work` | 临时切到工作模式（`work_ttl_hours` 小时），暂停引导与自动沉淀；别名 `/persona talkoff` |
| `/persona settle` | 立刻沉淀本次深谈 |
| `/persona self [themes\|hyp\|growth\|facts\|diary]` | 查看画像概览或某一层 |
| `/persona confirm [all\|编号]` | 确认身份事实，写入 `L0-identity.md` |
| `/persona reject [all\|编号]` | 丢弃身份事实 |
| `/persona archive [N]` | 查看最近 N 条归档（默认 3，上限 20） |
| `/persona help` | 帮助 |

---

## 产出与数据契约

| 路径 | 内容 | 谁读 |
|---|---|---|
| `<skill_dir>/L0-identity.md` | 已确认的身份事实（append-only，确认后才写） | 本插件命令 |
| `<skill_dir>/L1-facts.md` | 稳定事实（经历 / 关系 / 偏好） | 本插件命令 |
| `<skill_dir>/L2-themes.md` | 行为与心理模式，带原话与置信度 | 本插件命令 |
| `<skill_dir>/L3-diary/<YYYY-MM>.md` | 每次深谈一段纪要 | 本插件命令 |
| `<skill_dir>/L4-hypotheses.md` | 待验证假设（含可证伪条件） | 本插件命令 |
| `<skill_dir>/L5-growth.md` | 待完善点 + 可执行建议 | 本插件命令 |
| `state/persona-summary.json` | 对外只读摘要：`v` / `updated_at` / `last_talk_at` / `conclusions`(≤5) / `counts` / `last_settle_counts` | 兄弟插件（如 chitchat）只读 |
| `state/pending-identity.json` | 待确认队列 + `confirmed_log`（保留最近 300 条） | `/persona confirm` |
| `state/watermark.json` | `{session_id: 已沉淀到的 timestamp}` | 增量判断 |
| `state/archive/<YYYY-MM>.jsonl` / `.md` | 月度归档与可读索引 | `/persona archive` |
| `state/talk.flag` / `state/work.flag` / `state/active.json` | 模式与当前活跃会话 | 后台线程 |

**这几份文件都是实例数据，永不入库。**

---

## 依赖与降级

本插件与 **chitchat / mis / session-digest 零硬依赖**（四插件独立架构的硬要求）：
不 import 它们、不要求它们存在，只有数据契约与可选工具调用。

| 缺失的东西 | 行为 |
|---|---|
| `mis` 插件 | `_mis_check()` 回退内置轻量校验（只挡超长内容），不报错 |
| `session-digest` | `use_digest` 读不到 `digest.json` 就当空上下文 |
| `state.db` | 所有读取返回空；`/persona settle` 回「没有新内容可沉淀」 |
| 宿主 LLM | `_distill()` 捕获异常记 `logs/persona.log`，返回 `None`，不向上抛 |
| Hermes 密钥作用域 API | `_profile_scope()` 直接放行（旧版本兼容） |

任何 hook 都整段包在 `try/except` 里，失败即放行——**不让插件把宿主带崩**。

---

## 已知边界

- **只跑在 POSIX**：单实例锁用 `fcntl.flock`，Windows 原生 Python 直接 `ImportError`
  （WSL / Linux 下的 Hermes 没有问题）。
- **绑 Hermes 的 profile 布局**：`BASE.parent.parent` 被当作 profile 目录，用来找
  `state.db` 与 `skills/`。换宿主必须改这一处或配 `skill_dir`。
- **只读 `state.db` 的表结构**：依赖 `messages(session_id, role, content, timestamp)`
  与 `sessions(id, chat_id, title, activity)`；宿主升级改表即失效。
- **不做诊断**：只整理用户自己说过的话，不做任何医学 / 心理诊断，不能替代专业帮助。
- **无内置加密**：档案是 plain markdown，谁拿到磁盘谁就能读，自己看好权限。
- **单实例语义基于本地文件锁**：跨机器 / 跨容器不成立。

---

## 隐私与发布

- 扫描闸门：`python3 scripts/privacy_scan.py`（命中即 exit 1）；带仓库外的姓名 / 网名
  词表：`python3 scripts/privacy_scan.py --wordlist ../<words.txt>`。
- 发布前的完整扫描与自检记录（命令 + stdout 原文）：[docs/PACKAGING.md](docs/PACKAGING.md)。
- 仓库只含机制：`state/`、`logs/`、`config.json` 全在 `.gitignore`，示例配置只有占位值。
  按 `open-source-positioning` 的口径——**不做历史脱敏，脏数据一开始就不进 git**。

## 文档

- [docs/ADAPTERS.md](docs/ADAPTERS.md) — 能力矩阵、依赖清单、降级、边界、DSH 适配接口
- [docs/PACKAGING.md](docs/PACKAGING.md) — 扫描与自检记录
- [docs/OPENSOURCE-SYNC.md](docs/OPENSOURCE-SYNC.md) — 同步到公开仓库的配置样例

## 许可

[MIT](LICENSE)。
