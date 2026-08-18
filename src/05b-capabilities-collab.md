# 5b. 能力层（二）：协作、子智能体与工作流

> 本文是白皮书第 5 章《能力层》的深度解析 B 卷，覆盖「协作与智能体编排域」：技能（skill×4）、人机交互（interaction×5）、工作流（workflow×4）、子智能体（subagent×11）、预设（preset×2）、通用工具库（util×7）、工作区（workspace），并以简略带过的方式收尾 boot×2 / bundle×3（已在第 2 章覆盖其形态，此处只点接缝关系）。A 卷（执行与进程域）见 `05a-capabilities-exec.md`。图占位 `<!--FIG subagent-backends-->` 与 `<!--FIG workflow-worker-->` 分别置于子智能体注册表与 worker-thread 小节。

## 5b.1 技能域（skill）

### 5b.1.1 注册表与**三字段稳定排序** `SkillRegistry`（`packages/skill/skill/src/index.ts`）

`ctx.skills` 按层（project / runtime / user / bundled）收集候选，去重合并后喂给模型。同层内重名技能的胜负由**三个键的字典序**决定：候选 `rank`（越小越优先）→ `providerOrder`（服务级单调注册序）→ `localOrder`（同 provider 内的出现序）：

```ts
  // packages/skill/skill/src/index.ts
  function compareIndexedCandidates(left: IndexedCandidate, right: IndexedCandidate): number {
    return left.candidate.rank - right.candidate.rank
      || left.providerOrder - right.providerOrder
      || left.localOrder - right.localOrder
  }
```

```ts
  // packages/skill/skill/src/index.ts
  private async collectLayer(layer: SkillLayer, options: SkillLookupOptions): Promise<LayerCollectResult> {
    const collected = await this.listLayerCandidates(layer, options)
    collected.entries.sort(compareIndexedCandidates)
    const seen = new Set<string>()
    for (const entry of collected.entries) {
      const skill = entry.candidate
      if (seen.has(skill.name)) {
        this.ctx.logger.warn(`skill "${skill.name}" from ${skill.source} ignored because a higher-priority skill already exists`)
        continue
      }
      seen.add(skill.name)
      result.push(entry)
    }
    return { entries: result, cacheable: collected.cacheable }
  }
```

讲解：`collectLayer` 先整体排序再扫重——**排序稳定 + 首个获胜**意味着「更高优先级的同名技能屏蔽低优先级」，被屏蔽者只发 warn 不报错（技能是增强物，不该因冲突拖垮会话）。rank 阶梯：运行期注册的默认 `RUNTIME_RANK = 250`，打包技能与本地 bundled 根默认 `BUNDLED_SKILL_RANK = 600`——同一层内运行时技能默认压过打包技能，provider 可显式声明任意 rank 覆盖。`cacheable` 标志让结果可被查询缓存复用，`signal` 中止检查贯穿收集（`throwIfAborted`），长收集可被取消。

### 5b.1.2 / 5b.1.3 / 5b.1.4 `skill-badge`、`skill-filesystem`、`tool-skill`

`skill-badge` 是打包的 `dsh-badge` 技能 provider（`PROVIDER_NAME = 'dsh-badge'`），示范「技能 = 数据 + provider 包装」的最小形态。`skill-filesystem` 是文件系统发现器：从 project/custom/user 根发现目录包与单文件 Markdown 技能，解析 YAML frontmatter，**经 `ctx.fs` 加载正文**——技能正文的读取也走文件接缝，远端后端下技能依然可读。`tool-skill` 把注册表结果渲染成模型可见的 `<available_skills>` 块（`skills.map(skill => …)` 摘要行），只暴露摘要，正文由按名加载的机制按需取——与系统提示词预算（B 卷 util/output-retention 同源）配合。

## 5b.2 人机交互域（interaction）

### 5b.2.1 命令注册表 `commands`（`packages/interaction/commands/src/index.ts`）

交互 UI 适配器共享的人类命令注册表：`/name` 式命令（`COMMAND_NAME = /^[a-z][a-z0-9_-]*$/u`）注册后由各 UI 派发。`CommandInvocation` 携带已写入 `command/run` 事件的配对 id、精确的 agent、原始输入与 UI 请求拥有的取消信号：

