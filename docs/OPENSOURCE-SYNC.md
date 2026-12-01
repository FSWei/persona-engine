# 同步到公开仓库（opensync 配置样例）

本仓库是从一份**正在运行的 Hermes profile 插件**派生的。源不是 git 仓库，仓库是独立
克隆；同步由本机的 `opensync` 完成，配置样例就是放在 `opensync/repos/persona-engine.yaml`
的那份文件。

> ⚠️ 同步前必读：仓库版相对运行实例有 **3 处代码差异 + 1 处示例配置重写**（见
> [ADAPTERS 第 7 节](ADAPTERS.md#7-本仓库与作者运行实例的差异)）。直接用 `mirror`
> 会把仓库版改回源码版。两种正确做法：
> 1. **先回合再 mirror**（推荐）：把 3 处代码差异改进过运行实例，之后 mirror 无需 `transforms`；
> 2. **靠 `transforms` 补**：只能补齐其中 2 处（多行块那条补不了，见下方注释）。
>
> 本样例**不在源侧动手**：改运行实例属于发布流程之外的动作，需要人工批准后再做。

---

## 样例内容

路径用占位符：`<hermes-home>` = Hermes 根目录，`<profile>` = profile 名，
`<repo-root>` = 公开仓库的本机路径。真实值属于本机信息，不写进仓库（扫描闸门会拦）。

```yaml
# persona-engine：Hermes profile 插件（私有运行实例）→ 公开独立仓库
# 源 = <hermes-home>/profiles/<profile>/plugins/persona-engine（不是 git 仓库）
# 仓库 = <repo-root>（独立克隆，本机在 D 盘）
name: persona-engine
mode: mirror
source: <hermes-home>/profiles/<profile>/plugins/persona-engine
repo: <repo-root>
branch: main
commit: "chore: sync persona-engine {date}"

# 只同步机制文件。实例产物永不复制：
#   state/           运行状态（watermark、待确认队列、月度归档）
#   logs/            运行日志（含会话片段）
#   config.json      真实 chat_id
#   config.example.json  仓库版是重写过的（全量键 + 占位值），不跟源走
copy:
  - {from: "__init__.py", to: "."}
  - {from: "plugin.yaml", to: "."}

# 仅在「源侧尚未回合」时启用（见文首警告）。覆盖能力有限，逐条对照差异表：
#   差异 1（删 2 个死键 + 补 skill_name）→ 下面第 1、2 条 transform 能做到
#   差异 2（补 cross_window_evidence / evidence_days）→ 第 3 条能做到
#   差异 3（_skill_dir 支持 skill_dir 覆盖）→ **多行块替换**，opensync 支持
#     find/replace 换行才能做；不支持就只能走做法 1
#   差异 4（config.example.json 重写）→ 靠 copy 白名单排除源版（上面已注释掉）
# 结论：transforms 最多补齐 1、2、4；差异 3 不回合到源侧就补不上——mirror 会丢功能。
transforms:
  - file: __init__.py
    find: '    "talk_ttl_hours": 12,'
    replace: '    "skill_name": "persona-engine",'
  - file: __init__.py
    find: '    "model": None,'
    replace: ''
  - file: __init__.py
    find: '    "use_digest": True,'
    replace: '    "use_digest": True, "cross_window_evidence": True, "evidence_days": 7,'

# 发布门禁：扫描 0 命中 + 编译 + 冒烟，任一失败即视为不能发
gates:
  py_check: ["__init__.py", "scripts/*.py", "tests/*.py"]
  privacy_scan: "python3 scripts/privacy_scan.py"
  import_smoke: "python3 tests/test_import_smoke.py"
```

## 门禁为什么是这三条

| 门禁 | 挡什么 | 跑法 |
|---|---|---|
| `privacy_scan` | 真实 chat_id / 姓名 / 绝对路径 / 密钥漏进仓库 | `python3 scripts/privacy_scan.py`（命中 exit 1） |
| `py_check` | 语法坏掉的发布物 | `python3 -m py_compile …` |
| `import_smoke` | 改了代码但导入即崩、hook 契约变了 | `python3 tests/test_import_smoke.py` |

三条都在 [PACKAGING](PACKAGING.md) 里有本轮的实测输出。

## 发布后还要做的事

1. 干净目录验证：把仓库 `git clone` 到别处，`python3 tests/test_import_smoke.py`
   + `python3 scripts/privacy_scan.py` 必须全绿（不引用本机任何目录）。
2. 仓库可见性与简介：`open-source-positioning` 要求仓库状态、简介、README 定位句三者一致。
3. 本文件不参与同步（它在仓库侧维护，不在源侧）。
