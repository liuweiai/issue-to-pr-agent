# Issue-to-PR 受控代码维护 Agent

把一个 GitHub Issue 变成可审阅的 Python 补丁。维护者能看到**缺陷在旧版上怎样复现、候选代码改变了什么、哪些测试通过了**，再决定是否创建 Draft PR。遇到不清楚的需求，Agent 会暂停提问。PR 收到有效评审意见或 CI 失败证据后，可以在原分支修订一次，仍须另行批准。

项目面向单仓库、单机、可信操作者。LangGraph 管理澄清与审批中断，SQLite 持久化排队任务和 Trace。DeepSeek 通过 MCP 检索结果生成候选，执行器在隔离的 Docker 里运行 pytest。每次最多改 3 个 Python 源文件，不自动合并。

[开始演示](#运行演示) · [接入真实仓库](#接入真实仓库) · [故障演练](#并发去重与崩溃恢复) · [Webhook 与排障](docs/OPERATIONS.md) · [检索对照与费用](#完整函数覆盖与修复成本) · [历史发布样本](https://github.com/liuweiai/issue-to-pr-agent/pull/2)

**一个容易漏判的补丁**。`humanize` 的一个旧候选通过了 296 项原有测试，却把 `999.9 V` 显示成 `1 kV`，丢失了要求保留的三位有效数字。加入维护者确认的复现样例后，这版候选未获放行。后续补丁返回 `1.00 kV`，通过专项验证后才进入审批。[回放记录](evidence/verification-results.json)

![本机评测页展示专项验证拦截错误补丁，以及两种上下文策略的通过数与费用](docs/evaluation.png)

## 运行演示

准备 Python 3.11 或更高版本、Git 和运行中的 Docker。首次使用时在项目目录执行以下 PowerShell 命令。演示无需模型密钥或 GitHub 账号。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
docker build --tag issue-agent-sandbox:0.1 sandbox
```

如果 Docker Hub 镜像站返回 401，可使用以下构建命令。本机使用了这条命令。

```powershell
docker build --build-arg PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim --tag issue-agent-sandbox:0.1 sandbox
```

```powershell
.\.venv\Scripts\python.exe -m issue_agent --demo serve --port 18765
```

打开 [本机审批台](http://127.0.0.1:18765)，选择一个入口。

| 操作 | 可以现场核对的结果 |
| --- | --- |
| **体验提问与回答** | Agent 询问连续空格的处理方式。等待期间可以重启服务，回答“是”后从原任务继续。其他规则转人工。 |
| **演示重试与专项验证** | 前两次 pytest 失败。第三版把 `"  Hello   World  "` 转成 `"hello-world"`。对照基线、候选、期望和 diff 后决定是否模拟发布。[审批页截图](docs/review.png) |
| [评测与案例](http://127.0.0.1:18765/evidence) | 查看已归档的历史缺陷，切换自然回放与固定查询，按题展开成功、失败和用量，核对哪些目标函数仍未完整显示。 |

演示使用固定候选、真实 Git 快照、MCP 与 Docker。批准只会在本机生成模拟收据。拒绝会清除活跃候选并保留历史 diff。也可用 `python -m issue_agent demo` 直接生成一条待审任务。下面的命令可查看最近任务和完整 Trace。

```powershell
.\.venv\Scripts\python.exe -m issue_agent --demo list
.\.venv\Scripts\python.exe -m issue_agent --demo trace <任务ID> --summary
```

## 接入真实仓库

1. 复制 `agent.example.toml` 为 `agent.local.toml`。填写本地仓库目录、GitHub 的 `OWNER/REPO`、基线分支、生产源码目录和测试目录。让本地基线分支与 GitHub 上的该分支指向同一提交。
2. 在进程环境中配置 `DEEPSEEK_API_KEY`。`GITHUB_READ_TOKEN` 用于读取 Issues 和 Contents，跟进 PR 时还需要 Pull requests 和 Checks 读权限。审批发布使用独立的 `GITHUB_TOKEN`，限定目标仓库，允许读 Issues、读写 Contents 和 Pull requests。不要将凭据写入配置文件、Issue 或复现样例。
3. 启动真实审批台，浏览器打开 [本机 18766 端口](http://127.0.0.1:18766)，粘贴配置仓库内的开放 Issue 地址，可选填复现 JSON，再点“加入队列”。`serve` 自带后台执行器。这里用不同端口，方便和离线演示并行。

```powershell
.\.venv\Scripts\python.exe -m issue_agent serve --port 18766 --workers 2 --timeout 600
```

也可从另一终端用 `python -m issue_agent run --issue https://github.com/OWNER/REPO/issues/123 --enqueue` 提交。去掉 `--enqueue` 则由当前命令直接执行到下一个暂停点。相同仓库、分支、Issue 的活动任务会复用，复现样例冲突时拒绝替换。

维护者有可复现的输入时，可以用 `--repro` 附上经过确认的 JSON。例如，下面的例子固定 `humanize` 的单位换算精度。

```json
{"module":"humanize","function":"metric","args":[999.9,"V"],"expected":"1.00 kV"}
```

将它保存为 `repro.json`，再运行 `python -m issue_agent run --issue https://github.com/OWNER/REPO/issues/123 --repro repro.json`。本地 Issue 同样支持 `--file issue.json --repro repro.json`。当前支持固定仓库内返回 JSON 值的公开 Python 函数，`kwargs` 可选。升级后首次使用需要重新构建沙箱镜像。

同一个复现例先在固定基线上运行，再验证通过原有 pytest 的候选。审批页展示期望值、基线输出和候选输出。基线必须先观察到不一致，候选必须匹配期望。专项断言失败会消耗原有修复预算并把实际值和期望值交给下一轮。无法复现或无法取得实际值时转人工处理。复现输入与两次结果纳入审批指纹。缺少复现样例的任务在审批页标记为“待人工验证”。隐藏评测断言另由评测器执行。

```powershell
.\.venv\Scripts\python.exe -m issue_agent show <任务ID>
.\.venv\Scripts\python.exe -m issue_agent approve <任务ID> --digest <review_digest> --note "已核对 diff 和 pytest"
.\.venv\Scripts\python.exe -m issue_agent reject <任务ID> --digest <review_digest> --note "需要重新实现"
.\.venv\Scripts\python.exe -m issue_agent resume <任务ID>
.\.venv\Scripts\python.exe -m issue_agent observe-merge <任务ID>
```

使用 `run --file issue.json` 可提交只含 `title` 和 `body` 的本地 Issue，审批后停在 `reviewed`。审批台只监听 `127.0.0.1`，记录启动进程的本地操作者身份。任务数据和复盘日志保存在配置指定的 SQLite 数据库。

工作负载接受最多 800 个普通 Git 跟踪文件和 8 MiB 的仓库快照。每个候选可修改最多三个已跟踪的 UTF-8 Python 源文件，源码目录由 `editable` 指定。测试目录、测试文件、pytest 配置和 GitHub 工作流受写入限制。容器默认使用 Python 3.12 和 pytest，项目依赖可由操作者预装进可信镜像。DeepSeek 会接收 Issue、检索出的源码和测试反馈。仓库接入前应确认这些数据允许交给所选模型服务。

## 状态与行为

```mermaid
stateDiagram-v2
    [*] --> intake
    intake --> submitted: 固定基线
    submitted --> located: 检索固定 Git 提交
    located --> awaiting_input: 需要维护者澄清
    awaiting_input --> submitted: 答复匹配问题 ID
    awaiting_input --> cancelled: 取消
    located --> submitted: 申请一次补检索
    located --> patched: 校验模型的结构化补丁
    located --> needs_human: 越界或无法形成补丁
    patched --> submitted: pytest 失败或超时，仍有重试额度
    patched --> submitted: 候选内容重复，复用已有失败证据
    patched --> needs_human: 达到熔断阈值
    patched --> submitted: 专项验证不匹配且预算足够
    patched --> pending_approval: pytest 与已配置的专项验证通过
    pending_approval --> rejected: 拒绝
    pending_approval --> cancelled: 取消
    pending_approval --> reviewed: 本地任务确认
    pending_approval --> approved: 人工批准发布
    approved --> publishing: 校验审批与测试证据
    publishing --> pr_created: 创建或恢复同一 PR
    pr_created --> [*]: 只读核验合入结果
```

图中每次运行对应一个任务 ID。PR 反馈最多触发一个**独立修订任务**，从同一基线重新检索、生成、测试、审批。新任务会展示相对草稿的增量和相对基线的完整 diff。发布器仅向原 Draft PR 的预期提交追加一次修订。若远端提交或反馈已变，停止写入。[运行手册](docs/OPERATIONS.md) · [完整链路测试](tests/test_delivery_lifecycle.py)

- **单 Agent 编排**。LangGraph `StateGraph` 用条件边连接定位、生成补丁和测试，失败最多重试两次。到达审批节点后，`interrupt()` 携带任务 ID 和审阅指纹挂起。SQLite checkpointer 按任务 ID 保存图进度，业务库在同一事务里保存候选状态和审计事件。两类记录使用独立的表。重启时在任务锁内核对业务状态，处理业务事务已提交、图检查点尚未写完的情况。
- **工具结果协议**。调用前落盘 `tool.dispatch`，返回后落盘 `tool.result`。错误结构包含 `status`、`error_type`、`retryable` 和 `retry_after`，例如 HTTP 429 会归类为 `RateLimited`。服务端返回等待秒数时，最早恢复时间会写入 SQLite，提前恢复会读到同一状态。
- **外部熔断与有限反思**。每任务默认 24 次工具派发、最多三次模型调用与两次反思。同一工具连续三次失败会熔断，别的工具成功不会重置它的失败计数。反思向模型传入错误类别、上轮 diff、有限的 pytest 输出和下一步策略。相同候选内容在同一任务已触发 pytest 断言失败时，跳过重复 Docker 执行，并把已有证据交回规划。该判断按实际候选内容识别 A→B→A，超时和启动故障会走独立路径。
- **沙箱执行**。容器使用固定镜像 ID、固定 pytest 入口、无网络、非 root、只读根文件系统、受限 tmpfs、CPU、内存、PID、执行时间及输出大小。测试快照经 stdin 送入容器。GitHub 与 DeepSeek 凭据留在主进程。
- **审查绑定**。审批指纹覆盖目标仓库、基线、候选文件内容、diff、测试结果和理由。发布前重新核对指纹与快照，并检查 GitHub 基线。远程发布用稳定分支名和审批标记恢复，已存在的分支还会核对提交父节点和完整 Git 树。最终产物是 Draft PR，合并操作由 GitHub 上的维护者处理。
- **队列与恢复**。Web、Webhook 和 `--enqueue` 共用 SQLite 队列，执行器按租约领取任务并定期续租。回复与审批使用一次性问题 ID 或审批指纹。等待期间释放并发名额。已消耗的模型和工具额度在重启、回答后仍保留。取消与审批在同一数据库串行提交，先成功的一方生效。
- **回放**。本机 Trace 包含首次排队时长、调用参数及耗时、基线、检索命中、每轮补丁与 token、pytest、反思、熔断、审批和发布结果。`queue_ms` 统计提交到首次执行的时间。PR 检查、修订与合入结果分别留痕。数据库管理者能够改写本地数据。

GitHub 读写接口和 Docker 隔离参数见 [GitHub Git Database](https://docs.github.com/en/rest/guides/using-the-rest-api-to-interact-with-your-git-database)、[创建 PR](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request) 及 [Docker run 参数](https://docs.docker.com/reference/cli/docker/container/run/)。

### 并发去重与崩溃恢复

一次本机演练向回环 Webhook 发送同一 Issue 的 **24 次签名请求**。4 个并发客户端使用 8 个不同投递 ID，每个 ID 重复 3 次。24 次请求均被接收，数据库只生成了 **1 个任务、1 条作业**。独立执行进程在模型调用记账后、返回结果前退出。恢复进程提前领取失败，等待原租约过期后使用新租约和原执行截止时间继续。

| 中断点 | 恢复结果 |
| --- | --- |
| 第 1 次模型派发已记录，尚无返回值 | 第 2 次派发继续处理，前一次额度保留 |
| 原执行进程退出，无人续租 | 本次从检查到重新领取等待 56.474 秒，租约总长 60 秒 |
| 修复通过 Docker pytest | 状态停在 `pending_approval`，发布调用 0 次，队列剩余 0 条 |

使用真实 HTTP、SQLite、Git、MCP 和 Docker，GitHub 与模型响应为本地替身。它验证单机范围内的去重、崩溃恢复和审批边界，无法确定外部服务在连接丢失前是否已处理或计费。复跑会实际等待租约过期，不需要密钥。[演练实现](tools/queue_recovery.py) · [归档结果](evidence/queue-recovery.json) · [回归断言](tests/test_recovery_drill.py)

```powershell
python -m tools.queue_recovery --report .state/queue-recovery.json
```

## MCP 只读检索

Agent 的定位阶段用 MCP 客户端经 stdio 握手并调用同一个 `search_repository(query, limit)`，结果必须匹配任务固定的基线 SHA。Trace 中的 `search_repository` Span 会记录 `transport=mcp_stdio`、检索耗时和命中。Claude Desktop 或 Cursor 也可以通过下方配置调用。将两个路径换成实际绝对路径，基线更新后重启外部 MCP 进程。实现使用 [MCP Python SDK 1.x 的 stdio 接口](https://py.sdk.modelcontextprotocol.io/v1/)。

默认 `retrieval_mode = "hybrid"`。索引按仓库、提交 SHA、允许检索的文件和向量模型隔离，保存在任务库旁的 `vector-index/`。首次查询将 Python 函数及模块代码分块并记录原始行号，sqlite-vec 运行余弦 KNN，随后用倒数排名融合（RRF）合并关键词和向量候选。第二次查询可复用索引。运行 `python -m issue_agent --demo search "slug"` 查看实际的模型、命中行号、建库耗时和缓存状态。任务 Trace 的 `locate.data.retrieval` 记录每次定位采用的策略，向量库或模型不可用时会记录关键词回退及原因。设置 `retrieval_mode = "lexical"` 可运行关键词基线。

默认 `embedding_model = "hash"` 使用 512 维哈希词元向量，可离线运行。要使用预训练文本向量，安装 `python -m pip install -e ".[semantic]"`，并事先在本机下载模型。下面的准备命令仅下载公开权重并用常量字符串初始化模型。后续 MCP 查询通过 FastEmbed 的 `local_files_only=True` 使用本地模型。

```powershell
python -c "from fastembed import TextEmbedding; m=TextEmbedding('sentence-transformers/all-MiniLM-L6-v2', cache_dir='.state/embedding-models'); next(m.query_embed('ready'))"
```

在 `agent.local.toml` 的 `[agent]` 下配置模型和缓存目录。缓存路径相对于配置文件。

```toml
retrieval_mode = "hybrid"
embedding_model = "fastembed:sentence-transformers/all-MiniLM-L6-v2"
model_cache = ".state/embedding-models"
```

```json
{
  "mcpServers": {
    "issue-agent-repository": {
      "command": "C:/path/to/issue-to-pr-agent/.venv/Scripts/python.exe",
      "args": ["-m", "issue_agent", "--config", "C:/path/to/issue-to-pr-agent/agent.local.toml", "mcp"]
    }
  }
}
```

### 检索对照实验

用 3 个开源 Python 仓库的 10 个历史 Issue，在同一批修复前提交上比较关键词与混合检索。每题输入 Issue 标题与描述，取前三个源码文件。目标函数命中指返回的行号至少有一行落在该函数内。重复查询用于计时，召回率的分母按不同人工标注目标计算。

| 检索策略 | 目标文件命中 | 目标函数命中 | 留出库目标函数命中 |
| --- | ---: | ---: | ---: |
| 关键词 | 8/11 | 5/13 | 2/2 |
| 关键词 + 512 维哈希向量 | 9/11 | 8/13 | 2/2 |
| 关键词 + 本地 MiniLM（384 维） | 11/11 | 9/13 | 2/2 |

MiniLM 组在本机运行 30 次查询，其中 3 次首次构建仓库索引。包含建库的 P95 为 20.77 秒，27 次缓存命中的 P95 为 341 毫秒。计时包含本地编码与检索，修复模型、MCP 传输和 pytest 单独计量。两条留出用例三种方式均命中。端到端修复率需要另行通过独立断言评测。[离线哈希对照](evidence/retrieval-comparison.json) · [MiniLM 对照与模型校验值](evidence/retrieval-comparison-minilm.json)

### 跨提交向量复用

新提交仍按仓库、Git SHA、允许路径和模型建独立的查询索引。对同一仓库和模型，SQLite 缓存按实际送入模型的片段内容摘要复用向量。新提交的文件、行号和权限范围由当前快照生成。Trace 的 `locate` 事件记录本次新计算和复用的块数、向量生成耗时。两个冷建库写入同一缓存时，SQLite 串行提交。超过锁等待时间的请求回退到关键词检索，并保留占用原因。

在两个公开仓库的相邻历史版本上，先为旧提交建库，再对目标提交分别全量编码和复用旧向量。目标提交两组都从空查询索引开始，计时排除模型初始化。每个仓库执行一次配对查询，返回的路径、排序和行号一致。

| 仓库 | 新提交代码块 | 复用向量 | 全量建库 | 复用建库 |
| --- | ---: | ---: | ---: | ---: |
| boltons | 1,352 | 1,246 | 79.76 s | 7.02 s |
| humanize | 77 | 41 | 5.89 s | 2.38 s |

用相同模型和归档可复现。每次运行创建独立的实验目录。首次使用任一模型与仓库组合仍需填充缓存。[跨提交对照明细](evidence/vector-index-reuse.json)

```powershell
python -m issue_agent.vector_index_eval --repo boltons --embedding-model fastembed:sentence-transformers/all-MiniLM-L6-v2 --model-cache .state/embedding-models --report .state/vector-index-boltons.json
```

运行历史基线验证会准备固定提交的归档。检索评测从本地缓存读取归档，缺少所选快照时返回失败。

```powershell
python -m issue_agent history --split all --verify-only
python -m issue_agent.retrieval_eval --split all --top-k 3 --baseline evidence/retrieval-comparison.json --report .state/retrieval-comparison.json
python -m issue_agent.retrieval_eval --split all --top-k 3 --embedding-model fastembed:sentence-transformers/all-MiniLM-L6-v2 --model-cache .state/embedding-models --report .state/retrieval-minilm.json
```

## Issue 级评测

### 完整函数覆盖与修复成本

从 `packaging` 的失败案例出发，先固定检索结果，再比较模型能看到多少实现。`window` 取命中行附近的文本，`ast` 按抽象语法树展开完整函数，新增的 `linked-ast` 还会找同文件内的构造函数和最多两层直接调用，去掉重叠片段。每文件上限 14,000 字节，最多额外选 8 个函数。默认配置仍为 `focused-ast`，只在模型申请补检索时展开函数。要试用新策略，可在 `[agent]` 下设置 `context_strategy = "linked-ast"`。

| 离线样本与检索方式 | 行窗口 | AST | 关联 AST | AST → 关联 AST 源码总字节 |
| --- | ---: | ---: | ---: | ---: |
| [原 10 题，哈希混合检索](evidence/context-retrieval-existing.json) | 4/13 | 8/13 | **9/13** | 228,067 → 222,456 |
| [新增 5 题，哈希混合检索](evidence/public-retrieval.json) | 2/5 | 3/5 | **4/5** | 98,148 → 107,487 |
| [新增 5 题，MiniLM 混合检索](evidence/public-retrieval-minilm.json) | 2/5 | 3/5 | **4/5** | 98,808 → 103,683 |
| [补检索留出 4 题，哈希混合检索](evidence/context-retrieval-holdout.json) | 1/5 | 1/5 | 1/5 | 125,814 → 119,610 |
| [补检索留出 4 题，MiniLM 混合检索](evidence/context-retrieval-holdout-minilm.json) | 1/5 | 1/5 | 1/5 | 101,583 → 95,423 |
| [跨仓库留出 6 题，哈希混合检索](evidence/context-retrieval-broad.json) | 2/7 | 4/7 | 4/7 | 126,290 → 114,985 |
| [跨仓库留出 6 题，MiniLM 混合检索](evidence/context-retrieval-broad-minilm.json) | 2/7 | 5/7 | 5/7 | 129,831 → 118,994 |

每行的三个策略使用相同的 Top-3 源文件、命中行与输入问题。分母是按题标注的目标函数数，分子是完整定义可见的数量。字节只含本组各题的源码片段，不含测试、提示词或模型输出。新策略多覆盖了 `boltons.strutils.iter_splitlines` 和 `packaging` 的 `SpecifierSet.__init__`。`packaging-spaced-constraint` 仍漏掉 `_try_parse_specifier_set`，它在命中入口的第三层调用中。

**把同一策略放到另 6 个仓库后，收益发生了变化。** 后四行复用早期实验的 10 道留出题，涉及 Click、Pluggy、attrs、python-semver、wcwidth 和 more-itertools。这些题以往已做过评测。对照 AST，关联 AST 在哈希组仍覆盖 5/12，在 MiniLM 组仍覆盖 6/12。源码从 252,104 降至 234,595 字节、从 231,414 降至 214,417 字节，分别减少 6.9% 和 7.3%。新增 5 题的源码量反而增加。当前保留原默认策略，避免将字节降幅当成 token 成本或修复率改善。

**样本口径**　共计 **11 个仓库、25 个历史缺陷**。`history --split all` 保留原 8 题开发集和 2 题留出集。`context-holdout` 另有 4 题，`retrieval_repair_eval --split broad_holdout` 有 6 题。新增 [public 组](issue_agent/public_cases.py) 包含 MarkupSafe 1 题、Tomli 2 题、packaging 2 题，前两个仓库是新来源。这 5 题参与过策略开发，归入公开回归。四组逐题验证了选定原测通过、旧版目标断言失败、上游修复版目标断言通过。基线合格只说明这道题可用来测修复。[新增用例基线及跳过数](evidence/public-controls.json) · [复现四组检查](docs/OPERATIONS.md#验证与设计参考)

**真实修复结果尚未测得。** 2026-12-19 的 DeepSeek 预检返回 HTTP 402，新增 5 题没有进入配对修复。上表只支持对函数覆盖和片段大小的判断。待模型可用后，使用下面的最后两条命令或在 Actions 手动选择 `live_eval=true`、`live_suite=public`。两组使用同一模型与提示模板，每题每组 1 轮，各有 3 次尝试。候选至少要有 1 轮通过原有测试和独立断言。

```powershell
python -m issue_agent history --split public --verify-only --report .state/public-controls.json
python -m issue_agent.retrieval_eval --split public --top-k 3 --baseline evidence/public-retrieval.json --report .state/public-retrieval.json
python -m issue_agent history --public-report --split public --compare-context --baseline-context ast --candidate-context linked-ast --k 1 --jobs 2 --min-resolved 1 --model-preflight --input-usd-per-million 0.30 --output-usd-per-million 1.20 --report .state/public-paired.json
python -m tools.ci_summary public
```

**已有模型记录的离线复算**。对 [4 题逐轮报告](evidence/context-holdout-replay.json) 中的每个“用例、重复序号”配对。每组 8 轮，费用计入失败尝试。按输入与输出每百万 token 分别 0.30 和 1.20 美元做统一情景估算，未区分缓存和时段，实际账单可能不同。[定价参考](https://api-docs.deepseek.com/quick_start/pricing/) · [逐对结果与成本](evidence/context-paired-cost.json)

| 实验 | 行窗口通过轮次 | 补检索 AST 通过轮次 | 每通过一轮分摊费用，行窗口 → AST |
| --- | ---: | ---: | ---: |
| 自然回放 | 2/8 | 1/8 | $0.0298 → $0.0723 |
| 固定查询 | 0/8 | 4/8 | 无通过轮次 → $0.0139 |

```powershell
python -m issue_agent score evidence/context-holdout-replay.json --input-usd-per-million 0.30 --output-usd-per-million 1.20 --report .state/paired-score.json
```

`score` 可在无模型、无 Docker 的环境重算归档。未传单价时美元费用为 `null`。零通过时每次成功分摊费用及 token 均为 `null`。实时修复验收还会校验用例清单、实验组、轮次、用量和汇总计数，即使 `--min-resolved 0` 也要求数据完整。详见 [验收逻辑](issue_agent/scorecard.py) 和 [门禁回归](tests/test_history_cli.py)。

### 混合检索能否提高修复成功率

新增留出集包含 python-semver、wcwidth 和 more-itertools 的六个行为回归。每题固定到修复前和已修复的公开 Git 提交。评测先在隔离 Docker 中确认原有测试通过、独立断言在修复前失败且在上游修复后通过。只有通过这三项控制的 Issue 才进入配对实验。

两组用同一 DeepSeek 模型、提示词、补检索策略、调用预算和 Docker 镜像。每对试验分别创建本地任务，按固定随机种子交替执行顺序。模型只看到 Issue 和工作流检索到的代码。评测器在候选通过原有测试后另跑独立断言。报告记录各组独立通过数、单边通过用例、函数覆盖，以及全部试验 token 除以成功次数。索引在修复计时前预热。

```powershell
python -m issue_agent.retrieval_repair_eval --split broad_holdout --fetch-archives --verify-only --report .state/repair-controls.json
python -m issue_agent.retrieval_repair_eval --split broad_holdout --repeats 2 --jobs 3 --seed 1 --model-cache .state/embedding-models --report .state/retrieval-repair.json
```

第一条命令下载并校验固定公开源码归档，也可以用已有缓存执行。第二条命令用 `DEEPSEEK_API_KEY` 运行实际修复，每次试验使用独立 SQLite 任务记录，候选停在本地审批前。缺少快照、控制不成立或实际检索路线与配置不一致时，报告标明受影响的样本并返回失败。

完整第一轮覆盖全部六题。目标函数锚点指返回的行号落在标注函数内，完整函数覆盖要求整个定义都进入提示词。

| 完整第一轮 | 关键词 | 关键词 + MiniLM |
| --- | ---: | ---: |
| 首轮 Top-3 目标函数锚点 | 4/7 | 6/7 |
| 最终提示词覆盖的完整函数 | 5/7 | 5/7 |
| 通过独立断言的 Issue | 4/6 | 4/6 |
| 每次成功修复分摊 token | 37,817 | 36,352 |

两组修复了同样四题。MiniLM 在 `wcwidth-oversized-prefix` 多命中两个目标函数锚点，但两个完整定义都没有进入上下文，两组候选都因替换锚点无法唯一匹配而停止。第二轮有四对遇到 DeepSeek HTTP 402，报告保留原始失败记录。合并两轮的八个有效配对，两组均通过四次，每次成功修复分摊约 45,715 与 48,069 token。第二轮的两个有效配对来自同一个仓库，成本比较以完整第一轮和逐题记录为准。[逐题配对评测](evidence/retrieval-repair-holdout.json)

### 合成回归与工具异常

```powershell
.\.venv\Scripts\python.exe -m pytest -q --require-docker
.\.venv\Scripts\python.exe -m issue_agent eval --k 2 --jobs 3 --report .state/v2-golden-k2.json
.\.venv\Scripts\python.exe -m issue_agent eval --k 2 --jobs 2 --planner deepseek --report .state/v2-deepseek-k2.json
.\.venv\Scripts\python.exe -m issue_agent experiment --k 2 --report .state/loop-experiment.json
```

42 条合成 Issue 由 30 条开发回归和 12 条冻结留出场景组成。用 `--split dev` 或 `--split holdout` 单独运行。留出用例包含描述不清、多文件、重复候选、A→B→A、恢复后可修复的重复候选、调用预算、工具超时与权限错误。分隔的是测试场景与预期结果，仓库仍是合成 Python 项目。独立断言只交给评测执行器。固定方案评测中的 `visible_only` 故意生成只通过公开测试的补丁，评测拒绝发布并把修复计为失败。评测会保存 JSON 并返回退出码 1，pytest 验证这次拦截符合预期。

| 指标 | 分母与计算方式 |
| --- | --- |
| 工具路由准确率 | 对比每条用例的预期路由与 Trace 中搜索、模型、pytest、发布的实际派发序列，漏派或多派都算错。该路由由编排器决定。 |
| 工具参数准确率 | 对检索 SHA、查询与 Top K、模型上下文的目标文件、pytest 镜像及目录、发布指纹按次检查。 |
| 检索 Recall@6 | MCP 前六个源码候选命中的预期文件数除以全部预期文件数。未命中后由回退加入的文件单独保留在 Trace。 |
| 独立测试通过率、任务成功率 | 均以应修复试验为分母。前者要求未提供给模型的断言通过，后者还要求完成模拟发布。 |
| 正确失败率 | 以预期应熔断的试验为分母，要求最终状态、具体停止原因、无发布动作全部符合预期。 |
| `pass^k`、人工接管率 | 前者表示同一 Issue 的 k 次试验都达到预期，后者统计需要人工处理的异常或漏判。常规审批和预设人工拒绝有独立 Trace。 |
| P95、平均步数、单任务成本 | 延迟包括模型、MCP、Docker 和评测独立断言。步数为真实工具派发数。模型费用按读取的 token 估算。 |
| 已合入 diff 行比例 | `observe-merge` 只读比较已审批增删行和真实合并提交相对第一父提交的增删行，用文件路径、增删方向、原始行内容做多重集匹配。合成评测、未合并或无法判定完整合并边界时为 `null`。 |

本地生成的原始试验报告包含 `state_file`、`trace_id` 和 Docker 镜像 ID。用 `trace <TraceID> --state <state_file> --summary` 回放，公开摘要不包含本机数据库。新故障先保留 Trace，随后补充开发回归用例与独立预期，再用 `--case` 验证修复。下一轮留出发布保持独立场景，用 `--compare` 对比同一规划器、相同用例、k、并发数和指标版本的报告。

### 对照实验和架构取舍

实验的两组都保留三次尝试上限、结构化错误和审批门。两组用相同的模型替身、固定测试、Issue 与 Docker 镜像，唯一变量是是否复用已失败的候选内容。观察实际 pytest 调用数、重复调用数、工具步数，以及有第三次修复机会的用例是否继续通过。旧版基线已有尝试上限，因此实验衡量重复执行开销与正确熔断，历史无限循环没有对应实测。

这个工作流的关键路径是依赖链。补丁依赖 Git 基线和检索结果，测试依赖候选内容，创建 PR 依赖审批绑定的同一份测试证据。单 Agent 产生可替换的候选，确定性执行器负责并发排他、工具预算和发布。在当前单仓库范围，额外 Agent 需要共享同一份候选指纹、审批和恢复状态，关键路径仍受这些依赖约束。此处的工程取舍来自状态约束和 Trace，项目没有多 Agent 性能对照。

LangGraph 恢复中断时会从中断节点的开头重放。澄清答复和审批决定先写入业务库，恢复时核对问题 ID 或审批指纹。发布使用独立节点，重新验证已审批的内容，并按稳定分支名和审批记录恢复。检查点持有路由与中断信息，源码快照通过运行时上下文传递。可从独立的 CLI 进程连续执行 `--demo show`、`--demo approve` 和 `--demo resume`，观察同一任务的模拟收据。[LangGraph 中断与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)

真实模型评测可用 `--input-usd-per-million` 与 `--output-usd-per-million` 记录统一输入和输出单价估算，未设置单价时保留 token 并将费用留空。估算按总输入 token 计算，实际扣费取决于缓存和时段。价格与模型标识见 [DeepSeek 官方文档](https://api-docs.deepseek.com/quick_start/pricing/)。

### 本机验收证据

- **工具合同与正确失败**。42 条分层用例各运行两次，82/84 达到预期，`pass²` 为 41/42。两次修复失败来自同一个预设漏判用例，独立断言两次都拒绝了候选。应熔断的 18/18 次均命中指定原因，接管率为 20/84。预期路由与参数检查各为 370/370，搜索召回为 94/94 个预期文件。
- **模型与独立断言**。实际 DeepSeek 在 27 个可修复合成场景中完成 54/54 次，包含 3 条留出场景，P95 为 10.25 秒。平均单任务费用估算为 0.000489 美元。另做了一轮故障注入，先用固定方案触发 pytest 断言，再让真实模型读取结构化反馈并生成带反思的第二版补丁，公开测试和独立断言均通过。
- **重复执行对照**。每组对三个相同场景各跑两次。开启候选去重后，工作流 pytest 调用从 18 次降为 10 次，重复执行从 8 次降为 0，平均工具派发从 12.67 次降到 11.33 次。两组都完成了可恢复的两次试验，也都终止了应停止的四次试验。
- **进程退出与审批恢复**。[并发演练](#并发去重与崩溃恢复)覆盖重复投递、真实进程退出和租约过期。另在审批台完成一次本地模拟发布，Trace 记录了两次失败、一次通过、审批和发布收据。[二次审批测试](tests/test_delivery_lifecycle.py)用模拟 GitHub 请求核对首次创建和修订是否指向同一份草稿。

[历史发布样本](https://github.com/liuweiai/issue-to-pr-agent/pull/2)展示了从 Issue 到人工审批后创建 Draft PR 的首轮交付。修订逻辑在本地用 GitHub 接口替身验证，未用该 PR 做线上修订。合入比例由授权仓库的实际合并结果采集。[GitHub PR 读取接口](https://docs.github.com/en/rest/pulls/pulls#get-a-pull-request) · [GitHub Git 提交接口](https://docs.github.com/en/rest/git/commits#get-a-commit)

### 公开仓库回放

用 boltons 和 humanize 的修复记录做固定流程与有界补检索的配对实验。每个任务只收到改写过的故障现象和预期行为。上游链接、目标文件、修复版及独立断言由评测器持有。旧版的选定原有测试通过、独立断言在旧版失败且在上游修复版通过后，才纳入模型对照。历史快照固定到上游发行提交，下载归档的提交号和哈希都进入报告。humanize 需要发行 wheel 随包生成的版本文件和翻译目录，工作流测试中补入这些构建产物。 [boltons 修复记录](https://github.com/mahmoud/boltons/releases/tag/26.2.0) · [humanize 修复记录](https://github.com/python-humanize/humanize/releases/tag/4.16.0)

~~~powershell
.\.venv\Scripts\python.exe -m issue_agent history --verify-only
.\.venv\Scripts\python.exe -m issue_agent history --jobs 2 --report .state/v3-history-report.json
.\.venv\Scripts\python.exe -m issue_agent --demo compare-mcp "slug repeated spaces" "slug lowercase split" --pairs 5
~~~

评测里，候选必须通过所选的原有测试和独立断言才算修复成功。按组报告 Top-1/Top-3 目标文件召回、最终上下文覆盖、模型 token、补检索次数和进入审批前用时。目标文件来自上游改动，独立断言由评测器按公开行为编写。这是一组小样本，真实模型每个模式每题运行一次。评测候选以本地任务保存，方便打开审核台核对。

普通 DeepSeek 任务在检索后可以直接提交候选，请求一次只读补检索，或在预期不清时提交一个澄清问题。补检索消耗原有模型调用预算，保持同一 Git SHA。长源码按命中行提供片段，写入仍校验原文片段唯一匹配。同一次运行内，对同一仓库与同一提交复用 MCP stdio 会话，工作流退出时关闭。Trace 中记录连接、服务端快照读取和搜索耗时。固定组采用相同检索实现与安全控制，并直接请求补丁。

| 8 题配对回放 | 固定流程 | 允许补检索 |
| --- | ---: | ---: |
| 通过原有测试与独立断言 | 3/8 | 4/8 |
| 首轮目标文件 Recall@3 | 62.5% | 62.5% |
| 最终上下文目标文件覆盖 | 75% | 100% |
| 总输入 token | 111,157 | 172,534 |
| 平均进入审批前耗时 | 6.23 秒 | 7.44 秒 |

本轮有 4 题触发补检索。最后的上下文覆盖提高后，仍有候选未通过独立验证，报告保留了每题结果。另在同一个 boltons 提交上做 5 轮配对测试，每轮进行两次同样的 MCP 查询。复用会话的中位总耗时为 2.44 秒，每次新开会话为 4.49 秒，两种方式返回的检索证据逐项一致。可分享版本保留来源、测试状态、分题结果和每轮耗时。 [可分享的评测数据](evidence/portfolio-results.json)

### 专项验证、函数级检索与 CI

旧候选在 296 个原有测试全过时仍输出 `1 kV`。专项验证看到基线 `1000 V`、候选 `1 kV`、期望 `1.00 kV`，将任务退回修复并在重复候选熔断时转人工。真实 DeepSeek 的新候选通过了 296 个原有测试、专项验证和独立历史断言，停在本地待审批。

补检索现在按 Python AST 展开命中的完整函数，保留装饰器与原始行号，沿用 14 KiB 左右的单文件预算与 56,000 字节的上下文预算。源码片段仍由固定 Git 提交读取。首轮沿用行窗口。Trace 保存交给模型的源码行范围，评测可检查完整函数是否出现。

| 两轮实验，每组 10 题各跑两次 | 完整函数覆盖 | 通过独立验收 | 每个通过试验分摊 token |
| --- | ---: | ---: | ---: |
| 第一轮，行窗口 | 14/26 | 15/20 | 25,663 |
| 第一轮，每次都展开 AST | 19/26 | 14/20 | 29,445 |
| 第二轮，行窗口 | 14/26 | 14/20 | 28,246 |
| 第二轮，仅补检索展开 AST | 20/26 | 18/20 | 22,918 |

两轮均包含 8 个开发案例和来自独立仓库 `packaging` 的 2 个案例。第二轮的留出用例两组均为 4/4。每个通过试验分摊 token 是整组输入与输出 token 总数除以通过数。两轮的模型调用时序不同，表内结论按轮比较。逐题结果保留失败归因、基线验证和重复编号。 [评测与审批证据](evidence/verification-results.json) · [packaging 变更记录](https://packaging.pypa.io/en/stable/changelog.html)

```powershell
.\.venv\Scripts\python.exe -m pytest -q --require-docker --junitxml=.state/pytest.xml
.\.venv\Scripts\python.exe -m issue_agent history --split all --verify-only
.\.venv\Scripts\python.exe -m issue_agent history --split all --compare-context --k 2 --jobs 3
.\.venv\Scripts\python.exe -m issue_agent history --split holdout --compare-context --k 2 --min-resolved 1
```

### 一次回归失败如何定位

[验证工作流](.github/workflows/verify.yml) 在 PR 上要求 Docker 用例实际执行，覆盖补检索预算、澄清、越权、错误候选和审批指纹。四组历史缺陷使用固定提交及源码内容摘要核对输入，按题检查原本可见的文件、函数锚点和完整函数是否丢失。原始 ZIP 哈希另行记录。`--verify-only` 无需模型凭据。

打开 Actions 的 Summary，先看 pytest 是否有失败或跳过，再按用例组找对应报告。[本机验收摘要](evidence/ci-regression.md) 使用与 CI 相同的汇总代码。可以按[运行手册](docs/OPERATIONS.md#验证与设计参考)在本地生成。

| 摘要中的信号 | 下一步检查 |
| --- | --- |
| 旧版未复现 | 查看该题的 `old_oracle`，确认旧版提交、断言失败数和 pytest 退出码。 |
| 检索退化 | 按摘要中的文件名、题名及策略查 `baseline.regressions`，用 `lost_context` 定位具体丢失的函数。 |
| 模型预检失败 | 检查 `model_preflight`。HTTP 402 时没有发起修复，分母为空。 |
| 原测通过但独立验收失败 | 对照该轮 `original_tests_passed` 与 `independent_check`，核查行为差异。 |

手动开启 `live_eval` 前，在仓库的 Actions Secrets 配置 `DEEPSEEK_API_KEY`。报告缺失、配对不全、用量不完整、候选低于 `--min-resolved` 都会使验收失败。手动评测用 `history --public-report` 保留可复算的逐轮结果，排除本机数据库路径、Trace ID、镜像 ID 和原始异常。需要在本机回放时省略该选项，原始报告留在本地。

### GitHub Actions 真实模型留出评测

2026 年 12 月 11 日在提交 `a58f4e6` 上手动运行 `deepseek-flash`。本次只有来自同一个上游仓库 `packaging` 的 **2 个留出用例**，每题每种策略各跑 2 次，两组共 8 次试验。两题的基线验证和模型访问预检均通过，真实模型评测达到 CI 门槛。[GitHub Actions 运行](https://github.com/liuweiai/issue-to-pr-agent/actions/runs/48724001149) · [逐轮评测报告](evidence/ci-live-eval-48724001149.json)

| 留出用例 | 行窗口 `window` | 补检索时展开 AST `focused-ast` |
| --- | ---: | ---: |
| 拒绝空括号操作数 `empty-license-operand` | 2/2 | 2/2 |
| 规范化嵌套许可证表达式 `nested-license-groups` | 0/2 | 1/2 |
| 通过原有测试与独立验收 | **2/4** | **3/4** |
| 两轮均通过的用例数（pass²） | 1/2 | 1/2 |
| 总输入与输出 token | 51,756 | 76,565 |

**失败案例。** 嵌套许可证表达式要求把 `(( apache-2.0 ))` 规范化为 `((Apache-2.0))`，并保留完整表达式的嵌套括号。该用例四轮候选均通过原有测试并到达待审批。评测器单独执行目标断言，其中三轮失败并计为未修复。[独立断言](issue_agent/history_cases.py) · [上游修复](https://github.com/pypa/packaging/pull/931)

本次八轮均未触发补检索，两组都使用了首轮行窗口，目标函数覆盖均为 4/4。表中差异是这次小样本回放的观测结果，无法据此估计 AST 补检索的效果。

### 扩展留出集与补检索对照

在未参与项目检索调优的 Click、Pluggy 和 attrs 上新增 **4 个历史留出用例**。两个 Click 用例分别覆盖枚举选项的默认值展示和字符串开关的环境变量匹配，Pluggy 用例覆盖 hook wrapper 的异常传播，attrs 用例覆盖生成器形式的字段转换。四题都通过 Docker 基线验证。修复前的选定原有测试通过、独立断言失败，上游修复版的独立断言通过。扩展集使用独立的 `context-holdout` 分组，常规 CI 会验证这四题的基线并保存报告。[用例与固定提交](issue_agent/context_holdout.py) · [逐轮报告](evidence/context-holdout-replay.json)

两种策略使用相同的 `deepseek-flash`、模型提示模板、上下文预算和最多 3 次尝试。每题每组跑 2 轮，每组 8 轮。自然回放由模型决定是否补检索。固定查询对照中，每题在两组使用同一条预先指定的查询，第一步通过正常工具路径执行补检索并占用一次尝试，剩余最多 2 次 DeepSeek 调用。两组首轮都用行窗口，补检索时分别保留行窗口或用 AST 展开完整函数。

在 GitHub Actions 的 **Agent verification → Run workflow** 中勾选 `live_eval`，把 `live_suite` 选为 `context-holdout`。工作流按本节预算依次运行自然回放与固定查询，在 Summary 对照本地通过数、每次成功修复分摊的 token 和实际补检索次数。两份逐轮数据和摘要位于 `expanded-model-evaluation` 产物中。完整测得的零通过结果也会保留，模型预检、基线或试验完整性失败会让运行标红。

| 实验 | 策略 | 实际完成补检索 | 完整目标函数覆盖 | 独立验收通过 | 总 token | 每次成功修复分摊 token |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 自然回放 | 行窗口 | 3/8 | 4/10 | 2/8 | 189,409 | 94,704 |
| 自然回放 | AST | 3/8 | 7/10 | 1/8 | 229,399 | 229,399 |
| 固定查询 | 行窗口 | 8/8 | 6/10 | 0/8 | 140,285 | 无通过轮次 |
| 固定查询 | AST | 8/8 | 10/10 | 4/8 | 175,749 | 43,937 |

完整函数覆盖按每轮实际提供给模型的源码行范围统计。每次成功修复分摊 token 用该组全部轮次的输入与输出 token 总和除以通过轮数，包含失败尝试的消耗。

固定查询下，AST 组完整看到了 Click 的 `Option.get_help_extra` 和 attrs 的 `_transform_attrs`，两题均通过 2/2。行窗口组在对应位置只拿到函数片段，四轮均未通过。自然回放中，两组的通过都来自 attrs，其中 AST 组有一轮的补检索请求被动作校验拒绝。Click 字符串开关和 Pluggy 即使在固定查询下拿到完整目标函数，两组仍为 0/2。这个小样本说明完整函数能帮助部分任务完成，实际收益还取决于模型是否正确发起检索及补丁是否满足目标行为。

```powershell
python -m issue_agent history --split context-holdout --verify-only
python -m issue_agent history --split context-holdout --compare-context --k 2 --jobs 4 --model-preflight --report .state/context-holdout-natural.json
python -m issue_agent history --split context-holdout --compare-context --fixed-followup --k 2 --jobs 4 --model-preflight --report .state/context-holdout-fixed.json
```
