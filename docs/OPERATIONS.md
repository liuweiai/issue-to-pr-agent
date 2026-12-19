# Issue-to-PR 运行手册

针对单机、单仓库的 Python 维护任务。以下命令从项目根目录执行，使用已安装依赖的虚拟环境。参见 [环境准备](../README.md#运行演示) 与 [示例配置](../agent.example.toml)。`<任务ID>` 等尖括号内容表示要替换的参数。

## 先看一次受控交付

```powershell
.\.venv\Scripts\python.exe -m issue_agent --demo serve
```

1. 打开 [本机审批台](http://127.0.0.1:18765)，选择“体验提问与回答”。在第一次提问时停掉进程，重新执行同一条命令。打开原任务，回答“是”。在详情页核对问答记录和剩余尝试次数。
2. 选择“演示重试与专项验证”。对照输入中的空格、候选函数、基线结果和期望输出。展开 Trace，找出两次失败的 pytest、两次反思和第三版补丁。拒绝时清除活跃候选，批准时只写本地收据。
3. 打开 [评测与案例](http://127.0.0.1:18765/evidence)。以 `humanize` 为例，先说明为什么原有测试会漏掉有效数字，再切换固定查询与自然回放，展开一个失败用例。两种实验各有 4 题，每题每种策略 2 轮。它们来自已归档的真实模型报告，点击页面不消耗模型额度。
4. 运行下面的集成测试。它在临时目录创建 Git 仓库，通过 MCP 检索，在 Docker 里执行 pytest 和复现验证，多次重建工作流，检查两次审批之间没有远端写入。模型输出和 GitHub HTTP 由测试替身提供，不需要真实账号。

```powershell
.\.venv\Scripts\python.exe -m pytest --require-docker -q tests/test_delivery_lifecycle.py
```

![审批台上可以对照原始输出和候选输出，核对代码变更后再决定是否模拟发布](review.png)

## 真实接入与权限

本地配置 `agent.local.toml` 绑定一个 Git 仓库与一个 SQLite 文件。使用本地磁盘，避免多个仓库、用户或不兼容的配置共用任务库。升级已有历史库前先停服务并做好 SQLite 一致性备份。首次打开会给旧任务建立索引，不会把它们全部重新入队。

| 进程读取的环境变量 | 用途 | 使用范围 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 生成候选，处理澄清与测试反馈 | 真实执行器和主动开启的模型评测 |
| `GITHUB_READ_TOKEN` | 读 Issues、Contents，按需读 Pull requests 和 Checks | 受限仓库、PR 监控及发布修订前复查 |
| `GITHUB_TOKEN` | 复核 Issue、读写 Contents 和 Pull requests | 处理已批准发布的执行器 |
| `ISSUE_AGENT_WEBHOOK_SECRET` | 验证原始请求体的 HMAC-SHA256 | 单独的 Webhook 接收进程，至少 32 个字符，使用随机生成的独立密钥 |

令牌限定为获授权的目标仓库。通过进程环境或密钥管理器注入，避免写入源码、命令历史和日志。配置中的 `repo` 指向已有的本地 Git 仓库。确保基线分支与 GitHub 同名分支指向相同 SHA。沙箱只拿该提交的归档，工作区里尚未提交的改动不会参与测试。模型会接收所选源码、问题描述、维护者答复、验证或评审反馈。接入前确认允许发送这些信息。

```powershell
.\.venv\Scripts\python.exe -m issue_agent serve --port 18766 --workers 2 --timeout 600
```

[真实任务入口](http://127.0.0.1:18766) 只接受配置仓库的开放 Issue。提交前可以添加复现 JSON。执行器会验证来源，从 GitHub 重新读取 Issue，并检查远端基线。`serve` 自带工作线程。无图形界面时，使用以下命令按需执行。

```powershell
python -m issue_agent run --issue https://github.com/OWNER/REPO/issues/123 --repro repro.json --enqueue
python -m issue_agent worker --once
python -m issue_agent list
python -m issue_agent show <任务ID>
python -m issue_agent trace <任务ID> --summary
```

`worker --once` 最多领取一个到期任务，`claimed=false` 表示本次未领取。去掉 `--once` 可持续消费。`run` 不带 `--enqueue` 时在前台执行。`run --file issue.json` 的本地任务只做本地审批，默认仍调用真实模型。需要完全离线的固定候选时使用 `--demo`。

## 从事件到队列

```mermaid
flowchart TD
    A[Web 或 CLI 提交] --> C[SQLite 事务受理]
    B[GitHub issues 事件] --> H{验签、仓库和发送者匹配}
    H -->|添加 agent:fix 标签| C
    H -->|关闭 Issue| X[取消未批准任务]
    C -->|首次受理| D[执行器领取租约]
    C -->|重复投递| R[复用原任务]
    D --> E[检索、生成与验证]
    E -->|问题未明确| Q[暂停并释放名额]
    Q -->|一次性问题 ID 与回答| D
    E -->|达到上限| S[转人工]
    E -->|已通过| V[人工审批证据]
    V -->|批准| P[创建或更新原草稿 PR]
    V -->|拒绝| Z[结束当前候选]
    P -->|只读检查| F{有有效反馈且未修订}
    F -->|人工发起或显式启用自动修订| N[新建一次修订任务]
    N --> D
    F -->|已合并| M[核验合入行]
```

**可选的事件入口**。另开终端，只为接收进程提供 Webhook 密钥。`--sender` 可重复指定。对外只通过受控 HTTPS 反向代理转发 `POST /hooks/github` 到回环端口，保留原始请求体和签名头。不要将本机审批台或 SQLite 暴露到公网。

```powershell
python -m issue_agent webhook --port 18767 --sender MAINTAINER
```

在 GitHub 的目标仓库订阅 Issues 事件，内容类型选 JSON，Secret 与接收端一致。允许名单中的发起者给开放 Issue 添加 `agent:fix` 标签才会入队。关闭事件只取消当前未批准的原任务和修订。签名校验失败或来源不符返回 403，忽略的事件返回 204，受理返回 202，队列已满返回 429。队列有空位后可重投未受理的事件。[GitHub Webhook 签名说明](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)

- **去重范围**。`X-GitHub-Delivery` 识别同一次投递，仓库、基线分支、Issue 编号识别同一活动任务。重复提交不覆盖复现样例或正在执行的租约。原任务结束或确认草稿关闭后可用新事件重新提交。旧事件重放仍指向原记录。
- **并发与容量**。`--workers` 接受 1 至 8，默认 2。共享同一数据库的进程应使用相同限制。新任务入队前检查 100 条作业的受理上限。等待澄清或审批时释放作业名额，已受理的用户答复和审批可继续处理。
- **超时与崩溃**。租约 60 秒，每 15 秒续租。进程消失后，下一次领取沿用原执行截止时间。`--timeout` 按执行阶段计时，默认 600 秒，可选 10 至 3600 秒。耗时的工具调用在自身时间限制内结束，编排层在调用前后检查取消和超时。人工等待不占执行时间。重试不能延长原阶段截止时间。
- **调用预算**。一次任务默认最多 3 次模型尝试、2 次反思、24 次工具派发，包含一次可选补检索。等待、重启和补充说明不会重置这些计数。每个 PR 最多另开一个修订任务，它有独立的整组预算。PR 轮询独立限频。
- **持久化边界**。SQLite 保存任务、事件和作业，LangGraph 负责节点检查点。两者各自提交，重启时以任务锁内的业务记录核对恢复位置。任务库包含源代码、diff 和可能敏感的输入输出。保护 `.state` 目录，并在导出 Trace 前脱敏。审批台以本机操作者为身份，未实现多租户身份隔离。

## 澄清、审批和手动恢复

任务详情页可直接回答、取消、审批或拒绝。CLI 使用 `show` 中当前的问题 ID 和指纹。以下各行是不同状态下的操作，按需选一条，批准会发起对应的发布。

```powershell
python -m issue_agent answer <任务ID> --question-id <question_id> --answer "包含边界，结果限制在闭区间内"
python -m issue_agent cancel <任务ID>
python -m issue_agent reject <任务ID> --digest <review_digest> --note "还有未覆盖的输入"
python -m issue_agent approve <任务ID> --digest <review_digest> --note "已核对行为、差异与测试"
python -m issue_agent resume <任务ID>
```

| 状态或错误 | 应核对的证据 | 恢复方式 |
| --- | --- | --- |
| `awaiting_input` | 当前问题、历史答复和已用预算 | 回答一次，过期表单会被拒绝。最后一次模型调用仍要求补充信息时转人工。 |
| `pending_approval` | 期望、基线、候选输出，文件范围，修改理由，测试摘要和完整 diff | 缺陷未复现时不批准。没有复现样例的任务标明待人工验证。 |
| `IssueNotReproduced` | 基线已得到期望值 | 检查输入和 Git 提交，确认后重新提交。 |
| `ExecutionTimeout`、`ModelAttemptLimit` 或 `RepeatedFailedCandidate` | 最后一次工具结果、调用次数、候选摘要 | 任务已终止。缩小范围、修正环境或补充信息后再创建新任务。 |
| 等待工具重试 | `retry_not_before`、`tool.backoff` | 队列会在允许时间重新领取，过早恢复不会提前再发请求。 |
| 发布已暂停 | 审批记录、GitHub 分支、PR 及提交树是否已存在 | 先核对远端，再恢复原任务。避免直接另建分支或重复建 PR。 |
| 模型评测预检失败 | 报告的 `model_preflight.reason` 和 HTTP 状态码 | `401/403` 检查密钥和权限，`402` 检查计费。`--verify-only` 仍可验证基线。 |

### 让反馈进入下一次审批

1. 在已发布任务点击“检查 PR 反馈”。只读取已绑定草稿的当前提交。`check-pr` 返回的 `digest` 标识这份反馈。该值与人工审批使用的 `review_digest` 用途不同。
2. 有效反馈可来自当前提交上受信任身份的 `CHANGES_REQUESTED`、以 `/agent fix ` 开头的评审留言，或已改文件中可定位到行号和错误类型的失败检查。只保留限定长度的意见和结构化错误。普通 Issue 评论不会触发修订。检查未结束、反馈超出读取上限或无法核实提交时，不发起修订。
3. 点击“发起修订”。系统刷新反馈并验证摘要，关联原任务、创建子任务及入队在一次 SQLite 事务内提交。子任务复用原始基线、已确认需求与复现条件。它重新跑测试，重新生成审批指纹，最多一次。父任务和子任务分别保留 Trace。
4. 二次审批先看“本次修订”与上一份草稿提交之间的差异，再看相对原始基线的完整补丁。两份差异都参与审批。修订必须保留上版的改动文件，只支持普通 `100644` 源文件。拒绝不会关闭或覆盖已发布的草稿。
5. 发布前复查 Issue、基线、草稿归属、头提交和反馈。执行器通过 [GitHub 的 expectedHeadOid](https://docs.github.com/en/graphql/reference/commits) 限制写入目标。响应丢失后核对父提交、审批标记和完整 Git 树来确认已完成的操作。程序不 force-push、不合并 PR。远端评审、合并或关闭由维护者完成。

```powershell
python -m issue_agent check-pr <原任务ID>
python -m issue_agent revise <原任务ID> --digest <反馈摘要>
python -m issue_agent show <修订任务ID>
python -m issue_agent observe-merge <最新已发布的任务ID>
```

`revise` 负责入队，运行 `serve` 或 `worker` 来消费。持续跟进时可启用 `serve --watch-pr` 或 `worker --watch-pr`。每轮最多 10 个 PR，轮次间间隔 120 秒。再显式加上 `--auto-repair` 才会为有效反馈自动安排一次修订，仍需单独批准才能更新草稿。轮询机制使用 [GitHub Checks](https://docs.github.com/en/rest/checks/runs) 和 PR 评审接口。仅有日志、缺少结构化证据的 CI 错误需人工查看。

修订发布前，原任务继续跟进草稿。若修订被拒绝或取消，可在原任务检查合入或关闭状态。确认修订发布后，跟进转移到子任务。若原 PR 在审批前就已关闭或合并，下一次检查会请求取消尚未批准的修订。GitHub 写入已发生而回执对应其他提交时，停止确认成功，必须先核实远端。

### 合入与后续检索

`observe-merge` 只读核验合并提交与第一父提交的行级差异。没有合并、父提交边界无法判断或没有有效增删行时不计算比例。只有已批准、验证通过、合入增删行比例为 100% 的候选才会留下检索线索。线索只保存标题词、PR 编号和改动路径。合入行匹配不能证明业务正确性。

默认 `recall_merged = false`。启用后，从同一配置最近 200 条记录中按标题词重合度选择最多 2 条，只把当前快照可写的路径用作检索提示。历史补丁、权限和审批不沿用。

## 验证与设计参考

从项目根目录运行 `python -m tools.queue_recovery` 可单独复现 [并发投递与进程退出](../README.md#并发去重与崩溃恢复)。仅在临时目录创建 Git 仓库，故意终止演练自己的子进程，保留脱敏结果到 `.state/queue-recovery.json`。需要等待真实的 60 秒租约过期，复跑的等待秒数会变化。

```powershell
python -m pytest -q --require-docker --junitxml=.state/pytest.xml
python -m issue_agent history --public-report --split all --verify-only --report .state/controls.json
python -m issue_agent history --public-report --split context-holdout --verify-only --report .state/context-holdout-controls.json
python -m issue_agent history --public-report --split public --verify-only --report .state/public-controls.json
python -m issue_agent.retrieval_repair_eval --split broad_holdout --fetch-archives --verify-only --jobs 2 --report .state/broad-controls.json
python -m issue_agent.retrieval_eval --split all --top-k 3 --baseline evidence/context-retrieval-existing.json --report .state/retrieval-comparison.json
python -m issue_agent.retrieval_eval --split public --top-k 3 --baseline evidence/public-retrieval.json --report .state/public-retrieval.json
python -m issue_agent.retrieval_eval --split context-holdout --top-k 3 --baseline evidence/context-retrieval-holdout.json --report .state/holdout-retrieval.json
python -m issue_agent.retrieval_eval --split broad_holdout --top-k 3 --baseline evidence/context-retrieval-broad.json --report .state/broad-retrieval.json
python -m tools.ci_summary regression
```

历史基线首次运行会下载固定版本公开源码，后续可以复用缓存。CI 使用 `--require-docker`，沙箱未就绪时失败。`--verify-only` 不会调用修复模型。真实模型评测需要单独选择实验，见 [费用、原始记录及配对命令](../README.md#完整函数覆盖与修复成本)。

四组检索依次覆盖 10、5、4、6 题。检索回归时先检查报告中是否缺少快照、问题或提交号是否变化，再看每种检索方式丢失了哪些文件、函数锚点和完整函数。哈希组使用内置向量，MiniLM 需要另外安装 `.[semantic]` 并备好模型。将上面检索命令中的 `--baseline` 及其参数替换为 `--embedding-model fastembed:sentence-transformers/all-MiniLM-L6-v2 --model-cache .state/embedding-models`，并改用独立的报告文件名。

`tools.ci_summary` 仅读取已有报告，缺失、不可比或退化时退出码为 1。`regression` 汇总 JUnit 与四组历史基线、检索对照。`holdout`、`context-holdout`、`public` 汇总相应手动评测，按题与轮次复算分母和用量。可指定 `--root <本轮独立目录>`，确保只读取同一次运行的文件。摘要不会包含原始错误文本、模型输出或测试日志。原始 JUnit 可能包含本机路径，留在本地。Windows 默认使用 `.state/pytest` 存放自动编号的测试临时目录，显式指定 `--basetemp` 或 `PYTEST_DEBUG_TEMPROOT` 时沿用指定位置。

| 设计问题 | 参考与取舍 | 本项目的验证 |
| --- | --- | --- |
| 需求不完整怎么办 | 参考 [DeerFlow 的澄清工具](https://github.com/bytedance/deer-flow/blob/main/backend/packages/harness/deerflow/tools/builtins/clarification_tool.py)，让提问成为可恢复中断 | [过期回答、预算、重启](../tests/test_operations.py) |
| 重复投递或进程退出怎么办 | 参考 [Symphony 调度规范](https://github.com/openai/symphony/blob/main/SPEC.md) 和 [OpenHands 投递去重问题](https://github.com/OpenHands/automation/issues/515)，分别处理事件去重、任务去重和租约恢复 | [接收端验签与关闭](../tests/test_intake.py) |
| 谁能写入 PR | 参考 [GitHub Agentic Workflows](https://github.com/github/gh-aw) 的受控写入与 [Open SWE](https://github.com/langchain-ai/open-swe) 的 PR 跟进，执行器只接受绑定测试证据的批准 | [反馈失效、重复修订和丢失响应](../tests/test_followup.py) |
| 如何解释一次修复的代价 | 参考 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 的执行轨迹思路，按题和轮次保留失败并重算成本 | [配对和费用](../tests/test_benchmark.py) · [漏题门禁](../tests/test_history_cli.py) |

以上项目提供设计参考。本仓库的实验针对自己的流程，未与这些项目做性能排名。
