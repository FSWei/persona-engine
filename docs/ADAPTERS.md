# 适配与边界（ADAPTERS）

这份文档回答一个问题：**这堆代码到底依赖宿主什么**，以及换一个宿主时哪几处必须重写。

结论先写死：**Hermes 单端现状；DSH 适配未做**。本仓库没有 DSH 插件清单、没有 DSH
服务调用、没有 DSH tool 定义——不要把它当成「多端可插」的项目，它是绑在 Hermes
profile 插件模型上的一次实现。

---

## 1. 能力矩阵

| 能力 | Hermes（本仓库的现状） | DSH（未适配：缺什么） |
|---|---|---|
| 插件被宿主加载并调用 `register(ctx)` | ✅ `plugin.yaml` 声明 `hooks: [pre_llm_call]`，代码 `register(ctx)`（`__init__.py:1257`） | ❌ 无 DSH 插件清单、无 `register` 入口 |
| 注册生命周期 hook | ✅ `ctx.register_hook("pre_llm_call", _on_pre_llm)` | ❌ DSH 侧对应事件/服务未接，无适配代码 |
| hook 返回值注入上下文 | ✅ `return {"context": str}`；否则 `None` = 不改动宿主 | ❌ 注入契约未实现 |
| 注册斜杠命令 | ✅ `ctx.register_command("persona", _cmd_persona, description=…, args_hint=…)` | ❌ DSH 命令面未接 |
| 调宿主 LLM | ✅ `ctx.llm.complete(messages=…, temperature=0.2, max_tokens=4000, timeout=240)` | ❌ 无 DSH LLM 适配层 |
| 卸载回调 | ✅ `ctx.on_unload(callback)`（`try/except` 包裹，缺失不报错） | ❌ 未接 |
| profile 密钥作用域 | ✅ `hermes_constants` + `agent.secret_scope`（`_profile_scope()`） | ❌ DSH 无对应概念，需替换或去掉 |
| 会话环境变量 | ✅ `gateway.session_context.get_session_env()`，回退 `os.environ` | ❌ DSH 会话标识未接 |
| 只读宿主会话库 | ✅ 直读 profile 的 `state.db`（`mode=ro`） | ❌ DSH 会话存储无适配（schema 不同） |
| 跨进程单实例 | ✅ `fcntl.flock` 常驻锁（`state/loops.lock`） | ❌ 机制可复用，但宿主进程模型未验证 |
| 探测/调用兄弟插件 | ✅ `ctx.has_plugin("mis")` + `ctx.dispatch_tool("mis", …)` | ❌ DSH 插件互调面未接 |

「✅」= 代码里能指到实现；「❌」= 仓库里没有这段代码。

---

## 2. 依赖清单

### 2.1 Hermes 内部 API（全部在 `try/except` 里，缺失即降级）

| 模块 / 符号 | 用途 | 代码位置 | 缺失时 |
|---|---|---|---|
| `hermes_constants.set_hermes_home_override` / `reset_…` | 后台线程里指定 profile home | `_profile_scope()`（`__init__.py:83`） | 直接执行，不做作用域安装 |
| `agent.secret_scope.build_profile_secret_scope` / `set_secret_scope` / `reset_secret_scope` | multiplex 网关下的密钥作用域，缺了会 `UnscopedSecretError` | 同上 | 直接执行（旧版本兼容） |
| `gateway.session_context.get_session_env` | 拿当前会话的 `HERMES_SESSION_ID` / `HERMES_SESSION_CHAT_ID` | `_session_env()`（`__init__.py:121`） | 回退读 `os.environ` |
| `ctx.register_hook` / `register_command` / `on_unload` / `has_plugin` / `dispatch_tool` / `llm.complete` | 插件契约 | 见能力矩阵 | hook 失败即放行 |

### 2.2 环境变量

| 变量 | 用途 |
|---|---|
| `HERMES_SESSION_CHAT_ID` | 判定当前窗口是否在 `chat_ids` 里（作用域闸门） |
| `HERMES_SESSION_ID` | 定位要沉淀的会话、写 `watermark.json` |
| `HERMES_HOME` | 仅在 `_session_env` 回退路径里被间接使用；路径定位实际用 `BASE.parent.parent` |

### 2.3 宿主持久化（只读）

插件不写宿主库，只 `sqlite3.connect("file:<db>?mode=ro", uri=True)`。用到的结构：

