# NewAPI 双模型代码审核

此功能仅增加 CI，不改变插件版本、运行依赖、配置、登录凭证或业务代码。

## 安装

1. 在仓库 Settings → Secrets and variables → Actions 新增两个 Repository secrets：
   - NEWAPI_BASE_URL：可由 GitHub 托管 Runner 访问的 HTTPS OpenAI 兼容地址，以 /v1 结尾，不加末尾斜杠。
   - NEWAPI_KEY：建议使用 NewAPI 专用令牌，仅允许 gemini-4-hydrogen 与 gpt-6.2-sol，并设置合理的额度。
2. 将部署 PR 合并到 main。两个工作流都需要默认分支上的可信配置。
3. 不要在代码、PR 评论、Actions 日志或聊天中粘贴令牌。

## PR-Agent（日常审核）

- 模型：gemini-4-hydrogen，OpenAI 兼容协议；PR-Agent 固定版本 0.50.0。
- 同仓库非草稿 PR 打开、重新打开、更新及转为 Ready 时自动审核。
- OWNER、MEMBER、COLLABORATOR 可在开放 PR 评论区发送精确指令 /review 手动审核（不接受附加参数）。
- 不 checkout，不运行 PR 代码，禁用仓库/全局 PR-Agent 配置覆盖、自动批准、自动描述及自动改进。
- 若仓库或组织禁止 pull_request_target，请由管理员检查 Actions 事件策略；不要通过 checkout 外部 PR 来绕过限制。
- 32k token 上下文上限；大型 PR 可能被裁剪，不能代替完整仓库审计。

## OpenCode（自动深度审计）

- 模型：gpt-6.2-sol；OpenCode CLI 固定版本 2.5.0。
- 同仓库非草稿 PR 创建、重新打开、推送新提交或转为 Ready 时自动审核，目标分支为 main，无需手动操作。
- 如需重新审计已有 PR，可用 Actions → AI Review - OpenCode Deep Audit → Run workflow → Branch: main → 填写开放的同仓库 PR 编号（例如 29）。
- GitHub Actions 对使用仓库 GITHUB_TOKEN 创建的事件存在递归触发限制；这类 PR 可由维护者手动补审。外部 fork PR 暂不自动审计。
- 拉取 PR base/head 的提交快照与差异；将文本文件重命名为不可自动加载为 OpenCode 配置或指令的普通文本。manifest.json 记录原始文件路径、快照路径及省略项。
- 跳过非普通文件、二进制文件、超过 1 MiB 的文件及常见凭证文件名；差异超过 8 MiB 或文本快照超过 30 MiB 时拒绝运行。这不是自动秘密扫描，已提交的敏感信息仍可能进入差异或源码上下文。
- Agent 只允许读、搜索和匹配文件；禁止 shell、编辑、外部目录、联网工具、MCP 和额外模型供应商。不 checkout 或执行项目代码，不安装项目依赖，不执行测试。
- 审计任务仅具有 GitHub 只读权限，Agent 进程不注入 GitHub token。独立发布任务在 PR head/base 未变化且仍开放、非草稿时发布或更新同一条带标记的 github-actions[bot] 评论；新提交自动取消同 PR 旧运行；报告 artifact 保存 7 天。报告与 Actions 日志可能公开，避免在仓库提交秘密。
- 128k 上下文及 8192 输出 token 是初始保守配置，不代表已测得上游实际限制；超时 30 分钟。
- 报告必须区分事实、疑点和未覆盖项。它不是强制状态检查，不批准、修改、合并代码。

## 首次验证

1. 配置 Secrets 并合并部署 PR 后，新建一个非草稿同仓库测试 PR（目标 main），检查两套 Actions 是否自动触发并发布机器人评论。
2. 推送新的测试提交，检查自动重新审核、旧运行取消、OpenCode 评论更新，以及 NewAPI 流式工具调用是否正常。已有 PR 可发送 /review 并手动补审 OpenCode。
3. 观察 NewAPI 调用日志和额度，检查实际请求模型、错误码及耗时。
4. 若模型返回 400/404/429，优先检查令牌分组、模型 ID、渠道、流式工具调用及上下文限制；不自动切换到其他模型。
5. 若 Actions 权限限制导致评论失败，检查仓库 Actions 权限与组织策略，勿扩大 contents 写权限。

## 停用与回退

在 Actions 界面禁用任一工作流可暂停审核；删除两个 workflow 文件及本文档即可撤销部署。原插件功能不受影响。不要将 AI 审核直接设为自动合并条件。
