# NewAPI 双模型按需代码审核

本部署只修改 GitHub Actions 与使用说明，不改变插件版本、依赖、配置、登录凭证或业务代码。

## 触发方式

在目标为 main 的同仓库开放 PR 的 Conversation 评论区，由仓库所有者发送以下任意一条完整命令：

| 模型 | 推荐命令 | 等效命令 |
| --- | --- | --- |
| PR-Agent / gemini-4-hydrogen | @github-actions review | /review、@github-actions[bot] review、@newapi-review review |
| OpenCode / gpt-6.2-sol | @github-actions deep-review | /deep-review、@github-actions[bot] deep-review、@newapi-review deep-review |

命令按完整评论匹配，不接收自由格式提示词或附加参数。@newapi-review 是文本别名，不是独立注册的 GitHub App。回复身份为 github-actions[bot]。两种审核独立触发，草稿 PR 也可以按需审核。普通评论、新建 PR、追加提交、重新打开或转为 Ready 均不会调用模型。其他 CI 工作流不受影响。保留 OpenCode 的 Actions 手动入口：选择 main 并输入 PR 编号，仅仓库所有者可执行。

## 安装与权限

- 沿用仓库 Actions Secrets：NEWAPI_KEY 与 NEWAPI_BASE_URL（HTTPS，以 /v1 结尾，不加尾斜杠）。无需重新填写。
- 合并本变更至 main 后，新评论触发可信主分支配置。仅需允许 issue_comment；OpenCode 若保留手动入口还需 workflow_dispatch。两个工作流已不使用 pull_request_target。
- 过渡期间若旧自动审核仍开启，先在 Actions 页面禁用旧的两套 AI 工作流，避免将部署 PR 转为 Ready 时触发旧规则；合并后重新启用。
- 不要将密钥写进源码或 PR 评论。建议限制 NewAPI 专用令牌的模型和额度。

## PR-Agent

- 固定 0.50.0 Docker 版本；使用 NewAPI OpenAI 兼容接口。
- 通过 GitHub API 验证开放同仓库 PR，并将精确授权评论归一化成固定 CLI review 命令，不传入评论正文。
- 不 checkout 或运行 PR 代码，禁用自动审批、自动描述、自动改进、仓库/全局配置覆盖。
- 上下文配置 32k，超时 15 分钟；大型 PR 可能被裁剪，不能代替完整仓库审计。
- 普通评论不会取消审核；再次发送同一 PR 的有效审核命令可取消旧审核。

## OpenCode

- 固定 OpenCode CLI 2.5.0；通过 NewAPI 调用 gpt-6.2-sol。
- 拉取 base/head 提交文本快照、差异及路径 manifest，优先读取改动相关模块和直接调用链，跳过二进制、非普通文件、超过 1 MiB 文件及常见凭证文件名。差异超过 8 MiB 或文本快照超过 30 MiB 时拒绝运行。这不等同于秘密扫描。
- 配置 64k 上下文、8192 输出 token、专用 reviewer agent 的 8 个模型步骤及 10 分钟任务超时。以上是成本控制配置，不保证整个任务的累计 token 硬上限，也不保证大 PR 完整覆盖。具体步数及压缩行为需端到端验证。
- 仅允许读、搜索、匹配文件；禁止 Shell、编辑、外部目录、联网工具、MCP、额外模型供应商。不执行插件代码，不运行测试。
- Agent 进程不注入 GitHub token，独立发布任务在 PR 仍开放、head/base 未变化时更新自身报告评论。有效的新审核命令可取消旧任务；普通评论不会取消正在执行的审计。报告 artifact 保存 7 天。
- 不批准、修改、提交或合并代码；报告需明确未覆盖项。

## 验证

合并并启用工作流后，在开放 PR 上分别发送两种命令。查看 Actions 与 PR 评论，确认模型请求、CLI 调用、OpenCode 步数限制及评论发布正常。检查 NewAPI 日志与计费。此前自动版 PR-Agent 已成功运行，OpenCode 曾在执行阶段取消；本次按需版尚未完成端到端验证。普通评论可能产生跳过的 Actions 记录，但不会调用模型。

## 停用与回退

可在 Actions 页面禁用任一工作流。请勿将 AI 审核设成强制合并检查或自动批准条件。