```ts
  // packages/interaction/commands/src/index.ts
  export interface CommandInvocation {
    readonly commandId: CommandId      // 配对 id 已写入本调用的 command/run 事件
    readonly agent: Agent              // 收到命令的精确 agent
    readonly rawInput: string          // 命令名之后的原文，含分隔空白
    readonly signal: AbortSignal       // 由派发 UI 请求拥有的取消信号
  }
```

讲解：实现建立在 `dsh-scope` 的 `NamedEntries`/`ScopedLayers` 之上——命令可按作用域分层覆盖（全局默认 vs 会话级自定义），`CommandId` 是 brand 类型防串用。命令的执行生命周期走会话事件（`command/run`），因此命令与工具调用一样可被审计、可被权限插件裁决。

### 5b.2.2 权限预设 `permission-presets`（`packages/interaction/permission-presets/src/*`）

命名成组的权限裁决策略。`client.ts` 提供客户端侧查询接口，完善模式（第 2 章）里人机共治：预设把「读工作区文件、跑只读命令」等高频裁决折叠成一个可批处理的名字，减少打断。预设不可叠加出「更宽」——组合语义收敛到最严单预设（权限投影是**单一 current 值**：预设表键或派生 custom，无叠加语义），防「两个宽松预设叠成放任」的经典漏洞。

### 5b.2.3 提问工具 `tool-ask-user`（`packages/interaction/tool-ask-user/src/index.ts`）

模型面对用户的显式提问通道 `ask_user_question`，与 `ctx.userQuestions` 协作（`import '@deepseek-ai/dsh-user-questions'` 只做声明合并）：

```ts
  // packages/interaction/tool-ask-user/src/index.ts
  const description = 'Ask the user a concise question when you need confirmation, a choice, or missing information before proceeding. '
    + 'Send one or more questions, each with a stable id that will be echoed in the answer.'
  ctx.tools.register(defineTool({
    name: 'ask_user_question',
    parameters: { questions: { type: 'array', required: true, items: {
      type: 'object', properties: {
        id: { type: 'string', required: true, description: 'Stable id for this question; echoed in the answer.' },
```

讲解：一问一答带稳定 id，答案回显 id 使模型能把多条并发问题的回答精确配对——这与子智能体消息的 callId 关联是同一「结构化协程」思想。问题走队列（`user-questions`），UI 弹窗/终端渲染各自适配，工具层不感知 UI 形态。

### 5b.2.4 / 5b.2.5 审批与问题队列（`user-approval` / `user-questions`）

`user-approval` 是敏感动作（升级、写非工作区路径、外部命令）的人类审批闸门，与 fs/bash 升级流（A 卷）对接：升级工具调用先到审批队列，批准才重解析策略。`user-questions` 是纯粹的**问题队列服务**（enqueue/resolve/cancel 生命周期），`tool-ask-user` 与 UI 都只碰它——队列与问题、答案与取消信号的配对都在这里，UI 换皮肤不影响语义。

## 5b.3 工作流域（workflow）

### 5b.3.1 接缝 `WorkflowEngine`（`packages/workflow/workflow/src/index.ts`）

```ts
  // packages/workflow/workflow/src/index.ts
  /** 契约：非法请求在发布前抛错；活的 run 归 holder 所有，result 永不 reject…… */
  export abstract class WorkflowEngine extends Service {
    constructor(ctx: Context) { super(ctx, 'workflowEngine') }
    /** Parse and execute a workflow script. */
    abstract start(request: WorkflowStartRequest): WorkflowRun
  }
```

讲解：`start` 拼接脚本与其 `args`，返回活的 `WorkflowRun`——**result 永不 reject**（成败都折叠进结果），取消与释放有界、释放等待子清理且不越界，`workflow/end` 恰好在结果定居时触发一次。生命周期监听者的失败被包含并记日志，不伤及 run 本身。

### 5b.3.2 工具 `tool-workflow`（`packages/workflow/tool-workflow/src/index.ts`）

模型面 `workflow` 工具：跑一段 JS 编排脚本，扇出子智能体，返回脚本终值：

```ts
  // packages/workflow/tool-workflow/src/index.ts（模块 doc + DESCRIPTION）
  // The model-facing `workflow` tool: run a JavaScript orchestration script that fans out
  // subagents, and return the script's final value. It owns the model-facing schema
  // and run lifecycle; script …
  // 描述：Run a JavaScript workflow script that orchestrates subagents at scale. Use this for
  // work that fans out across many independent pieces — an audit over many files, a migration,
  // multi-angle research, adversarial verification of findings — …
```

