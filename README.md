# Issue-to-PR 受控代码维护 Agent

给定一个 GitHub Issue，LangGraph 编排代码定位、补丁生成、Docker 沙箱验证与人工审批。Agent 通过 MCP 在固定 Git 提交上执行关键词与 sqlite-vec 混合检索，用 DeepSeek 生成小范围补丁。操作者在本机核对 diff、专项验证和 pytest 报告，批准当前候选后才会发布 GitHub Draft PR。

## 运行演示

首次使用时启动 Docker Desktop，再在项目目录执行以下 PowerShell 命令。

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
.\.venv\Scripts\python.exe -m issue_agent demo
.\.venv\Scripts\python.exe -m issue_agent --demo serve --port 18766
```

打开 [本机审批台](http://127.0.0.1:18766)，进入任务详情。演示会在两次 pytest 失败后用第三版补丁进入审批。点击批准会生成一条本地模拟发布收据，点击拒绝会清掉活跃候选补丁并保留历史 diff。可用下面的命令导出同一任务的完整 Trace。

```powershell
.\.venv\Scripts\python.exe -m issue_agent --demo trace <任务ID> --summary
```

## 接入真实仓库

1. 复制 `agent.example.toml` 为 `agent.local.toml`。填写本地仓库目录、GitHub 的 `OWNER/REPO`、基线分支、生产源码目录和测试目录。让本地基线分支与 GitHub 上的该分支指向同一提交。
2. 在启动进程的环境里设置 `DEEPSEEK_API_KEY`。私有仓库还需要 `GITHUB_READ_TOKEN`，对目标仓库授予 Issues 和 Contents 读权限。要观察合入结果，再授予 Pull requests 读权限。审批发布的进程使用独立的 `GITHUB_TOKEN`，对目标仓库授予 Contents 和 Pull requests 写权限。
3. 提交一个本仓库的开放 Issue。用审批台审核，或在 CLI 中显式提交审批指纹。

```powershell
.\.venv\Scripts\python.exe -m issue_agent run --issue https://github.com/OWNER/REPO/issues/123
.\.venv\Scripts\python.exe -m issue_agent serve
```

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
    located --> patched: 校验模型的结构化补丁
    located --> needs_human: 越界或无法形成补丁
    patched --> submitted: pytest 失败或超时，仍有重试额度
    patched --> submitted: 候选内容重复，复用已有失败证据
    patched --> needs_human: 达到熔断阈值
    patched --> pending_approval: pytest 通过
    pending_approval --> rejected: 拒绝
    pending_approval --> approved: 人工批准
    approved --> publishing: 校验审批与测试证据
    publishing --> pr_created: 创建或恢复同一 PR
```

- **单 Agent 编排**。LangGraph `StateGraph` 用条件边连接定位、生成补丁和测试，失败最多重试两次。到达审批节点后，`interrupt()` 携带任务 ID 和审阅指纹挂起。SQLite checkpointer 按任务 ID 保存图进度，业务库在同一事务里保存候选状态和审计事件。两类记录使用独立的表。重启时在任务锁内核对业务状态，处理业务事务已提交、图检查点尚未写完的情况。
- **工具结果协议**。调用前落盘 `tool.dispatch`，返回后落盘 `tool.result`。错误结构包含 `status`、`error_type`、`retryable` 和 `retry_after`，例如 HTTP 429 会归类为 `RateLimited`。服务端返回等待秒数时，最早恢复时间会写入 SQLite，提前恢复会读到同一状态。
- **外部熔断与有限反思**。每任务默认 24 次工具派发、最多三次模型调用与两次反思。同一工具连续三次失败会熔断，别的工具成功不会重置它的失败计数。反思向模型传入错误类别、上轮 diff、有限的 pytest 输出和下一步策略。相同候选内容在同一任务已触发 pytest 断言失败时，跳过重复 Docker 执行，并把已有证据交回规划。该判断按实际候选内容识别 A→B→A，超时和启动故障会走独立路径。
- **沙箱执行**。容器使用固定镜像 ID、固定 pytest 入口、无网络、非 root、只读根文件系统、受限 tmpfs、CPU、内存、PID、执行时间及输出大小。测试快照经 stdin 送入容器。GitHub 与 DeepSeek 凭据留在主进程。
- **审查绑定**。审批指纹覆盖目标仓库、基线、候选文件内容、diff、测试结果和理由。发布前重新核对指纹与快照，并检查 GitHub 基线。远程发布用稳定分支名和审批标记恢复，已存在的分支还会核对提交父节点和完整 Git 树。最终产物是 Draft PR，合并操作由 GitHub 上的维护者处理。
- **回放**。SQLite Trace 包含排队、调用参数及耗时、基线、检索命中、每轮补丁与 token、pytest、反思、熔断、审批和发布结果。排队定义为提交到首次恢复的时间，本地任务没有独立调度队列。审计边界为本地单操作者，数据库管理者能够改写本地数据。

