# qoder-worker 0.8.0

给 Codex 和 Antigravity 使用的本地 stdio MCP 服务与共享 Skill。你明确委派后，主模型根据任务难度决定分工，Qoder CLI 执行调研、修改或测试，主模型负责验收。默认不设每日额度上限。

## 快速开始

在 Windows 上准备好 Python 3.11+、Git、[uv](https://docs.astral.sh/uv/) 和已登录的 Qoder CLI，在 PowerShell 中运行以下命令。

~~~powershell
git clone https://github.com/poirot5112/qoder-worker.git
Set-Location qoder-worker
.\install.ps1
.\.venv\Scripts\python.exe -m qoder_worker.installer doctor
~~~

只使用 Codex 时可给安装脚本加上 `-SkipAntigravity`，只使用 Antigravity 时可加上 `-SkipCodex`。安装完成后重新加载 MCP 或重启客户端。在新会话中试试 `$qoder-worker 梳理本项目的入口文件，只读分析`。

本项目是社区维护的本地集成。使用 Qoder 服务可能消耗账号额度。请先确认项目内容允许发送给所用的模型服务，仅在可信目录中启用命令执行。模型可用性以当前账号和 CLI 为准。

## 使用

| 场景 | Codex | Antigravity |
| --- | --- | --- |
| 委派一个目标及其追问 | `$qoder-worker 修复登录接口并补回归测试` | `/qoder-worker 修复登录接口并补回归测试` |
| 本次对话持续使用 | 单独发送 `$qoder-worker` | 单独发送 `/qoder-worker` |
| 暂停一轮或退出 | “这次你自己做”或“退出 qoder-worker” | 同左 |

触发与持续模式由主模型按 Skill 执行。讨论插件本身不会主动委派。主模型保留充分上下文，独立检查关键代码和测试结果。用户可指定模型。

## 持续委派和实验

首次明确委派后，同一对话中继续修复、补测试、调参、写同一任务的报告等追问沿用原目标，不必反复输入口令。换无关目标时结束这次委派，除非你单独发送过口令来开启会话模式。可以随时要求暂停或退出。是否延续由主模型根据对话和 Skill 判断，MCP 服务只能处理主模型实际发来的请求，无法自行监听对话。

例如，先说“$qoder-worker 优化这个仿真项目，在相同种子下对比基线和三个候选方案，保留原版”。随后说“用新的种子复测最优方案，补充回归测试”即可。主模型负责制定验收条件和复核关键结果，Qoder 负责主要源码阅读、实现、运行实验、调试和修复。高风险变更由另一个模型在新会话中只读审查。用户限定只读时保持只读。

### 给 MCP 调用方的说明

1. 首次调用省略 `task_id`。从 `qoder_start` 的启动结果或同步结果取得它。相同目标下的实现、独立审查和追问都显式传回该值。不同目标分开编号，即使位于同一个目录。它只负责统计分组，不会恢复模型记忆、传递提示词或授予权限。复用同一执行上下文另传 `session_id`，独立审查和 web 始终用新会话。
2. 对于多轮实验，使用 `qoder_start(mode="execution", task_type="experiment", ...)`，明确允许的改动、数据、基线、优化方向、试验次数、超时和停止条件。Qoder 在一次任务中对比候选、保存证据并报告复现方式。轮次由执行者配合管理，服务限制进程超时。不要擅自提交外部评测。
3. 用 `qoder_job_wait(job_id=..., wait_sec=240, include_events=0, compact=true)`（单次最长 600 秒，跨过预警点会自动提前唤醒）减少短轮询。成功且报告包含摘要、测试和通过声明时，可省略重复正文。遇到失败、权限拒绝、执行警告、截断或报告不完整会保留正文。任务仍在服务内存中时可传 `compact=false` 取回正文。报告可包含 `metrics`、`artifacts`、`next_steps`，需要核对实际产物。
4. 终态结果的 `delegation` 汇总已记录的各阶段完成次数、未完成次数、工具调用和 Credits。用 `qoder_stats(task_id=...)` 查看同一目标跨日累计及最近 20 个任务，指定 period 可以缩小范围。省略 task_id 时默认仅统计今天。缺失用量由 `unmetered` 标明。旧版任务保留在全局统计中，没有任务分组。
5. `execution_warning` 表示没有观察到所需的命令或编辑调用。调用记录和模型自报均不能证明修改正确、测试通过或审查覆盖最新版本。主模型核对真实差异、关键指标、风险及失败原因后再交付。没有执行权限时，不能因提示缺少执行记录就扩大权限。

## 自适应实验与验收

- 让 Qoder 负责主要实现、基准测量、迭代修复和回归测试。可并行探索互不依赖的方案，写入目录必须分开。主模型检查实际产物，重要改动交给不同模型独立复核。没有执行授权时保持只读。
- 多轮优化可传 `trial_policy={"direction":"min","min_trials":3,"patience":5,"min_delta":0.01,"baseline":10.0}`。默认最小化，越大越好时选 `max`。默认目标为至少 3 轮有意义的尝试，连续 5 轮没有实质提升就建议停止；传 `baseline` 时以基线作为初始参照并返回 `beats_baseline`。默认 `min_delta=0`，相等不算提升，多次小幅提升可累计。仍有收益时可继续第 4 轮及以后。单次验证不强行扩展。
- `target` 达标、用户规定的 `max_trials`、时间或资源边界优先，不默认设置轮数上限。硬性次数限制也要写入实际实验脚本。插件将 POSIX/Git Bash 兼容的计分助手命令放入实验指令（PowerShell 下可在行首加 `&`），要求单个执行者在新一轮前检查，并在每轮后只上报该轮最佳开发集分数（同批并发消融不逐条计入 `patience`）。助手需要 CLI 能在本地启动插件的 Python 解释器。
- `patience` 停止仅代表本轮方向停滞检查点；若仍有明显差距或新假设，主模型做短平快根因诊断后应沿用同一 `task_id` 发起新一轮聚焦的 Qoder 任务接力实现、消融、审查后补丁、打包与大规模盲测回放，而不是主模型顺手包揽全部重型执行。
- `qoder_job_wait` 返回的 `experiment` 中可查看 completed_trials、best_trial（从 1 开始）、best_score、stop、reason、finish_requested 和 finish_acknowledged。仅统计已上报的分数。计分临时目录在任务结束时清理，配置、原始数据、最佳版本与复现命令要另存在授权目录。
- 主模型调用 `qoder_job_finish(job_id=...)` 后继续等待终态，并通过 `experiment.finish_acknowledged` 判断执行者是否已运行计分助手读取该信号（主模型只读轮询不会自动确认）。实验进入最后 10% 时间（最多提前 120 秒）会自动发出相同的收尾请求。续时只撤回尚未确认的自动提醒。信号依赖执行者检查，长命令可能来不及响应；已确认的收尾在到期时可获得一次最多 30 秒的短宽限期（不超过同步 1650 秒 / 后台 3600 秒上限，且期间 `qoder_job_wait` 和终态结果会附带 `finish_grace_sec`），未确认或宽限期满仍会强制终止。用户要求立即取消时用 `qoder_job_cancel`（不等待宽限期）。
- 例子 `qoder_compare(baseline="base", scores={"base":{"s1":8,"s2":6},"v2":{"s1":5,"s2":7}}, direction="min", split="development")`。各方案必须使用完全相同的场景 ID。该例平均改善 1，但有一个场景退步。比较均值、胜平负、最差值和不利尾部（p95 字段在最大化时对应低端第 5 百分位）。配对差的 95% 正态近似区间只作描述，尤其注意小样本与相关场景。
- 清点所有候选，包括中断任务留下的可复现实验。开发集筛选后冻结方案，再用独立保留集复测，另传 `split="holdout"`。禁止根据保留集反复调参。主模型核验关键回归与资源开销后决定是否采用。

## Credits 的来源

- `cli_final` 代表 CLI 终态用量，优先采用。缺少终态用量时，插件尝试从当前输出流和匹配项目、会话 UUID、运行时间的 Qoder CLI 本地记录恢复。只读取对应 JSONL 文件末尾至多 32 MiB。禁用会话持久化时跳过磁盘恢复。
- `partial_recovered` 只汇总已观察到的计费请求，按请求 ID 去重，可能不完整。SQLite 保存用于去重的 SHA-256 摘要。用量合计已包含 `recovered_credits`，不要重复相加。分别查看 `recovered_runs`、`recovered_requests`（单次运行）和 `unmetered`。
- `unknown` 表示证据不足，不能推定为免费。升级保留旧版记录（已有数字标为 `legacy`），不扫描或改写历史会话。账号实际扣费以服务端账单为准。

## 任务时限与续时

| 调用 | 普通任务 | 独立审查 | 实验 |
| --- | --- | --- | --- |
| qoder_ask | 300 秒 | 900 秒 | 不支持 |
| qoder_run | 600 秒 | 900 秒 | 1200 秒 |
| qoder_start | 1200 秒 | 1200 秒 | 2400 秒 |

显式 timeout_sec 优先，MCP 同步调用范围 10–1650 秒，后台调用范围 10–3600 秒。长任务和复杂审查推荐后台运行。用户给定的时限必须遵守。基线、参数和指标按批次落盘，给最终报告预留时间。

- qoder_job_wait 的 wait_sec 只决定单次等待时长，不会终止任务。后台任务进入最后 20% 时间（最多提前 180 秒）且仍可续时时，跨过预警点的长轮询会提前返回。主模型需要检查 status 和 near_timeout。
- run_sec 为出队后的运行时长，elapsed_sec 包含排队。remaining_sec 表示剩余预算，tools_used 和 last_activity_ago_sec 反映可观察到的 CLI 工具与事件，不能证明实验正常推进。长思考阶段也可能无事件。
- 确认进展且允许增加时间后，调用 qoder_job_extend(job_id=..., timeout_sec=1800) 把运行中后台任务的时限设为从原启动起算的 1800 秒，重复同一个值不会再增加时间。不会重启进程或更改权限。同步任务、已过期、取消或排队中的任务不可续时。
- 达到插件时限会终止 CLI，结果含 timeout_source、original_timeout_sec、timeout_sec 和 recovery。未返回用量时尝试按请求恢复。检查产物和外部进程后再继续，不要重复执行有副作用的步骤。

Windows 在启动 CLI 时尽早绑定独立作业对象。强制取消和超时会终止组内进程，正常完成时保留主动启动的服务。系统禁止绑定时退回进程树终止。termination_confirmed 只确认 CLI 已退出，远程任务和外部服务仍需核对。

## 主模型自动选择模式

用户只需描述任务，主模型在委派时按任务目标传入 `mode`，并用 `task_type` 独立选模型。后端按参数设置权限，不通过关键词猜测需求。不同阶段可分别选择模式。

| mode | 示例 | Qoder 工具和权限 |
| --- | --- | --- |
| local | 梳理本地仓库调用链 | Read、Glob、Grep |
| web | 查近期公开学术报告，附原文链接 | WebSearch、WebFetch，独立空目录 |
| hybrid | 对照本地实现和最新官方文档 | 本地读取与网页工具共五种 |
| execution | 修改代码、编译、运行测试 | 默认 auto，允许 CLI 判断编辑、命令和联网请求 |

前三种只读模式在三个入口统一限制工具，使用 dont_ask 和空 MCP 配置，禁止运行命令、写文件和使用自定义 Agent。网页工具由 CLI 内置，无须开启外部 MCP。`qoder_ask`、`read_only=true` 和 `task_type="review"` 省略 mode 时沿用 local，拒绝显式 execution。其余 `qoder_run` 和 `qoder_start` 默认 execution，显式传只读模式即可降为只读。执行任务可指定 permission_mode、allowed_tools 和 disallowed_tools，auto 仍可能拒绝部分操作。

web 仍需合法的绝对 cwd 供范围校验和任务归属统计。CLI 从临时空目录启动，仅加载用户级设置，禁用会话持久化，任务结束后清理目录。不要附加文件、额外目录、旧会话或工作树。过长的 web 提示词需拆分。插件自身日志和统计仍按下文设置保存。工具限制不提供操作系统级隔离。联网时只查询公开信息，避免将私有内容放入提示词或搜索请求。

当前任务状态和结果包含 `mode` 和 `permission_mode`。web、hybrid 和后台任务还会记录 `tools_used`，只读时如 CLI 报告工具清单则附 `available_tools`。若调研需要联网却没有观察到网页工具调用，返回 `research_warning`。调用记录不能证明网页内容正确，主模型要复核原文、日期和来源链接。

## 模型选择

主模型根据任务选择可选参数 `task_type`，三个执行工具共用同一套路由。未指定任何参数时默认 Qwen4-Max。Fast 仅用于对响应速度有要求的场景。额度统计用于观察，默认不设每日限制。

| task_type | 默认模型 | 默认推理强度 | 适用任务 |
| --- | --- | --- | --- |
| development | Qwen4-Max | 跟随 CLI | 功能、项目调研、Bug 修复、测试 |
| complex | Qwen4-Max | high | 并发、数据一致性、复杂实现 |
| algorithm | DeepSeek-V4-Pro | high | 算法、反例和根因定位 |
| experiment | DeepSeek-V4-Pro | high | 执行基准对比、参数搜索、仿真复测，仅限 execution |
| large_repo | Kimi-K3.1-Pro | high | 大仓库、需求和依赖分析 |
| review | GLM-5.4 | high | 独立只读审查 |
| support | Auto | 跟随 CLI | 文档、格式、辅助工作 |
| quick | Fast | 跟随 CLI | 明确需要快速响应的检索 |

优先级为显式 `model`、显式 `task_type`、环境变量 `QODER_WORKER_MODEL`、内置默认值。显式 reasoning_effort 优先。仅对表中已验证接受 high 参数的指定模型自动传入高强度，关闭思考或显式指定预算时不自动添加。返回的 reasoning_effort 表示发送给 CLI 的参数。requested_model 和 selected_model 分别表示首次选择及最后一次请求的模型或档位，model 优先取 CLI 自报值。Auto 和 Fast 的底层模型由服务决定。

重要变更由主模型按 Skill 在实现后另发独立审查，并亲自复核和测试。后端不会自行追加一次收费调用。review 强制只读、禁用旧会话和 Auto 回退。若实现者是 GLM-5.4 或要求严格 JSON，审查可指定 DeepSeek-V4-Pro，始终避免与实现者使用同一模型。主模型负责确认审查结果。

## Windows 安装与更新

需要 Python 3.11+、uv、Git 和已登录的 Qoder CLI。优先使用 `qoderclicn`，也可指定 `qodercli` 或兼容的 CLI。请先用该 CLI 的 login 命令完成登录。

```powershell
.\install.ps1
.\.venv\Scripts\python.exe -m qoder_worker.installer doctor
```

可传 `-DefaultModel Auto`、`-CliBin "C:\path\to\qoderclicn.exe"`、`-ToolTimeoutSec 1800`、`-SkipCodex` 或 `-SkipAntigravity`。更新时保留已有环境变量、启用状态和未显式覆盖的超时。安装目录需保留。更新后重新加载 MCP 或重启相应客户端，在新会话确认工具列表中有 qoder_job_finish 和 qoder_compare。

- Codex 使用 `~/.codex/config.toml` 中的 `[mcp_servers.qoder_worker]` 和 `~/.codex/skills/qoder-worker/SKILL.md`。首次更改已有配置时创建 `config.toml.qoder-worker.bak`。
- Antigravity 使用 `~/.gemini/config/plugins/qoder-worker/`，不会改主配置文件。
- doctor 用项目解释器启动独立 MCP 服务，验证协议握手、工具集合、版本和两端入口参数、技能文件。它不检查已运行客户端的缓存。
- 卸载用 `.\uninstall.ps1`。卸载会移除插件安装目录、技能目录及相应的 Codex 服务配置，保留本项目、日志和统计数据。自定义安装目录中的资料应另存。

## MCP 工具

| 名称 | 用途 |
| --- | --- |
| qoder_status | 本机 CLI 版本、登录状态、可选模型和会话列表。无法确认登录时返回 null |
| qoder_ask | 同步只读调研，支持 local、web、hybrid |
| qoder_run | 同步执行，默认 auto，可指定只读模式。客户端发送取消通知时终止对应任务 |
| qoder_start | 后台任务，返回 job_id。支持四种模式和执行任务独立 worktree |
| qoder_job_wait | 不传 ID 列出当前服务任务，传 ID 等待（单次最长 600 秒，临近超时自动提前唤醒）或查历史。wait_sec=0 立即返回 |
| qoder_compare | 本地按相同场景比较基线和候选，不调用 CLI |
| qoder_job_finish | 请求运行中的实验保留结果并正常结束 |
| qoder_job_extend | 到期前提高运行中后台任务的总时限，最长 3600 秒 |
| qoder_job_cancel | 请求停止任务，检查 status 和 termination_confirmed。不会撤销已完成的修改 |
| qoder_stats | 按本地日历 today、week、month、all 查询，可传 cwd 和 task_id。统计各项目、模型、完成率、平均耗时、重试、超时和已报告 Credits |

同步和后台共用进程管理器。每个 MCP 服务默认最多同时运行 3 个任务，同一服务中相同 cwd 的普通写任务串行执行，额外任务排队，上限 50 个。同步执行超时上限 1650 秒，后台 3600 秒，从出队开始计时。客户端超时可能包含排队和收尾时间，长任务应直接使用后台模式。取消轮询不会取消后台任务。停止进程依赖客户端转发取消通知，强制结束宿主进程可能不触发清理。

任务必须传入绝对 cwd。除 web 模式外，长提示词会转为临时附件，Windows 同时按转义后的 UTF-16 命令行长度判断。遇到明确的模型不可用错误且尚无会话、执行活动或用量证据时，独立审查以外的任务可回退一次 Auto，严格指定模型时传 model_fallback=false。默认响应上限保留调研 16,000 字符、执行 20,000 字符，可调到 100,000。单条流事件或同步响应超过 200 万字符时报告解析失败。

## 验收和工作树

- `completed` 代表 CLI 正常结束并返回最终答复。检查 `permission_denials`、`worker_report`、`verification.worker_reported`。主模型仍需独立验收，插件返回的 `verification.status` 为 `unverified`。结构化报告取决于模型是否按要求输出。
- `git.changed_during_run` 比较执行前后状态、已有改动的内容哈希、暂存记录和提交变化。路径相对 git.root，最多列 100 项。同期其他进程的修改也会计入。忽略文件、执行中已还原的临时修改和子模块内部细节需要单独检查。diff_stat 包含原有修改。未跟踪内容需直接打开，非 Git 目录检查 review_available 和 warning。
- 指定 worktree 时创建基于 HEAD 的独立分支与同级目录。只接受简短字母、数字、下划线和连字符名称。未提交修改不会带入。返回 worktree.path、branch、base_commit、source_root、source_dirty_excluded 和 pending_review。overlap_checked 为真时，source_overlaps 列出与主目录本地修改和新增提交路径的交集，仍需检查实际内容。返工用实际 cwd 和 session_id。
- 主模型逐项检查工作树与目标目录的路径交集、冲突和测试，再将授权范围内的修改集成到目标目录并复测。服务本身不自动提交、合并、删除分支或清理工作树。失败或取消后检查 `git worktree list` 和保存的路径，保护未集成内容。

## 配置与数据

下列变量可在对应服务的 env 中设置。项目路径限制和 CLI 工具限制属于应用层控制，不能提供操作系统级隔离。只向可信项目授予命令及文件权限。bypass_permissions 必须显式选择。只读任务禁用额外 Agent 与 MCP。Qoder 自身会话、附件和项目设置仍受其 CLI 配置影响。

| 环境变量 | 默认行为 |
| --- | --- |
| QODER_CLI_BIN / QODER_WORKER_MODEL | 自动发现 CLI / 未指定 model 和 task_type 时覆盖默认 Qwen4-Max |
| QODER_WORKER_HOME | `~/.qoder-worker`，存放日志和 history.sqlite3 |
| QODER_WORKER_MAX_JOBS | 3，允许 1 至 16，每个服务独立限制 |
| QODER_WORKER_DAILY_CREDITS | 0 关闭限制。正整数按已记录用量在启动前检查，无法硬性限制并行或单次消耗 |
| QODER_WORKER_ROOTS | 默认不限定目录。Windows 用分号列出允许的绝对根目录，覆盖 cwd、add_dirs、附件。独立工作树需要允许仓库的父目录 |
| QODER_WORKER_DROP_ENV | 额外过滤的变量名，逗号分隔。默认过滤常用 OpenAI、Anthropic、Gemini、GitHub 密钥变量 |
| QODER_WORKER_LOGS / QODER_WORKER_LOG_DAYS | off 关闭答复日志，默认开启、保留 14 天。写入时清理，最多 100 份、约 50 MiB |

日志仅记录最终答复和有限的错误诊断，单份最多约 200 万字符。不会主动记录原始命令行、提示词和完整事件流。自动脱敏只能覆盖部分常见格式，敏感场景请关闭日志。旧版日志仍可能包含原始内容。SQLite 保存任务分组和阶段、编辑和命令调用标记、自报验证状态、任务 ID、项目路径、模型、耗时、已报告用量、状态与工作树信息，服务重启后能按 ID 读取已记录摘要。不会恢复运行中的进程。缺失用量的任务不计入 Credits 合计，查看 metered_runs 确认覆盖范围。

## 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
# 可选，实际调用 Qoder 做网页搜索与抓取、混合调研、本地检索、写入和运行测试、参数对比、独立审查临时样例，会产生 Credits 消耗
$env:QODER_LIVE_TEST = "1"
try {
    .\.venv\Scripts\python.exe -m unittest discover -s tests -p test_mcp_integration.py -v
} finally {
    Remove-Item Env:QODER_LIVE_TEST
}
```


### 可选模型对比

`.\.venv\Scripts\python.exe tests/compare_models.py --live` 在临时目录逐个测试六个候选项，使用真实 Credits。可追加 `--models Qwen4-Max DeepSeek-V4-Pro GLM-5.4 Kimi-K3.1-Pro --effort high` 指定对象和参数。每次请求包含一道 SQLite 编程题和一道区间合并审查题。脚本在只读内存数据库对照 6 组未公开给模型的输入，并分别记录审查行号、严格 JSON 合规性、耗时及用量。小样本用于兼容性和回归观察，无法推断长期正确率或平均成本。