讲解：工具层持有 schema 与 run 生命周期（`tool-workflow/run-start` 事件带 runId/name 进会话日志）；脚本把「逐轮委托」压缩成「一次编排」。与 Ralph（5b.3.3）的分工：workflow 是同会话扇出，Ralph 是跨会话新鲜迭代。

### 5b.3.3 `tool-ralph`：**fresh-agent 循环 + 整键 decode**（`packages/workflow/tool-ralph/src/index.ts`）

`ralph` 工具跑一个**固定脚本、部署所有**的前台循环：每轮启动一个全新子智能体，只携带不可变目标与上一轮的有界结构化交接；模型只提供数据，改不了循环、provider 路由、schema 或交接校验：

```ts
  // packages/workflow/tool-ralph/src/index.ts
  const RALPH_SCRIPT = String.raw`
  const reportSchema = {
    type: 'object',
    properties: {
      status: { type: 'string', enum: ['continue', 'complete', 'blocked'] },
      summary: { type: 'string' }, …
  `
  // 系统提示词: 'You are one fresh worker in a foreground Ralph loop. You receive no parent
  // conversation and no prior child session. Do not call the ralph tool: this round already is its worker.'
```

```ts
  // packages/workflow/tool-ralph/src/index.ts
  function validateReport(report) {
    if (report === null || typeof report !== 'object' || Array.isArray(report)) {
      throw new Error('Ralph child returned no structured round report')
    }
    if (!normalizedText(report.summary)) { … }
    if (!normalizedList(report.evidence) || !normalizedList(report.nextSteps)) { … }
    if (typeof report.blocker !== 'string' || report.blocker !== report.blocker.trim()) { … }
    switch (report.status) { case 'continue': … }
```

讲解：交接物是**整键（整型）decode 的强校验 JSON**——`normalizedText`/`normalizedList` 强制「非空、去首尾空白」，报错即失败该轮，绝不把脏数据结构传进下一轮。轮间边界=会话边界：每轮 fresh child 无父母对话、无前子会话，共享工作区是唯一持久记忆（「completion and blockers are worker reports, not independent evaluation」——完成与否以 worker 报告为准，不做第三方评测）。工具描述强制「仅在直接人类明确要求 Ralph/新鲜迭代时使用」，把这类昂贵循环与普通 goal 工具、纯扇出工作流划清边界。

### 5b.3.4 `workflow-worker-thread`：**标签+载荷双向协议与 JSON 投影桥接**（`packages/workflow/workflow-worker-thread/src/*`）

worker 实现在新鲜 worker 的**可逃逸 vm 上下文**里执行模型脚本，`agent()` 调用桥回宿主子智能体；thread 防同步脚本阻塞宿主并允许强制终止——注释明言这是 containment 而非安全边界。两侧通信是**枚举标签 + 载荷映射 + 派生消息联合**的封闭协议：

```ts
  // packages/workflow/workflow-worker-thread/src/protocol.ts
  export enum WorkerToHostType {
    Ready = 'ready',            // 启动握手：会话已在监听，等待 Go
    Phase = 'phase',            // { title } 阶段标题
    Log = 'log',                // { message } 日志原文
    AgentStart = 'agent-start', // { info } 子智能体调用开始（序号/标签/阶段/子 id）
    AgentEnd = 'agent-end',     // { info } 调用身份 + 结局
    ChildStart = 'child-start', // { callId, request } RPC 关联 id + 请求
    ChildDispose = 'child-dispose', // { callId }
  }
```

讲解：协议注释自述——「Payloads are plain JSON by construction for structured clone. Both directions are closed engine protocols whose receivers use `assertNever`; generic typed senders make tag/payload mismatches compile-time errors rather than silently skipped messages.」即：双向都是封闭协议，接收端 `assertNever` 穷尽、发送端泛型按标签绑载荷，**标签/载荷错配是编译错误**而非运行期静默丢消息。worker 内的 JSON 投影把 vm 里的任意值序列化投影回宿主会话事件（阶段、日志、子调用），宿主侧再以 session projection 还原成可审计的会话记录——这就是「脚本里发生了什么」能被 replay 重放的桥。

<!--FIG workflow-worker-->

## 5b.4 子智能体域（subagent）

### 5b.4.1 主注册表 `subagent`（`packages/subagent/subagent/src/index.ts`）

`ctx.subagents` 是**命名 provider 注册表**：spawn/fork/acp/dsh-sdk 等 provider 以唯一名字注册，调用方按名字选；形态刻意镜像 LLM adapter 注册表而非单一 executor 服务：

```ts
  // packages/subagent/subagent/src/index.ts
  // Service Definition for the subagent capability seam (`ctx.subagents`): a named-provider
  // registry plus … providers coexist here: each registers under a unique name and a caller
  // picks one by name. The shape mirrors the LLM adapter registry (`LlmRuntime.registerAdapter`),
  // not the single-service bash executor.
  registerProvider(provider: SubagentProvider): () => void { … }
  registerContinuableSetup(contribution: ContinuableSetupContribution): () => void { … }
```

讲解：注册表之上还有**可延续子操作（continuable）**登记——背景子智能体的「继续发消息/打断」能力由 provider 自声明，不是注册表内置猜测。`subagentTimingProjectionDefinition`/`subagentIdentityProjectionDefinition` 两个 session projection 把子调用时序与身份投影进会话记录（与 workflow 的 JSON 投影桥同一机制家族）。provider 离开注册表时仍在跑的 run 继续归 holder 所有——注册表只管发现，不管已发布 run 的生死。

<!--FIG subagent-backends-->

### 5b.4.2 共享一次驱动 `subagent-in-process-driver`（`packages/subagent/subagent-in-process-driver/src/index.ts`）

<!--FIG subagent-flow-->

spawn 与 fork 两个 provider 共用的**单次运行驱动**：

```ts
  // packages/subagent/subagent-in-process-driver/src/index.ts
  export interface InProcessRunOptions {
    /** Completed-turn seed for fork, or undefined for a fresh spawn. */
    readonly seed?: SessionEvent[]
  }
```

讲解：agent 工厂的创建事务拥有未发布 setup 与回滚；发布后唯一的静止生命周期 owner 是 provider 调用者持有的 `AgentHandle`。**可延续子智能体永不走这里**——continuation 管理器直接组合并驱动它们——所以此驱动恰好拥有「一轮、一结果」的语义。fork 与 spawn 的区别收敛成一个可选 `seed`（已完成的轮事件），真正共享的是驱动本体。

### 5b.4.3 / 5b.4.4 `subagent-spawn-in-process` / `subagent-fork-in-process`

二者的插件名与默认 provider 名（`spawn` / `fork`）在各自包中声明，工厂经共享驱动发布。spawn 起全新孩子（无种子），fork 用父会话的已定轮做种子续写（`seed: SessionEvent[]`），并带 fork 一致性门（注册表 5b.4.1 头注释：gate 证明值在 fork 种子之后——防把孩子未经历过的父侧状态喂进去）。

### 5b.4.5 `subagent-dsh-sdk`：**stdio JSON-RPC 子 runtime**（`packages/subagent/subagent-dsh-sdk/src/run.ts`）

驱动一个**全新进程的 DeepSeek Harness runtime**：child 就是 `dsh-jsonrpc-agent`（或打包 exe），通过 stdio JSON-RPC（`@deepseek-ai/dsh-sdk-client`）受控：

```ts
  // packages/subagent/subagent-dsh-sdk/src/run.ts（模块 doc）
  // Fresh-process SDK subagent client. Drives one child DeepSeek Harness
  // runtime over stdio JSON-RPC through `@deepseek-ai/dsh-sdk-client` and owns
  // cancellation and quiescent disposal. Structure mirrors the ACP backend:
  // publish after the child handshake, flatten child failures into stop reasons,
  // tear down to quiescence. The child is spawned BY the SDK client rather than
  // through `ctx.subprocess` — the subprocess seam's documented exception for
  // SDK-managed transports — so this driver applies the seam's shared env scrub itself.
```

讲解：子进程由 SDK client 直接 spawn 而非 `ctx.subprocess`——这是子进程接缝**文档化的例外**（SDK 自管传输），代价是驱动要自己执行接缝的环境清洗（env scrub），防子 runtime 继承宿主的敏感环境变量串到父会话上下文之外。执行后握手才发布（publish after handshake），失败折叠成 stop reason，拆除到静止。

### 5b.4.6 / 5b.4.7 / 5b.4.8 外部后端（`subagent-acp` / `subagent-claude-code` / `subagent-codex`）

`subagent-acp` 用 **ACP（Agent Client Protocol）** 驱动外部 agent（仅具名导出——`docs/postmortem/0001-acp-default-export-drops-inject.md` 记录了默认导出会丢 loader 注入元数据的教训，postmortem 制度化）。`subagent-claude-code`（`ClaudeCodeProvider implements SubagentProvider`）与 `subagent-codex`（跑官方 `codex app-server --stdio`）同构：子进程后端都在父会话的委托沙箱/环境下执行，文本经协议翻译成统一 turn 结局。三个包都用 `--stdio`/协议端口而非交互 TTY，保证可编程、可取消、可审计。

### 5b.4.9 工具 `tool-subagent`（`packages/subagent/tool-subagent/src/index.ts`）

模型面 `subagent` 工具：`provider` 参数选注册表名（`spawn`/`acp`/…），`run_in_background`（默认 true）决定前台聚合还是后台作业；`continuable` 默认后台并要求 provider 自证支持延续——工具层不内置任何 provider 的知识。

### 5b.4.10 `tool-subagent-control`：**send_message 投递即确认**（`packages/subagent/tool-subagent-control/src/index.ts`）

```ts
  // packages/subagent/tool-subagent-control/src/index.ts（描述原文）
  // 'Send a message to a background subagent by its subagent id, continuing the same conversation. It '
  // + '… subagent — only confirmation that the message was delivered — so use it to give it more work. A '
  // + 'failure means the message was NOT delivered.'
```

讲解：`send_message` 的返回值**只是投递确认，不是处理结果**——语义被写死在工具描述里，明确禁止模型把「已投递」误读成「已完成」。配套 `interrupt_agent` 请求取消当前轮：排队中的消息保持停驻等后续 send_message，子智能体自己起的子智能体继续跑——打断是有界语义，不级联。描述里这类反误导措辞是工具层可信度设计的一等公民。

### 5b.4.11 `tool-subagent-report`（`packages/subagent/tool-subagent-report/src/index.ts`）

装进**每个子智能体**的子作用域 `report` 工具：孩子用它向父报告结论，父侧调度（`Config` 控制已接受的报告如何在父上被安排）。报告经注册表的 continuation 通道回父会话，形成「父发活 → 子报告 → 父裁决」的闭环，与 Ralph 轮报告的强校验一脉相承。

## 5b.5 预设域（preset）

### 5b.5.1 `agent-presets`（`packages/preset/agent-presets/src/*`）

预设 = 一段**挂载进组合的 `cordis.yml` 子树**。`mount.ts` 的关键语义是**常设作用域挂载**：

```ts
  // packages/preset/agent-presets/src/index.ts（mount doc 摘）
  // …preset `cordis.yml`, mounted ONCE per preset under a standing scope and …
  // The standing mount is what makes a preset one composition rather than one …
  // agent joins by having its scope key parented to the mount's …
```

讲解：Include 把预设的插件/工具/指令树挂进常设作用域，agent 加入的方式是**把自身 scope key 置为挂载点的子级**——因此预设的配置、discovery、session 装配（`discovery.ts`/`session.ts`）都是组合的一部分，而非运行时拷贝。卸载预设即整棵子树消失，热重载安全。

### 5b.5.2 `persona`（`packages/preset/persona/src/index.ts`）

per-agent 人设是可组合行：全局人设归 `dsh-system-prompt` 的 config 管；agent 预设可**遮蔽**部署人设（仅该会话），与 `dsh-subagent` 给子智能体装的 per-child 人设完全同机制——「人设 = 作用域行」，可叠加可遮蔽，不是全局单例。

## 5b.6 通用工具库域（util）

- **atomic-write**（`packages/util/atomic-write/src/index.ts`）：`WriteFileAtomicOptions`——临时文件 + 重命名/落盘语义的原子写原语，fs-local 的 `editText` CAS 原子发布（含 diffBasis）的底层支撑。
- **brand**（`packages/util/brand/src/index.ts`）：`export type Branded<B extends string> = string & { readonly [BRAND]: B }`——名义类型原语，`CommandId`/`TerminalSessionId`/`WorkflowRunId` 等 id 全部是它的实例，防「字符串猜错了类型」。
- **home-paths**（`packages/util/home-paths/src/index.ts`）：`DSH_HOME_ENV = 'DSH_HOME'`、目录名 `'.dsh'` 与 `resolveDshHome`——进程加载时的单一家目录真理来源，shell-env 与持久化层都引用它。
- **launch-environment**（`packages/util/launch-environment/src/index.ts`）：`LaunchEnvironmentSource = 'process' | 'project-env' | 'user-env'`——分层来源（进程 / 项目 .env / 用户级），每层条目带来源标记，快照不可变；子进程环境注入据此去重与追踪来源。
- **native-command**（`packages/util/native-command/src/index.ts`）：`runNativeCommand(command, args, signal)`——不经 shell 的直接执行原语（spawn argv 直通），shell 注入防护的最底层；凡「必须不经过 shell」的位置都用它。
- **output-retention**（`packages/util/output-retention/src/index.ts`）：`ItemRetainer`（bound 有序逻辑单元：路径/grep 匹配）与 `TextRetainer`（bound 字节文本流：bash 输出/web 正文，head/tail/headTail 保留且不拆 UTF-8）——「我们留了什么、omit 了什么」的机械答案；**库而非服务**：无 ctx、无事件、实例内状态，工具包直接 import。
- **timeout**（`packages/util/timeout/src/index.ts`）：`TimeoutReason`（能力属主超时码 + 过期毫秒）、`clampTimeout`/`deadline`、`MAX_TIMER_DELAY_MS = 2_147_483_647`——全书超时的单一词典：provider 抛 `TimeoutReason`，对外经 `timeoutOf` 翻译成带码结果。
- **workspace**（`packages/workspace/workspace/src/*`）：工作区实体的发现与规范（`entity.ts`/`spec.ts`/`paths.ts`）——`WorkspaceRecord` / `WorkspaceDomainSpec` 的会话语义与可见路径约束。注意区分它的邻居：`resolveWorkspaceRoot`（canonicalPath 规范化）定义于 `packages/sandbox/sandbox-policy/src/index.ts:33`，沙箱可写根 `writableRoots`（workspaceRoot + `/tmp` + 平台临时目录）来自 `packages/sandbox/sandbox/src/roots.ts:52`，会话 cwd 由会话层提供——各司其职，不都在 workspace 包。

## 5b.7 启动与打包（简略）

- **boot/app-boot**：把 Cordis 组合引导成可执行应用（配置加载、插件装配、生命周期）；**boot/cmdline**：命令行解析与子命令分派，把 `dsh …` 参数映射进 app-boot 的配置。
- **bundle/base、bundle/headless、bundle/web-app**：三种交付形态的打包层——base 是核心库集，headless 是 CLI 无头形态（自动化/CI），web-app 是 Web UI 形态。三者在第 2 章已详述，这里只强调一点：**它们都是组合的「形态层」，不含任何能力实现**——同一套能力包（本 A/B 两卷全部内容）按形态挑装配，不按形态分叉实现。

## 第 5 章总结

能力层以「**接缝 → 实现 → 策略/工具**」三层结构把几乎一切模型可触达的外部效应收敛为可替换、可审计、可组合的包。A 卷证明执行域的接缝可以叠加出纵深：fs 的 read-before-edit 版本守卫、fs-sandbox 的每调用新鲜路径围栏、terminal-bash 的模式变更栅栏、worker-thread 的事件循环忙时预算——每层各自只守一件事，组合起来才构成「可信、可解释、不可静默扩大」的执行语义。B 卷证明协作域的接缝可以叠加出编排：子智能体注册表容纳进程内、SDK 子 runtime 与外部 ACP/CLI 三类后端而不改工具面；workflow 用封闭的标签-载荷协议把脚本世界桥回可审计的会话记录；Ralph 用整键校验的交接物保证轮间只传干净的结构化状态。贯穿两卷的四个设计习惯：能力事实（sandboxMode/language/isolation）由实现声明、工具诚实呈现；错误一律结构化（FS_SANDBOX_DENIED、TimeoutReason code）；策略与执行分离（观测策略、审批闸门、升级裁决都不住在 provider 里）；以及「边界即文档」——每个接缝的注释都同时写清能力与责任。能力层因此不是功能清单，而是一组可推演的安全与编排不变量。