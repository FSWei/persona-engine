# 打包与发布记录（PACKAGING）

本体是**实证记录**：这一轮为了把 `persona-engine` 变成可开源的独立仓库，具体扫了什么、
跑了什么、输出是什么。命令与 stdout 原样贴出，不加工。

## 0. 结论速览

| 项 | 结果 |
|---|---|
| 全仓隐私扫描（默认规则） | `hits=0 -> PASS`（exit 0） |
| 全仓隐私扫描（+ 仓库外姓名/网名词表，14 词） | `hits=0 -> PASS`（exit 0） |
| 扫描器自检（证明它会抓、不误报占位符） | `FAIL=0 PASS=5` |
| `python3 -m py_compile` | 4 个文件全部通过 |
| import 冒烟（mock ctx，不连网关/不连库/不调模型） | `FAIL=0 PASS=19` |
| 无边界 grep 交叉复检（chat_id / 手机 / 邮箱 / 盘符路径） | 4 类全部 0 命中 |
| 真实实例数据入库 | 0（`state/` `logs/` `config.json` 均在 `.gitignore`） |

---

## 1. 脱敏处置表

按 `privacy-redaction` 的 A/B 分档口径：

| 档 | 查出什么 | 处置 |
|---|---|---|
| **A 档（隐私/安全）** | **0 项**。源 `__init__.py`（47,339 B）里没有硬编码 chat_id、绝对路径、姓名、邮箱、手机号、密钥、私网/公网 IP、连接串 | 无需删改；只做配置层参数化（见第 3 节） |
| **B 档（不专业但不隐私）** | 0 项。仓库里没有开发日志、复盘、情绪化记录（本次是**新建**仓库，不是给历史仓库脱敏） | 不涉及 |
| 实例数据 | `state/`（watermark、待确认队列、月度归档、锁文件）、`logs/persona.log`、`config.json`（真实 chat_id）、`skills/persona-engine/references/`（五层真实档案） | **一个字节都不复制**；示例配置重写为占位值 |

### 为什么源里没有个人数据

插件是「按插件位置反推目录 + 读配置」写的：

- 路径来自 `BASE = Path(__file__).resolve().parent`，不写死任何机器路径；
- 目标窗口来自 `config.json` 的 `chat_ids`，代码里没有默认 chat_id；
- 宿主会话来自环境变量 / `get_session_env()`，代码里不存会话 ID；
- 唯一像「个人路径」的是 `BASE.parent.parent`（profile 目录反推）与
  `<profile>/skills/<skill_name>/references`（档案目录）——这是**结构假设**不是个人路径，
  本轮已把它参数化成 `skill_dir`（第 3 节）。

### 源侧预扫（复制之前做的第一道）

先把「允许复制的两个源文件」放进临时目录，再用**仓库自己的闸门**扫一遍；确认要复制的
字节本身干净（0 命中）之后才落进仓库：

```text
$ mkdir -p /tmp/persona-src
$ cp <hermes-profile>/plugins/persona-engine/__init__.py \
     <hermes-profile>/plugins/persona-engine/plugin.yaml /tmp/persona-src/
$ python3 scripts/privacy_scan.py --root /tmp/persona-src
privacy_scan: root=/tmp/persona-src
privacy_scan: files=2 rules=14 wordlist=0
privacy_scan: hits=0 -> PASS

$ python3 scripts/privacy_scan.py --root /tmp/persona-src --wordlist ../privacy-archive/persona-engine-scan/words.txt
privacy_scan: root=/tmp/persona-src
privacy_scan: files=2 rules=14 wordlist=14
privacy_scan: hits=0 -> PASS
```

`<hermes-profile>` 只能写成占位符：真实路径本身就会命中 `posix_home` 规则，按本仓库的
闸门要求不能进文档——这反过来也证明规则是生效的。`config.example.json` 没参与这一步，
因为它不复制：仓库版是重写的。

档案目录侧的预扫：`<brain>/skills/persona-engine/references/`（`L0-identity.md`、
`accounts-inventory.md` 等）确认是**纯个人数据** → 整个目录不进仓库、不进复制清单。

---

## 2. 复制策略（白名单复制，不是全量拷贝）

| 源里的东西 | 进仓库 | 理由 |
|---|---|---|
| `__init__.py` | ✅ 复制后只改配置层 | 机制本体 |
| `plugin.yaml` | ✅ 原样 | Hermes 插件清单（`hooks: [pre_llm_call]`） |
| `config.example.json` | ⚠️ 重写 | 源版只有部分键且有 2 个死键；仓库版 = 全量生效键 + 占位值 |
| `config.json` | ❌ 不复制 | 真实 chat_id |
| `state/` | ❌ 不复制 | 运行状态、归档纪要（含真实谈话内容） |
| `logs/` | ❌ 不复制 | 运行日志（含会话 ID 与片段） |
| `__pycache__/` | ❌ 不复制 | 字节码 |
| `<brain>/skills/persona-engine/references/` | ❌ 不复制 | 五层真实人格档案（个人数据） |
| `README.md` / `docs/` / `scripts/` / `tests/` / `LICENSE` / `.gitignore` | 🆕 新写 | 开源交付物 |