GitHub 读写接口和 Docker 隔离参数见 [GitHub Git Database](https://docs.github.com/en/rest/guides/using-the-rest-api-to-interact-with-your-git-database)、[创建 PR](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request) 及 [Docker run 参数](https://docs.docker.com/reference/cli/docker/container/run/)。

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
.\.venv\Scripts\python.exe -m pytest -q --basetemp .state/pytest-tmp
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

每条试验带 `state_file`、`trace_id` 和 Docker 镜像 ID。用 `trace <TraceID> --state <state_file> --summary` 回放任意一条。新故障先保留 Trace，随后补充开发回归用例与独立预期，再用 `--case` 验证修复。下一轮留出发布保持独立场景，用 `--compare` 对比同一规划器、相同用例、k、并发数和指标版本的报告。

### 对照实验和架构取舍

实验的两组都保留三次尝试上限、结构化错误和审批门。两组用相同的模型替身、固定测试、Issue 与 Docker 镜像，唯一变量是是否复用已失败的候选内容。观察实际 pytest 调用数、重复调用数、工具步数，以及有第三次修复机会的用例是否继续通过。旧版基线已有尝试上限，因此实验衡量重复执行开销与正确熔断，历史无限循环没有对应实测。

这个工作流的关键路径是依赖链。补丁依赖 Git 基线和检索结果，测试依赖候选内容，创建 PR 依赖审批绑定的同一份测试证据。单 Agent 产生可替换的候选，确定性执行器负责并发排他、工具预算和发布。在当前单仓库范围，额外 Agent 需要共享同一份候选指纹、审批和恢复状态，关键路径仍受这些依赖约束。此处的工程取舍来自状态约束和 Trace，项目没有多 Agent 性能对照。

LangGraph 恢复中断时会从中断节点的开头重放。审批决定先写入业务库，`Command(resume=...)` 与当前任务的审阅指纹、审批记录匹配后才结束等待。发布使用单独节点，重新验证已审批的内容，并按稳定分支名和审批记录恢复。检查点只持有路由信息和审批中断信息，源码快照通过运行时上下文传递。可从独立的 CLI 进程连续执行 `--demo show`、`--demo approve` 和 `--demo resume`，观察同一任务的模拟收据。 [LangGraph 中断与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)

真实模型评测可用 `--input-usd-per-million` 与 `--output-usd-per-million` 记录统一输入和输出单价估算，未设置单价时保留 token 并将费用留空。估算按总输入 token 计算，实际扣费取决于缓存和时段。价格与模型标识见 [DeepSeek 官方文档](https://api-docs.deepseek.com/quick_start/pricing/)。

### 本机验收证据

- **工具合同与正确失败**。42 条分层用例各运行两次，82/84 达到预期，`pass²` 为 41/42。两次修复失败来自同一个预设漏判用例，独立断言两次都拒绝了候选。应熔断的 18/18 次均命中指定原因，接管率为 20/84。预期路由与参数检查各为 370/370，搜索召回为 94/94 个预期文件。
- **模型与独立断言**。实际 DeepSeek 在 27 个可修复合成场景中完成 54/54 次，包含 3 条留出场景，P95 为 10.25 秒。平均单任务费用估算为 0.000489 美元。另做了一轮故障注入，先用固定方案触发 pytest 断言，再让真实模型读取结构化反馈并生成带反思的第二版补丁，公开测试和独立断言均通过。
- **重复执行对照**。每组对三个相同场景各跑两次。开启候选去重后，工作流 pytest 调用从 18 次降为 10 次，重复执行从 8 次降为 0，平均工具派发从 12.67 次降到 11.33 次。两组都完成了可恢复的两次试验，也都终止了应停止的四次试验。
- **进程退出与审批恢复**。在模型已经派发、工具结果尚未写入时结束实际工作进程。新进程从 SQLite 读到已扣减的预算和已有尝试记录，第二次模型派发后到达待审批。另在审批台完成一次本地模拟发布，Trace 记录了两次失败、一次通过、审批和发布收据。54 项 pytest 检查通过。

简历表述可用这段。

> 构建基于 LangGraph 的 Issue-to-PR 受控代码维护 Agent，接入 MCP 混合检索、Docker 沙箱验证和绑定补丁指纹的人工审批。按代码块内容跨提交复用向量，在 boltons 的单次配对实验中将目标提交建库从 79.76 秒降至 7.02 秒，检索排序和行号一致。在三个额外仓库的六道历史 Issue 上运行配对修复，MiniLM 的首轮函数锚点命中由 4/7 增至 6/7，两组均通过四道独立断言。

本仓库完成了从 Issue、人工审批到 GitHub Draft PR 的发布验收。合入比例由授权仓库的实际合并结果采集。[发布验收 Draft PR](https://github.com/liuweiai/issue-to-pr-agent/pull/2) · [GitHub PR 读取接口](https://docs.github.com/en/rest/pulls/pulls#get-a-pull-request) · [GitHub Git 提交接口](https://docs.github.com/en/rest/git/commits#get-a-commit)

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
.\.venv\Scripts\python.exe -m pytest -q --require-docker --basetemp .state/pytest-ci
.\.venv\Scripts\python.exe -m issue_agent history --split all --verify-only
.\.venv\Scripts\python.exe -m issue_agent history --split all --compare-context --k 2 --jobs 3
.\.venv\Scripts\python.exe -m issue_agent history --split holdout --compare-context --k 2 --min-resolved 1
```

GitHub Actions 对每个 PR 执行强制 Docker 回归和历史用例基线验证，并运行固定检索集。检索退化门用固定提交和所选源码、测试文件的内容摘要核对评测输入，逐题比较已命中的目标文件和函数。原始 ZIP 哈希保留在报告中，便于追溯下载来源。回归包括补检索预算、澄清、越权、错误候选和审批指纹。手动开启 `live_eval` 前，在仓库的 Actions Secrets 配置 `DEEPSEEK_API_KEY`。工作流先用最小推理请求核对模型访问，失败原因写入评测报告。真实模型验收低于 `--min-resolved` 时同样退出失败并保留报告。`--verify-only` 检查历史用例的红绿基线，可在没有模型凭据时运行。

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
