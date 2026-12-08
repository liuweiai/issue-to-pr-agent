# Issue-to-PR 受控代码维护 Agent

给定一个 GitHub Issue，Agent 从单个 Python 仓库的固定 Git 提交检索源码，用 DeepSeek 生成小范围补丁，在无网络的 Docker 容器里跑 pytest。测试通过后，操作者可以在本机审批台查看 diff、理由和测试报告。批准当前候选版本后，发布器才会创建对应的 GitHub Draft PR。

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

- **单 Agent 编排**。Python 状态机通过 SQLite 事务一起保存状态与 Span。每个任务使用进程锁串行推进，中断后从最后一次已提交的状态恢复。测试失败的两次重试都从固定基线生成新候选。
- **工具结果协议**。调用前落盘 `tool.dispatch`，返回后落盘 `tool.result`。错误结构包含 `status`、`error_type`、`retryable` 和 `retry_after`，例如 HTTP 429 会归类为 `RateLimited`。服务端返回等待秒数时，最早恢复时间会写入 SQLite，提前恢复会读到同一状态。
- **外部熔断与有限反思**。每任务默认 24 次工具派发、最多三次模型调用与两次反思。同一工具连续三次失败会熔断，别的工具成功不会重置它的失败计数。反思向模型传入错误类别、上轮 diff、有限的 pytest 输出和下一步策略。相同候选内容在同一任务已触发 pytest 断言失败时，跳过重复 Docker 执行，并把已有证据交回规划。该判断按实际候选内容识别 A→B→A，超时和启动故障会走独立路径。
- **沙箱执行**。容器使用固定镜像 ID、固定 pytest 入口、无网络、非 root、只读根文件系统、受限 tmpfs、CPU、内存、PID、执行时间及输出大小。测试快照经 stdin 送入容器。GitHub 与 DeepSeek 凭据留在主进程。
- **审查绑定**。审批指纹覆盖目标仓库、基线、候选文件内容、diff、测试结果和理由。发布前重新核对指纹与快照，并检查 GitHub 基线。远程发布用稳定分支名和审批标记恢复，已存在的分支还会核对提交父节点和完整 Git 树。最终产物是 Draft PR，合并操作由 GitHub 上的维护者处理。
- **回放**。SQLite Trace 包含排队、调用参数及耗时、基线、检索命中、每轮补丁与 token、pytest、反思、熔断、审批和发布结果。排队定义为提交到首次恢复的时间，本地任务没有独立调度队列。审计边界为本地单操作者，数据库管理者能够改写本地数据。

GitHub 读写接口和 Docker 隔离参数见 [GitHub Git Database](https://docs.github.com/en/rest/guides/using-the-rest-api-to-interact-with-your-git-database)、[创建 PR](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request) 及 [Docker run 参数](https://docs.docker.com/reference/cli/docker/container/run/)。

## MCP 只读检索

Agent 的定位阶段用 MCP 客户端经 stdio 握手并调用同一个 `search_repository(query, limit)`，结果必须匹配任务固定的基线 SHA。Trace 中的 `search_repository` Span 会记录 `transport=mcp_stdio`、检索耗时和命中。Claude Desktop 或 Cursor 也可以通过下方配置调用。将两个路径换成实际绝对路径，基线更新后重启外部 MCP 进程。实现使用 [MCP Python SDK 1.x 的 stdio 接口](https://py.sdk.modelcontextprotocol.io/v1/)。

```json
{
  "mcpServers": {
    "issue-agent-repository": {
      "command": "D:/个人终极agent/.venv/Scripts/python.exe",
      "args": ["-m", "issue_agent", "--config", "D:/个人终极agent/agent.local.toml", "mcp"]
    }
  }
}
```

## Issue 级评测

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

当前 Python + SQLite 直接在同一事务写入状态和审计事件，可以复用已有的任务库、任务锁及发布恢复逻辑。LangGraph 的 checkpoint 和 interrupt 适合需要通用图运行时的工作流。当引入跨图复用或标准化部署后，可以基于相同评测验证迁移收益，GitHub 发布的幂等协议仍须由业务代码保证。 [LangGraph 持久化文档](https://docs.langchain.com/oss/python/langgraph/persistence)

真实模型评测可用 `--input-usd-per-million` 与 `--output-usd-per-million` 记录统一输入和输出单价估算，未设置单价时保留 token 并将费用留空。估算按总输入 token 计算，实际扣费取决于缓存和时段。价格与模型标识见 [DeepSeek 官方文档](https://api-docs.deepseek.com/quick_start/pricing/)。

### 本机验收证据

- **工具合同与正确失败**。42 条分层用例各运行两次，82/84 达到预期，`pass²` 为 41/42。两次修复失败来自同一个预设漏判用例，独立断言两次都拒绝了候选。应熔断的 18/18 次均命中指定原因，接管率为 20/84。预期路由与参数检查各为 370/370，搜索召回为 94/94 个预期文件。[固定方案评测](.state/v2-golden-k2.json)
- **模型与独立断言**。实际 DeepSeek 在 27 个可修复合成场景中完成 54/54 次，包含 3 条留出场景，P95 为 10.25 秒。平均单任务费用估算为 0.000489 美元。另做了一轮故障注入，先用固定方案触发 pytest 断言，再让真实模型读取结构化反馈并生成带反思的第二版补丁，公开测试和独立断言均通过。[真实模型评测](.state/v2-deepseek-k2.json) · [反思回放](.state/v2-live-reflection-trace.json)
- **重复执行对照**。每组对三个相同场景各跑两次。开启候选去重后，工作流 pytest 调用从 18 次降为 10 次，重复执行从 8 次降为 0，平均工具派发从 12.67 次降到 11.33 次。两组都完成了可恢复的两次试验，也都终止了应停止的四次试验。[对照数据](.state/loop-experiment.json) · [熔断回放](.state/v2-breaker-trace.json)
- **进程退出与审批恢复**。在模型已经派发、工具结果尚未写入时结束实际工作进程。新进程从 SQLite 读到已扣减的预算和已有尝试记录，第二次模型派发后到达待审批。另在审批台完成一次本地模拟发布，Trace 记录了两次失败、一次通过、审批和发布收据。54 项 pytest 检查通过。[进程退出演练](.state/v2-crash-drill.json) · [审批发布回放](.state/v2-approval-trace.json)

简历表述可用这段。

> 构建单 Agent + SQLite 的 Issue-to-PR 受控执行 Harness，接入 MCP 代码检索、Docker 测试、持久化调用预算与人工审批。在 42 条分层合成 Issue 的 84 次回归中，18/18 次应熔断试验正确停止。通过候选内容指纹复用失败证据，在同一故障集将重复 pytest 调用从 8 降至 0，并完成实际进程退出恢复与 Trace 回放演练。

GitHub 发布、合入观察和比例计算已验证接口行为。真实仓库的合入比例需要在授权仓库实际接入和合并后采集。合并提交语义见 [GitHub PR 读取接口](https://docs.github.com/en/rest/pulls/pulls#get-a-pull-request) 和 [GitHub Git 提交接口](https://docs.github.com/en/rest/git/commits#get-a-commit)。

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

GitHub Actions 对每个 PR 执行强制 Docker 回归和历史用例基线验证。回归包括补检索预算、澄清、越权、错误候选和审批指纹。可手动触发真实模型留出评测，使用仓库配置的 `DEEPSEEK_API_KEY`。真实模型验收低于 `--min-resolved` 会退出失败并保留报告。`--verify-only` 检查历史用例的红绿基线，可在没有模型凭据时运行。