| 表 | 列 | 用途 |
|---|---|---|
| `messages` | `session_id, role, content, timestamp` | 取增量消息、判断最近用户消息时间 |
| `sessions` | `id, chat_id, title, last_activity_at, hidden, source` | 校验会话归属、扫最近会话（排除 `source='cron'`） |

表结构变了 → 读取静默返回空（不崩，但也不再沉淀）。

### 2.4 目录布局假设

| 假设 | 代码位置 | 结果 |
|---|---|---|
| 插件目录 = `<profile>/plugins/<name>/`，故 `BASE.parent.parent` = profile 根 | `__init__.py:28`、`_db_path()`、`_skill_dir()` | 换布局必须改，或配 `skill_dir` |
| profile 根下有 `state.db` | `_db_path()`（`__init__.py:217`） | 没有则所有读取返回空 |
| 档案目录 = `<profile>/skills/<skill_name>/references` | `_skill_dir()`（`__init__.py:45`） | 可被 `skill_dir` 覆盖 |
| 兄弟插件目录 = `<profile>/plugins/session-digest/state/digest.json` | `_digest_context()`（`__init__.py:309`） | 读不到就当空上下文 |

### 2.5 与另外三个插件的关系（零硬依赖）

| 插件 | 关系 | 具体形式 | 找不到时 |
|---|---|---|---|
| `mis` | 软依赖 | `ctx.has_plugin("mis")` → `ctx.dispatch_tool("mis", {"action":"check",…})` | 回退内置轻量校验（长度上限） |
| `session-digest` | 软依赖（数据契约） | 只读 `digest.json` 的 `summary` / `sessions[].gist` | 当空上下文 |
| `chitchat` | 单向数据契约 | 本插件**只写** `state/persona-summary.json`；不 import、不调用 chitchat | 无影响（谁读谁负责） |

不 import 任何兄弟插件模块——这是四插件独立架构的硬约束。

---

## 3. 配置项与读取点

键的语义与默认值见 [README 的配置项表](../README.md)。
下表只列**代码里谁读它**，便于核对「文档说的和代码做的一致」：

| 键 | 读取点 |
|---|---|
| `enabled` | `_in_scope()`、`run_auto_pass()` |
| `chat_ids` | `_in_scope()`、`_idle_settle_tick()`、`run_auto_pass()` |
| `skill_name` | `_skill_dir()` |
| `skill_dir` | `_skill_dir()`（优先于 `skill_name`） |
| `work_ttl_hours` | `_work_mode()` |
| `max_messages_per_settle` | `_settle_impl()` |
| `idle_settle_minutes` | `_idle_settle_tick()`、`run_auto_pass()`（兜底） |
| `idle_tick_seconds` | `_idle_loop()` |
| `self_any_chat` | `_cmd_self()` |
| `use_digest` | `_digest_context()` |
| `cross_window_evidence` / `evidence_days` | `_window_index()` |
| `auto_interval_minutes` | `_auto_loop()` |
| `auto_min_idle_minutes` / `auto_max_days_back` / `auto_sessions_per_chat` | `run_auto_pass()` |
| `archive_enabled` | `_archive_record()` |

`tests/test_import_smoke.py` 会断言「`config.example.json` 里的每个键都在 `DEFAULTS`
里」——新增配置项忘了进 DEFAULTS，自检直接失败。

---

## 4. 降级矩阵

| 缺失 / 异常 | 行为 | 用户可见结果 |
|---|---|---|
| `config.json` 不存在 | 全用 `DEFAULTS`（`chat_ids: []`） | 插件静默不生效 |
| `enabled: false` | hook 返回 `None`，命令提示不在作用域 | 无任何行为改变 |
| 当前 chat_id 不在 `chat_ids` | hook 返回 `None` | `/persona *` 提示「当前窗口不是人格分析窗口」 |
| 工作模式（`/persona work`） | 引导与自动沉淀暂停，`work_ttl_hours` 后自恢复 | 静默 |
| `state.db` 缺失/只读失败 | 读取返回空 | 「没有新内容可沉淀」 |
| 宿主 LLM 报错 / 输出非 JSON | 记 `logs/persona.log`，返回 `None` | 「沉淀失败：模型输出无法解析…」 |
| `mis` 插件缺失 | 内置轻量校验 | 无提示（正常沉淀） |
| `mis` 判定不合规 | 不落盘，记日志 | 「沉淀被 MIS 规则拒绝…」 |
| 另一个实例已持锁 | 本次跳过 | 「另一个实例正在沉淀，本次跳过」 |
| Hermes 内部 API 变更 | `_profile_scope()` / `_session_env()` 回退 | 旧版本照常跑 |
| 任何 hook 异常 | 整段 `try/except` → 返回 `None` | 宿主不受影响 |