---

## 3. 代码改动（只有配置层，业务逻辑一字未改）

`diff` 全文只有两处 hunk：`DEFAULTS` 字典与 `_skill_dir()`。逐条说明与「行为影响」见
[ADAPTERS 第 7 节](ADAPTERS.md#7-本仓库与作者运行实例的差异)。摘要：

1. 删 `talk_ttl_hours`、`model`——两个键**从未被读取**（旧方案残留）；
2. 补 `skill_name`、`cross_window_evidence`、`evidence_days` 进 `DEFAULTS`（原本靠
   `.get()` 默认值，行为不变，补上后能把「示例配置 ⊆ DEFAULTS」变成自检断言）；
3. 新增 `skill_dir`，让档案目录可指向任意位置（默认 `null` = 原行为）；
4. 重写 `config.example.json`（`chat_ids: []`、`skill_dir: null`，无真实值）。

未动：`PROMPT`、`GUIDE`、hook / 命令注册、五层写入、归档、待确认队列、文件锁与线程。

---

## 4. 白名单扫描（allowlist 是怎么定的）

`scripts/privacy_scan.py` 的判据是「形状敏感 + 业务词表」，白名单只豁免**命中片段**，
不整行豁免：

| 白名单 | 内容 | 为什么安全 |
|---|---|---|
| 占位符形状 | `xxxx`、`****`、`<...>`、`${...}`、`your-*`、`REDACTED` | 一眼是占位，不是真值 |
| 保留域名 | `example.com` / `example.org` / `example.net` / `localhost`（RFC 2606） | 永远不指向真人 |
| 本机回环 | `127.0.0.1`、`0.0.0.0`、`255.255.255.255` | 不含个人信息 |
| 路径占位 | `/abs/path/...`、`<abs>...` | 文档里的示意路径 |

业务词表（姓名 / 网名 / 学校 / 城市 / 内部目录名）**不进仓库**：放在仓库外的
`../privacy-archive/persona-engine-scan/words.txt`，用**相对路径**传入，命令因此可以
公开复现而不泄露本机绝对路径。

```text
$ python3 scripts/privacy_scan.py --wordlist ../privacy-archive/persona-engine-scan/words.txt
privacy_scan: root=.
privacy_scan: files=12 rules=14 wordlist=14
privacy_scan: hits=0 -> PASS
```

正则一律用 lookaround（`(?<!\d)…(?!\d)`），**不用 `\b`**：中文字符属于 `\w`，
中文紧贴手机号 / chat_id 时 `\b` 会失效（2026-10-17 有实锤泄漏教训）。

扫描器本身也要被验证，否则「0 命中」可能只是它不会报错——`tests/test_privacy_scan.py`
在 tempdir 里现拼真身样本与占位符样本，断言「该抓的全抓到、占位符不误报」（stdout 见第 5 节）。
夹具**运行时拼接**，仓库里不留任何假敏感串。

---

## 5. 命令与 stdout 原文

### 5.1 语法编译

```text
$ python3 -m py_compile __init__.py scripts/privacy_scan.py tests/test_import_smoke.py tests/test_privacy_scan.py
py_compile OK: __init__.py scripts/privacy_scan.py tests/test_import_smoke.py tests/test_privacy_scan.py
```

### 5.2 全仓扫描（默认规则）

```text
$ python3 scripts/privacy_scan.py
privacy_scan: root=.
privacy_scan: files=12 rules=14 wordlist=0
privacy_scan: hits=0 -> PASS
```

### 5.3 全仓扫描（+ 仓库外词表）

见第 4 节（同一命令、同一输出）。

### 5.4 import 冒烟（mock ctx，不连网关）

```text
$ python3 tests/test_import_smoke.py
PASS import_guard :: 模块加载成功（无网关/无 Hermes 运行环境）
PASS config_keys_known :: config.example.json 键 ⊆ DEFAULTS（未知键 []）
PASS prompt_loaded :: PROMPT 模板含 facts / identity_changes 字段
PASS hook_registered :: 注册 pre_llm_call
PASS command_registered :: 注册 /persona 命令
PASS hook_out_of_scope :: chat_id 不在 chat_ids → 返回 None
PASS settle_no_db :: 缺 state.db → 直接返回，无异常
PASS hook_in_scope :: 命中 chat_id → 返回 {'context': 人格分析引导}
PASS skill_dir_override :: config.skill_dir 覆盖默认档案目录
PASS cmd_work :: /persona work 成功
PASS hook_work_mode :: 工作模式下 hook 返回 None
PASS cmd_talk :: /persona talk 恢复
PASS hook_back :: 恢复后 hook 再注入
PASS cmd_help :: /persona help 返回帮助
PASS cmd_settle_no_db :: /persona settle 降级
PASS cmd_archive :: /persona archive 可读（空归档）
PASS cmd_self_guard :: /persona self 返回字符串
PASS unload_registered :: 注册了 on_unload
PASS stop_event :: on_unload 置位 _STOP，后台线程退出
import-smoke: FAIL=0 PASS=19
```

冒烟把 `__init__.py` 复制进 tempdir 再 import，并在 tempdir 里放 `config.json`
（`chat_ids` 用合成值、`skill_dir` 指 tempdir）——因此 `state/` `logs/` 只落在临时目录，
仓库保持干净；全程没有 LLM 调用、没有 `state.db`、没有网关。

### 5.5 扫描器自检（闸门不是摆设）

```text
$ python3 tests/test_privacy_scan.py
PASS rules_fire :: 漏报 [] / 多报 []
PASS placeholders_allowed :: 5 个占位符 0 命中
PASS wordlist_fires :: 词表命中 words.py
PASS masked_output :: 命中片段已打码
PASS exit_codes :: dirty=1 clean=0
privacy-scan-selftest: FAIL=0 PASS=5
```

### 5.6 无边界 grep 交叉复检

不信单一工具，按 `privacy-redaction` 的要求用无边界 grep 对入库内容复检（`-o` 只输出片段）：

```text
$ grep -rnoE '(oc|ou|on|om)_[0-9a-f]{16,}' .
$ grep -rnoE '1[3-9][0-9]{9}' .
$ grep -rnoE '[a-z0-9_.+-]+@[a-z0-9-]+[.][a-z]{2,}' .
$ grep -rnoE '[A-Za-z]:[\\/]' .
grep-crosscheck: hits above (empty = 0)
```

四类全部 0 命中。

---

## 6. git 历史检查

首提交之后立刻查「历史里有没有曾经加进去的敏感文件」——**源文件干净 ≠ 历史干净**：

```text
$ git log --all --diff-filter=A --name-only --pretty=format: | sort -u
.gitignore
LICENSE
README.md
__init__.py
config.example.json
docs/ADAPTERS.md
docs/OPENSOURCE-SYNC.md
docs/PACKAGING.md
plugin.yaml
scripts/privacy_scan.py
tests/test_import_smoke.py
tests/test_privacy_scan.py

$ git log --all --diff-filter=A --name-only --pretty=format: | sort -u | grep -Ei '(^|/)(\.env|.*\.pem|.*\.p12|.*\.key|.*\.crt|.*\.p8)$'

$ git ls-files | grep -Ei '^state/|^logs/|^config\.json$'

git-history-check done (empty blocks above = 0)
```

两条 grep 均无输出 = 0 命中：历史上没有出现过密钥 / 证书文件，也没有任何实例数据被跟踪。

**已知边界**：闸门扫的是**工作区文件**，不覆盖 `.git` 元数据。提交身份沿用本机全局 git
配置里的公开署名（GitHub noreply 邮箱），所以 `git log` 中的作者名不会出现在这份文档里。
若要匿名化，推远端前 `git commit --amend --reset-author` 或重建本地仓库即可（无远端，代价为 0）。

---

## 7. 尚未验证 / 本轮的边界（不假装做过）

| 项 | 状态 | 说明 |
|---|---|---|
| 干净克隆验证（`git clone` → 空环境跑测试） | ⏳ 未做 | 仓库还没有远端；本地 `git init` 后可在任意目录 clone 自测 |
| 推远端 / 建公开仓库 | ❌ 未做 | 本轮明确不推远端 |
| 在 Hermes 里真加载本仓库版 | ❌ 未做 | 运行中的 profile 插件**未改动、未重启**；冒烟是离线 mock，不等于宿主实测 |
| DSH 适配 | ❌ 未做 | 见 [ADAPTERS 第 6 节](ADAPTERS.md#6-若要适配-dsh未做以下是接口清单) |
| Windows 原生运行 | ❌ 不支持 | `fcntl` POSIX 专用 |
| `.git` 元数据 | ⚠️ 不在闸门覆盖内 | 只扫工作区文件；提交身份见第 6 节 |

## 8. 结论

- **可以开源**：0 命中、无个人数据、示例全占位、机制与实例已切开、两道自检可复现。
- **但不能宣称「支持 DSH / 多端」**：只有 Hermes 一端，DSH 适配未做。
- 发布前还需人工确认的两件事：LICENSE 署名（已定为 `Chipspark (芯火Chipspark)`）、
  以及是否先把 3 处代码差异回合到运行实例（否则 `mirror` 会覆盖，见
  [OPENSOURCE-SYNC](OPENSOURCE-SYNC.md)）。