---

## 5. 已知边界

1. **POSIX only**：`fcntl` 锁不可用于 Windows 原生 Python；WSL / Linux 下正常。
2. **会话库是宿主私有 schema**：`state.db` 只读但强耦合，宿主升级可能失效。
3. **档案是明文 markdown**：不含加密，磁盘权限即安全边界。
4. **单实例靠本地文件锁**：跨机器、跨容器无效。
5. **跨窗口证据是「主题 + 日期」**：`_window_index()` 只取会话标题与消息条数，
   不回取原文；这是故意的——避免把其他窗口的私聊原文搬进人格窗口。
6. **`/persona self` 默认只在专属窗口可见**：`self_any_chat: true` 才放开，
   因为画像是私密内容。
7. **诊断红线**：只整理用户自己陈述过的话，不做医学 / 心理诊断，不做危机干预。
   要筛查请另找专业工具与专业帮助。
8. **未做 DSH 适配**：见第 6 节，别在这里猜「理论上应该能跑」。

---

## 6. 若要适配 DSH（未做，以下是接口清单）

本仓库**没有** DSH 适配器。要接，最小改动是写一个薄适配层，覆盖这 7 个契约点，
业务代码（`_settle_impl` / `_write_model` / `_cmd_*` / `_on_pre_llm` 的主体）可原样复用：

| # | 契约 | Hermes 侧现状 | DSH 侧需要什么 |
|---|---|---|---|
| 1 | 插件清单 + 生命周期入口 | `plugin.yaml` + `register(ctx)` | DSH 插件包与入口（以 DSH 自身文档为准，**不要照抄 Hermes 名字**） |
| 2 | 「调模型前」事件 | `pre_llm_call` → `{"context": str}` | 等价的事件 / 服务，能注入上下文 |
| 3 | 斜杠命令注册 | `ctx.register_command` | 等价的命令注册面 |
| 4 | 宿主 LLM 调用 | `ctx.llm.complete(messages, temperature, max_tokens, timeout)` | 等价的 LLM 服务方法；返回需带 `.text` |
| 5 | 会话标识 | `HERMES_SESSION_ID` / `HERMES_SESSION_CHAT_ID` | 等价的会话作用域信息 |
| 6 | 只读会话历史 | 直读 profile `state.db` | 等价的历史读取服务（不要复制 Hermes 的 SQL） |
| 7 | 单实例/卸载 | `fcntl` 锁 + `on_unload` | 等价的进程生命周期钩子 |

第 2、4 是本插件真正依赖的两件事；其余是工程配套。**没有这 7 项就写不出适配器，
写不出来就别在 README 里写「支持 DSH」。**

---

## 7. 本仓库与作者运行实例的差异

仓库是从一份正在跑的 profile 插件派生的。为了「零个人数据 + 外部可部署」，只动了
配置层，业务逻辑一字未改。差异共 4 处，`diff` 可复核：

| # | 差异 | 为什么 | 行为影响 |
|---|---|---|---|
| 1 | `DEFAULTS` 删掉 `talk_ttl_hours`、`model` | 两个键**从未被代码读取**（旧方案残留），留在示例配置里等于骗人 | 无（死键） |
| 2 | `DEFAULTS` 补上 `skill_name`、`cross_window_evidence`、`evidence_days` | 代码用 `.get(key, 默认)` 读它们，补进 DEFAULTS 让默认值可见、可被自检断言 | 无（默认值相同） |
| 3 | 新增 `skill_dir` 配置项 + `_skill_dir()` 支持覆盖 | 原来档案目录只能从插件位置反推，离开 profile 布局无法部署；绝对路径属「个人路径」需要参数化 | 默认 `null` 时行为与原来完全一致 |
| 4 | 重写 `config.example.json` | 只放占位值（`chat_ids: []`、`skill_dir: null`），补齐全部实际生效的键 | 无（示例文件，不参与运行） |

未动的部分：`PROMPT`、`GUIDE`、hook/命令注册、五层写入、归档、待确认队列、锁与线程。
源文件里**本来就没有**硬编码的 chat_id、绝对路径、姓名、邮箱、密钥——扫描记录见
[PACKAGING](PACKAGING.md)。
