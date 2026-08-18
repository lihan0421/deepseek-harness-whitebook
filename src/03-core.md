> 本章是全书最重的一章：`packages/core/*`（约 13.6K 行）是 Agent runtime 的心脏。按依赖顺序走：**scope（作用域）→ session（事件源）→ system-prompt（装配）→ tools（执行管线）→ agent（契约）→ agent-loop（驱动器）**。读完你应该能回答："一个 user 消息进来，代码路径上每一行发生了什么"。

## 3.1 core/scope —— 作用域原语

代码路径：`packages/core/scope/src/index.ts`（204 行）+ `store.ts`（267 行）。整个包只有两个核心概念：**ScopeKey**（不透明对象身份）与 **Scope**（打上标签的 Cordis 上下文）。它解决的问题：**一个进程里跑着多个 agent，它们的注册（工具、prompt section、监听者）凭什么不互相污染？事件凭什么只发给相关的 agent？**

```ts
/** An opaque, identity-compared scope key. */
export type ScopeKey = object

/** Context tag written by {@link createScope}. */
const kScope = Symbol('dsh.scope')

declare const ScopedBrand: unique symbol

export type Scoped<T extends object> = object & { readonly [ScopedBrand]: T }

/** The key associated with each carrier. Presence distinguishes an unkeyed carrier from a non-carrier. */
const carrierKeys = new WeakMap<object, ScopeKey | undefined>()

/** The enclosing scope of each key. */
const scopeParents = new WeakMap<ScopeKey, ScopeKey>()
```

**逐段讲解**：

1. **`ScopeKey = object` 而非字符串/uuid**：作用域身份就是**对象本身**。所有关系（父子、载体归属）都存 `WeakMap`——key 是对象，随 GC 回收，**不需要清理表项**，也天然防伪造（拿不到对象就造不出这个 scope）。

2. **`Scoped<T>` 是"只路由不暴露"的接收者类型**：`Scoped<Agent>` 类型的监听者参数在编译期携带主题类型用于派发检查，但**载体不暴露主题的属性**——事件 payload 里才携带真正的 subject。这防止了监听者通过 carrier 越权访问主题内部。

3. **一条父子关系驱动两个方向**：

```ts
function linkScopeParent(key: ScopeKey, parent: ScopeKey): void {
  for (let cursor: ScopeKey | undefined = parent; cursor !== undefined; cursor = scopeParents.get(cursor)) {
    if (cursor === key) throw new Error('dsh-scope: scope parent link would form a cycle')
  }
  scopeParents.set(key, parent)
}

export function bindScopeParent(key: ScopeKey, parent: ScopeKey): ScopeParentBinding {
  if (scopeParents.has(key)) {
    throw new Error('dsh-scope: scope key is already bound to a parent; re-linking requires the binding returned by the original bind')
  }
  linkScopeParent(key, parent)
  return { rebind(next: ScopeKey): void { linkScopeParent(key, next) } }
}
```

    - **注册视图向下继承**：`ScopedLayers` 在子 scope 里能看到祖先层——全局（根 scope）注册的工具，在 agent scope 里可见；
    - **事件准入向上延伸**：`scopeTarget` 生成的载体让"带祖先标签的监听者"收到发往后代 key 的事件——全局监听者收到所有 agent 的事件，agent-scoped 监听者只收到属于自己的。
    - **环检测**：每次写父链都沿链走到根，发现闭环立即抛错；
    - **绑一次、只许 binder rebind**：`bindScopeParent` 返回唯一 `ScopeParentBinding`——"移动作用域父链"是受控操作（供 blank-session recompose 契约使用，注释明确：只有原 binder 能 re-link，且要求旧父链下没有留存产物）。

<!--FIG scope-tree-->

`store.ts` 的 `ScopedLayers`/`NamedEntries`/`AnonymousEntries` 是存储面：每层维护**命名条目表**（名 → 定义）与**匿名条目表**（贡献者以自身 disposer 识别），注册按 ctx 的 scope 归属落层，查询沿父链合并视图。agent-loop 构造器里的 `createScope(loopCtx, this)` 与 `this.ctx = this.scope.ctx.extend({ agent: this })` 就是给每个 agent mint 一个 scope 并把 `agent` 关联挂到上下文上（见 3.6.1）。

## 3.2 core/session —— 事件源会话存储

代码路径：`packages/core/session/src/`（index.ts 1157 行、types.ts 436 行、surface.ts 460 行、request-header.ts、chunk-rows.ts、repair.ts、preparation.ts）。

### 3.2.1 设计立场（头注释原文）

```ts
/**
 * Event-sourced session service: append-only session log, in-memory store, and
 * the derived LLM message history. Persistence is a plugin concern (subscribe
 * to `session/event`, drain on `session/flush`).
 *
 * @module @deepseek-ai/dsh-session
 */
```

**三句话定义全局**：① 一切经历是 **append-only 事件日志**；② 活会话在**内存**；③ **持久化是插件职责**——谁想落盘，谁订阅 `session/event`（每事件异步广播）、响应 `session/flush`（并行等待所有监听者）。core 自身不碰磁盘、不碰 JSONL、不碰 SQLite。

### 3.2.2 事件信封：白名单校验

```ts
function assertSessionEventEnvelope(value: Record<string, unknown>, index: number): asserts value is SessionEvent {
  const event = value
  if (event['type'] === 'request/header-delta') {
    throw new Error(`seed event at index ${index} uses unsupported legacy request/header-delta format`)
  }
  for (const key in event) {
    switch (key) {
      case 'type': case 'seq': case 'time': case 'data':
      case 'surfaceOp': case 'sourceEventSeqs': case 'ignorable':
        break
      default:
        throw new Error(`seed event at index ${index} has an invalid event envelope`)
    }
  }
  const type = event['type']
  const seq = event['seq']
  const time = event['time']
  if (typeof type !== 'string' || typeof seq !== 'number' || !Number.isSafeInteger(seq) || seq < 0
    || typeof time !== 'number' || !Number.isSafeInteger(time)
    || event['data'] === undefined
    || (event['ignorable'] !== undefined && event['ignorable'] !== true)) {
    throw new Error(`seed event at index ${index} has an invalid event envelope`)
  }
  …
}
```

**讲解**：事件信封固定七个键：`type / seq / time / data / surfaceOp? / sourceEventSeqs? / ignorable?`。**白名单校验**——多一个键都拒绝，杜绝"事件悄悄长出新媒体"；`seq` 必须安全非负整数；`ignorable` 只能缺省或为 `true`（被标记的事件在派生模型历史时跳过）。旧格式 `request/header-delta` **显式拒绝而非悄悄兼容**——格式升级走显式迁移，绝不静默降级。每个事件在**加载/seed 边界**逐条过这个校验。

### 3.2.3 不可变性与两条导入路径

```ts
export function adoptSessionEvent<T extends SessionEvent>(event: T): T {
  assertMessageEventShape(event, `session event at seq ${event.seq}`)
  switch (event.type) {
    case 'user/message': deepFreeze(event.data); break
    case 'assistant/message':
    case 'tool/result': deepFreeze(event.data.message); break
    default: break
  }
  return event
}
export function snapshotSessionEvent<T extends SessionEvent>(event: T): T {
  return adoptSessionEvent(structuredClone(event))
}
```

**讲解**：两个入口对应两种所有权契约——`adopt` 用于**独享所有权**跨可信边界导入：不拷贝、原地深冻结、**零复制 hot path**（agent-loop 每 chunk 都要 append，不能在这里浪费拷贝）；`snapshot` 用于**所有权不确定**：先 `structuredClone` 再冻结。冻结只针对携带 message 的三类事件，其余（turn/step/…）数据本身已是纯 JSON。`freezeRestoredObject` 是加载路径专用的**迭代式**深冻结（避免大日志递归爆栈，注释明说"不消耗 JS 调用栈"）。

### 3.2.4 会话头校验

```ts
function validateSessionHeader(id: SessionId, input: unknown): SessionHeader {
  if (input === null || typeof input !== 'object' || Array.isArray(input)) {
    throw new Error('session header is not a plain JSON record')
  }
  const record = input as Record<string, unknown>
  if (record.version !== SESSION_FORMAT_VERSION) throw new Error(...)
  if (record.id !== id) throw new Error(...)
  if (typeof record.createdAt !== 'number' || !Number.isSafeInteger(record.createdAt) || record.createdAt < 0) throw new Error(...)
  if (record.cwd !== undefined) {
    if (typeof record.cwd !== 'string') throw new Error(...)
    if (!isAbsolute(record.cwd)) throw new Error(`session header cwd must be an absolute path, got "${record.cwd}"`)
  }
  // parentSession / seedLength / origin('subagent') / delegationDepth / agentPreset 均有对应校验
  return deepFreeze(record as unknown as SessionHeader)
}
```

**关键校验语义**：版本必须精确匹配；id 必须与会话 id 一致；`cwd` 必须是**绝对路径**；`origin` 只允许 `'subagent'`（说明该会话是子代理产物）；`delegationDepth` 是递归预算（防子代理无限嵌套）。`snapshotSessionHeader` 还要先过 `snapshotJsonValue`——**必须无损 JSON 序列化**，否则抛错。

### 3.2.5 模型可见历史由 surface 派生

`surface.ts`（460 行）是"持久化日志 ≠ 模型视图"的核心：日志是完整事实（含全部 chunk、tool 输出），而模型看到的 message 历史由 `SessionSurface` 折叠（fold）逻辑从事件流计算。关键概念：

- 事件上的 `surfaceOp: 'append' | 'replace'` 标注它对 surface 的作用；
- `foldSurface` 重放：`user/message`、`assistant/message` 追加；`tool/result` 配对到对应 tool-call；**surface 替换规则**（超长 tool 结果改写为引用的 spill 机制见 4.x）；
- `deriveEventMessage`：把事件变成派生后的消息形态；
- `request-header.ts` 提供 `canonicalHeader`（规范化请求头：config + adapterDefaults + system + tools）与 `headerEquals`——`request/header` 事件记录每次请求的冻结配置，agent-loop 用它做 max-tokens 粘性与"header 变更时追加新 header"。

`chunk-rows.ts` 是持久化侧的压缩：assistant 流式 chunk 在落盘时**打包成游程编码**（`packChunkRuns` 输出 `StorageRecord[]`——`ChunkRow` 是其中一种，`decodeStorageRecord` 解回）——日志不存逐 chunk 原始行，省体积。

## 3.3 core/system-prompt —— 系统提示词装配注册表

代码路径：`packages/core/system-prompt/src/index.ts`（545 行）。

```ts
/** One contributed section of the system prompt (registry input). */
export interface PromptSection {
  /** 唯一名 —— 重名注册抛错 */
  readonly name: string
  /** 按升序拼接。约定：-100 是 harness 身份，0 是部署 persona，工具指南用 100–199 */
  readonly order: number
  /** 静态文本或每次装配时用 AssembleContext 求值的 provider；文本可含 {{variable}} */
  readonly text: string | ((context: AssembleContext) => string)
  /** 视为完整系统提示词；装配后恢复为该 section 独一份。多于一个 effective complete 即失败 */
  readonly complete?: boolean
}

/** Dynamic model context materialized as a durable user-role snapshot. */
export interface PromptContext {
  readonly name: string
  readonly order: number
  readonly text: string | ((context: AssembleContext) => string)
}
```

**讲解**：系统提示词不是"一段字符串"，而是**有序 section 注册表**：

- `order` 是**约定俗成的分区**：`-100` harness 身份（告诉模型"你在 dsh 里"）、`0` 部署 persona、`100-199` 工具指南带。无论插件挂载顺序如何，最终 prompt 的结构稳定——这是"prompt 工程可组合化"的关键；
- `complete: true` 的 section 语义最强：它就是替代整个系统提示词（部署方完全定制 prompt 的逃生门）。装配仍先跑协作 waterfall（解析 tools、contexts、variables），随后**恢复该区段为唯一提示词**；多于一个 effective complete 装配失败——部署冲突必须显式暴露；
- `PromptContext` 是**动态模型上下文**：materialize 成 user-role 快照（durable），agent-loop 在 preStep 里注入下一个 step（见 3.6.3 的 runtimeContext.project）。

装配入口 `systemPrompt.assemble(context)` 先逐一求值所有 provider，产出可变的 `PromptAssembly`（sections + tools + variables），然后走 `system-prompt/assemble` **waterfall** 事件：监听者可以改写装配体，返回值权威。最终 `renderPrompt(assembly)` 执行 `{{variable}}` 插值得到 system 字符串。agent-loop 里每 step 调一次：

```ts
const assembly = await this.loopCtx.systemPrompt.assemble(assembleContextFor(this, signal))
const sections = renderContextSections(assembly)
const context = this.runtimeContext.project(joinContextSections(sections), sections)
```

## 3.4 core/tools —— 工具注册与执行管线

代码路径：`packages/core/tools/src/index.ts`（1946 行，core 最大单包）。

### 3.4.1 register：四个强约束

```ts
register(definition: ToolDefinition): () => void {
  const name = definition.name
  const output = (definition as Partial<ToolDefinition>).output
  if (output === undefined || typeof output !== 'object'
    || typeof output.render !== 'function'
    || (output.presentationMeta !== undefined && typeof output.presentationMeta !== 'function')) {
    throw new TypeError(`tool "${name}" must declare output { schema, render, presentationMeta? }`)
  }
  assertSupportedJsonSchema(output.schema)
  const timeoutMs = definition.timeoutMs
  if (timeoutMs !== undefined && (!Number.isFinite(timeoutMs) || timeoutMs <= 0)) {
    throw new TypeError(`tool "${name}" timeoutMs must be a positive finite number`)
  }
  // run_code 名字无条件保留：任何 agent 都可能为自己选择 code mode
  if (name === RUN_CODE_NAME) {
    throw new Error(`tool name "${RUN_CODE_NAME}" is reserved for the Code Mode presentation transport and cannot be registered or shadowed`)
  }
  return this.layers.effect(this.ctx, layer => layer.tools.insert(name, definition), { label: 'tools.register()' })
}
```

**讲解**：① 每个工具**必须**声明 `output { schema, render }`——工具产出有 JSON Schema 校验、有 UI 渲染器（模型能调用的东西，人都能看懂）；② JSON Schema 必须在支持集内（`assertSupportedJsonSchema` 防伪 schema）；③ `timeoutMs` 若声明必须是正有限数；④ **`run_code` 无条件保留**——任何 agent 都可能为自己选 code mode，所以这个名字对谁都不能让渡。注册走 `ScopedLayers.effect`：工具落到当前 scope 的层，返回的 disposer 精确撤销（HMR/插件卸载可干净回滚）。

### 3.4.2 restrict：per-agent 工具白/黑名单

```ts
restrict(filter: ToolRestriction): () => void {
  const scope = scopeOf(this.ctx)
  if (scope === undefined) {
    throw new Error('tools.restrict() requires a scoped context (agent.ctx): a context-global restriction would mask every agent — deny the tool for the intended agent instead')
  }
  const allow = filter.allow
  const deny = filter.deny
  if (allow === undefined && deny === undefined) {
    throw new Error('tools.restrict({}) is a no-op: pass `allow` and/or `deny` (an empty filter is almost always a materialized-empty-config bug)')
  }
  const known = this.view(scope).restrictableNames
  const unknown = [...allow ?? [], ...deny ?? []].filter(name => !known.has(name))
  if (unknown.length > 0) {
    throw new Error(`tools.restrict() names unknown global tool${unknown.length > 1 ? 's' : ''} ${unknown.map(n => `"${n}"`).join(', ')}; known global tools: ${[...known].sort().join(', ') || '(none)'}`)
  }
  // ...（compiled 的构造与 run_code 无条件保留检查省略）
  return this.layers.effect(this.ctx, layer => layer.restrictions.append(compiled), { label: 'tools.restrict()' })
}
```

**讲解**：`restrict` 强制要求**作用域上下文**——全局 mask 会同时遮掉所有 agent 的工具，这是设计禁止的（报错信息直接告诉你"为意图中的那个 agent 单独 deny 吧"）。空过滤是 no-op 也拒绝（"几乎总是空配置 bug"）。未知工具名报错时**列出全部已知全局工具**——错误信息即文档。限制是可叠加的（restrictions.append），多次 restrict 取交集。

### 3.4.3 guard：单调守卫

```ts
/**
 * Register a monotonic guard after the extensible `tools/pre-execute`
 * waterfall. A plain-context guard applies globally; one registered through
 * `agent.ctx` applies only to that agent. Any matching guard may deny by
 * returning a reason, while no guard can force-allow a call another guard
 * denied. The exact effect disposer is returned for ordered ownership and
 * HMR cleanup.
 */
guard(guard: ToolGuard): () => void {
  return this.layers.effect(this.ctx, layer => layer.guards.append(guard), { label: 'tools.guard()', notify: false })
}
```

**讲解**："单调"是整个守卫体系的关键性质：**任何匹配的 guard 都可能以 reason 拒绝，但没有任何 guard 能强放行另一个 guard 已拒绝的调用**——权限只能收不能放，杜绝"后注册者越权放行"。

<!--FIG tool-pipeline-->

### 3.4.4 Code Mode：把工具集折叠成一个 run_code

```ts
const CODE_ONLY_INSTRUCTION = `\`${RUN_CODE_NAME}\` is the only tool you can call directly — a tool call naming any other tool fails. Reach every tool the SDK declares below from inside the program.`

const SDK_RENDERERS: Record<string, (schemas: ToolSdkSchema[]) => string> = {
  typescript: renderToolsSdk,
  python: renderToolsSdkPy,
} satisfies Record<CodeSdkLanguage, (schemas: ToolSdkSchema[]) => string>
```

**讲解**：Code Mode 是 dsh 最鲜明的设计之一：把全部工具 schema 编译成 **TypeScript / Python 的 SDK 类型**（`ts-types.ts` 的 `jsonSchemaToTs`/`renderToolsSdk`、`py-types.ts` 的 Python 版），作为 `tools:sdk` section 写进系统提示词；模型只能调用 `run_code` 这一个工具，在程序内部通过 SDK 触达其余全部能力。`COLLAPSE_SECTION_ORDER = 99` 控制折叠声明在 prompt 中的位置：在 persona 之后、每个工具指南（100-199 波段）之前——先告诉模型"你只能调这个"，再告诉它"每个工具是干嘛的"。而 "规则只能靠被拒绝才发现就太迟了"——所以"调用其他工具会失败"被**写进 prompt** 而非只靠运行时拒绝。`satisfies` 子句把渲染表键集钉死在 `CodeSdkLanguage` 联合类型上：新增后端语言漏改任何一处（language 成员 / 渲染表 / run_code schema 表）直接 typecheck 失败。

## 3.5 core/agent —— Agent 契约、注册表与事件词汇

代码路径：`packages/core/agent/src/`（index.ts 706 行 + runtime-types.ts 292 行 + inbox.ts + dispatch.ts + model-selection.ts）。

### 3.5.1 Agent 接口全文

```ts
export interface Agent {
  /** The single identity shared with {@link session}. */
  readonly id: SessionId
  /** The provider route and model this agent's requests use. */
  readonly options: AgentOptions
  /** The live session this agent drives; its log is the durable source of truth. */
  readonly session: Session
  /** The agent-owned projection of durable pending work. */
  readonly inbox: Inbox
  /** The current lifecycle state, mirrored on every `agent/status` transition. */
  readonly status: AgentStatus          // 注释为本书自注：'idle' | 'running'
  /** Agent-scoped context; its contributions are agent-local, unwind on disposal, and reject registration afterward. */
  readonly ctx: Context

  cancel(cause: AgentCancelCause, options?: CancelOptions): void
  whenIdle(): Promise<void>
  runMaintenance<T>(task: (signal: AbortSignal) => Promise<T>): Promise<T>
  send(message: UserMessage, target: InboxTarget, wakeup: boolean): void
  followup(message: UserMessage): void
  steer(message: UserMessage): void
  inject(message: UserMessage): void
}
```

**方法语义矩阵**（这是整个运行时对外的最小面）：

| 方法 | 等价于 | 语义 |
| --- | --- | --- |
| `followup(m)` | `send(m, 'next-turn', true)` | 普通下一轮：消息成为自己那一轮的**唯一普通消息** |
| `steer(m)` | `send(m, 'next-step', true)` | **step 内转向**：运行中的驱动器在下一个 step 边界消费 |
| `inject(m)` | `send(m, 'next-step', false)` | **排入下一步但不唤醒**——运行期插入模型上下文（如 `agent/session-start` 时种种子） |
| `cancel(cause, {keepInbox})` | — | 默认清 inbox + abort 当前活动；keepInbox 保留排队与转向工作（活动仍 abort） |
| `runMaintenance(task)` | — | 占住 idle 相位跑非 turn 维护任务；正在 turn 时同步抛错 |
| `whenIdle()` | — | 跟随整个 agent 活动（含被释放的后续工作）到静止 |

### 3.5.2 AgentRegistry.create：发布前的世界装配

```ts
export interface CreateAgentOptions {
  readonly sessionId: SessionId
  readonly meta?: {
    readonly cwd?: string
    readonly parentSession?: SessionId
    readonly seedLength?: number
    readonly origin?: 'subagent'
    readonly delegationDepth?: number
    readonly agentPreset?: string
  }
  /** Initial replay/fork history. A fork supplies a balanced completed-turn prefix… */
  readonly seed?: readonly SessionEvent[]
  readonly agentOptions?: AgentOptions
  readonly signal?: AbortSignal
  /** Creation-time composition of the agent's scoped world… */
  readonly setup?: AgentSetup
}
```

**讲解**：`agents.create` 的链式语义很讲究——**setup 在发布前执行**："工厂在 mint 出 `agentCtx` 之后、插入/宣告 session 与 agent **之前** await setup，观察者永远看不到半配置的世界"。setup 可选返回 `AgentSetupCommit`：工厂在所有 setup await 落定后、注册表发布前调用其同步 `commit()`——**可变供给可以在发布的那一瞬间再校验一次**（比如权限清单在并发环境中可能已过时）。seed（fork 历史）讲究"必须从 seq 0 连续、只带无损 JSON、无未闭合的 turn/step 与悬空 tool call"——工厂先过 dsh-session 的 validator/snapshot 边界再发布。`withInitiator(agent, fn)` 用 `AsyncLocalStorage` 建立**进程级发起者追踪**——agent-loop 的 `executeToolCalls` 通过 `ctx.agents.requireInitiator()` 拿到发起 agent。

### 3.5.3 事件词汇：四种 mode 的扩展点

`runtime-types.ts` 里对 Cordis 的 `Events` 做模块扩充。事件按 mode 分四类：`emit`（广播，不等待）、`waterfall`（前序返回值是后序输入，可改写）、`serial`（严格顺序，可 veto/追加动作）、`parallel`（并行等待全部）。核心扩展点：

| 事件 | mode | 作用 |
| --- | --- | --- |
| `agent/created` / `agent/disposed` / `agent/status` / `agent/inbox/inserted·claimed·discarded` | emit | 生命周期与 inbox 事实广播（await 同步监听者可 veto 发布） |
| `agent/session-start` | emit | 会话生命周期开始（`startup` / `resume` / `clear` / `compact`） |
| `agent/pre-step` | waterfall | **拒绝**拟议 step 或**替换**进入它的消息 |
| `agent/request` | waterfall | 替换冻结的模型调用配置（首个请求用 agent options，之后用持久化 header 的提案） |
| `agent/request-error` | waterfall | 请求失败恢复：返回 `{kind:'retry'}` 自己接管，或 `next()` 委托默认（终局失败） |
| `agent/turn-stopping` | serial | 回合将关闭时的反向控制：监听者 `steer()` → 机器重读 inbox → 再开一步 |
| `agent/error` | emit | step/turn 错误通知（失败被规范化：LlmError 保留事实，否则 UNKNOWN） |

第 3.6.4~3.6.6 会看到这些扩展点如何被 agent-loop 逐个调用。

## 3.6 core/agent-loop —— ReactLoopAgent：真正的驱动器

代码路径：`packages/core/agent-loop/src/`（agent.ts 496 行 + tool-calls.ts 289 行 + runtime-context.ts 76 行）。**这是整个仓库最重要的一份实现。**

### 3.6.1 构造：scope、inbox、状态机初始化

```ts
export class ReactLoopAgent implements Agent {
  readonly inbox: Inbox
  private phase: Phase
  private activityDone: Promise<void> = Promise.resolve()
  readonly scope: Scope
  readonly ctx: Context
  /** Fused dispatcher, built once in the constructor so hot-path dispatches never allocate. */
  private readonly dispatch: AgentEventDispatch
  private requestHeaderLogged = false
  private readonly runtimeContext: RuntimeContextProjection

  constructor(
    private loopCtx: Context,
    public readonly id: SessionId,
    public readonly options: AgentOptions,
    public readonly session: Session,
  ) {
    this.dispatch = agentEvents(loopCtx, this)
    this.inbox = new Inbox(session, {
      inserted: (message) => { this.dispatch.emit('agent/inbox/inserted', { message }) },
      discarded: (message) => { this.dispatch.emit('agent/inbox/discarded', { message }) },
      claimed: (message, turn) => { this.dispatch.emit('agent/inbox/claimed', { message, turn }) },
    })
    const lastTurn = session.events.findLast(event => event.type === 'turn/start')?.data.turn ?? 0
    this.phase = { kind: 'idle', lastTurn }
    this.scope = createScope(loopCtx, this)
    this.ctx = this.scope.ctx.extend({ agent: this })
    this.runtimeContext = new RuntimeContextProjection(this.ctx, session)
  }
```

**讲解**：构造器一次性做四件事——① 建 **fused dispatcher**（闭包绑定 this，hot path 零分配）；② 建 **Inbox**（回调解发三个 inbox 事件）；③ 从日志 `findLast` 恢复 `lastTurn`（重放/恢复会话时不会重复 turn 号）；④ 建 **scope** 并把 `agent` 关联挂到上下文（`this.ctx`）。注意 `phase` 状态机与 `activityDone` 的搭配：整个 Agent 的并发模型就是一个**三相位状态机**。

<!--FIG agent-phases-->

```ts
type Phase =
  | { kind: 'idle'; lastTurn: number }
  | { kind: 'maintenance'; abort: AbortController; lastTurn: number; wakeRequested: boolean }
  | { kind: 'running'; abort: AbortController; turn: number; step: number; wakeRequested: boolean }
```

`status` getter 把 maintenance 映射为 `'idle'`——对外状态只有 idle↔running 两个观测值。每个 running/maintenance 相位持有**自己的 AbortController**：`cancel` 只 abort 当前相位；驱动器开下一轮前换新 controller（见 turn() 尾部），使上一轮打上的 latch 失效。

### 3.6.2 wakeDriver：唤醒语义与 latch

```ts
private wakeDriver(wakeAfterAbort = false): void {
  if (this.phase.kind !== 'idle') {
    // Maintenance and aborted drivers cannot deliver the wake: latch it for
    // replay at convergence. Live drivers claim queued work themselves;
    // disposal never latches, so teardown waits on no model turn.
    const reason = this.phase.abort.signal.reason as AgentCancelCause | undefined
    if (reason?.kind !== 'disposed' && (this.phase.kind === 'maintenance' || wakeAfterAbort)) {
      this.phase.wakeRequested = true
    }
    return
  }
  const driver = Promise.withResolvers<void>()
  this.activityDone = driver.promise
  this.setPhase({
    kind: 'running', abort: new AbortController(),
    turn: this.phase.lastTurn, step: 0, wakeRequested: false,
  })
  this.loopCtx.agents.withInitiator(this, () => this.kick()).then(driver.resolve, driver.reject)
}
```

**逐段讲解**：

1. **非 idle 时唤醒不能直接进入**：维护任务（maintenance）或已 abort 的活动无法交付唤醒，于是置 `wakeRequested = true`（**latch**），等收敛点（kick 的 finally 或 runMaintenance 的 finally）重放——"convergence 后仍想跑，就再 wake 一次"；
2. **disposal 从不 latch**（`reason?.kind !== 'disposed'`）：teardown 不等待任何模型回合——这是"关闭必须快"的纪律；
3. **`send()` 的防重入分类**：

```ts
send(message: UserMessage, target: InboxTarget, wakeup: boolean): void {
  // Waking input cannot join an aborted activity, so it starts the next turn.
  // Captured before the insertion so a reentrant cancel from a splice observer cannot reclassify it.
  const wakingAfterAbort = wakeup && this.phase.kind !== 'idle' && this.phase.abort.signal.aborted
  const resolvedTarget = wakingAfterAbort ? 'next-turn' : target
  this.inbox.splice(resolvedTarget, Infinity, 0, [message])
  if (wakeup) this.wakeDriver(wakingAfterAbort)
}
```

   `wakingAfterAbort` 在**插入 inbox 之前**捕获——即便插入时一个重入 cancel 顺便改了相位，分类也不会错位：被中止活动之后到达的唤醒输入必定开**下一个 turn**；
4. **idle 时唤醒无条件开 turn 边界**：即使消息随后被清掉，turn 边界依然打开（这是 cancel-convergence wake latch 的刻意行为）；只有 latched 重放才可能在队列不再持有该唤醒时被抑制。

`kick()` 是驱动器主线：

```ts
private async kick(): Promise<void> {
  try {
    while (await this.turn()) {}
  } catch (_error) {
    // Reported failures and cancellation are contained at the driver boundary.
  } finally {
    if (this.phase.kind === 'running') {
      const { turn, wakeRequested } = this.phase
      this.setPhase({ kind: 'idle', lastTurn: turn })
      if (wakeRequested && this.inbox.hasPending) this.wakeDriver()
    }
  }
}
```

`while (await this.turn())`：turn 返回 true 表示"还有 pending，开下一轮"。catch 把已报告的错误与取消都**contain 在驱动器边界**（错误已通过 `agent/error` 广播过，取消是预期路径）；finally 复位 idle 并**重放 latch**。

### 3.6.3 preStep：claim + 装配 + 决策

```ts
private async preStep(target: InboxTarget, position: { turn: number; step: number }): Promise<PreparedStep> {
  if (this.phase.kind !== 'running') throw new Error(`agent "${this.id}": pre-step outside running phase`)
  const signal = this.phase.abort.signal
  const claimed = this.inbox.claim(target, position.turn)
  const assembly = await this.loopCtx.systemPrompt.assemble(assembleContextFor(this, signal))
  signal.throwIfAborted()
  const sections = renderContextSections(assembly)
  const context = this.runtimeContext.project(joinContextSections(sections), sections)
  const decision = await this.dispatch.waterfall(
    'agent/pre-step', { messages: claimed, ...position, signal },
    (): Promise<PreStepDecision> => Promise.resolve<PreStepDecision>({
      kind: 'enter',
      messages: context === undefined ? claimed : [...claimed, context],
    }),
  )
  signal.throwIfAborted()
  return decision.kind === 'reject' ? decision : { ...decision, assembly }
}
```

**讲解**：每步先 `inbox.claim`（消息离开 inbox，`agent/inbox/claimed` 触发），再装配 system prompt（聚合 sections/contexts/tools），`RuntimeContextProjection.project` 把复用上下文拼接进当步，然后 `agent/pre-step` waterfall 决定：`enter`（带消息进入）或 `reject`。**waterfall 的默认实现就是把复用上下文追在 claimed 消息后面**——扩展点看到的 `messages` 已经包含注入的上下文，可以整体改写。每段异步之后 `signal.throwIfAborted()`——**取消检查穿插在每一步之间**，绝不带着已中止的信号继续装配。

### 3.6.4 turn()：回合驱动器（全文）

```ts
private async turn(): Promise<boolean> {
  if (this.phase.kind !== 'running') {
    this.throwError(new Error(`agent "${this.id}": turn without driver reservation`))
  }
  const phase = this.phase
  const { signal } = phase.abort
  signal.throwIfAborted()
  const turn = phase.turn + 1
  try {
    this.session.append('turn/start', { turn })
  } catch (error: unknown) {
    this.throwError(error)
  }
  phase.turn = turn
  let turnEnds: TurnEndReason | null = null
  let target: InboxTarget = 'next-turn'
  try {
    while (true) {
      signal.throwIfAborted()
      const step = phase.step + 1
      const decision = await this.preStep(target, { turn, step })
      if (decision.kind === 'reject') {
        turnEnds = { kind: 'blocked' }
        return false
      }
      if (turnEnds && decision.messages.length === 0) break
      // A removed waking message or an enter decision rewritten to empty
      // still owns the initial turn boundary, but it spends no model call.
      if (phase.step === 0 && decision.messages.length === 0) {
        turnEnds = { kind: 'completed' }
        return false
      }
      signal.throwIfAborted()
      this.session.append('step/start', { turn, step })
      phase.step = step
      try {
        for (const message of decision.messages) {
          this.session.append('user/message', message, { surfaceOp: 'append' })
        }
        // max-tokens is sticky: once any step hits the ceiling, later steps
        // that complete normally must not downgrade the turn outcome.
        const stepEnd = await this.step(decision.assembly)
        if (turnEnds === null || turnEnds.kind !== 'max-tokens') turnEnds = stepEnd
      } finally {
        this.session.append('step/end', { turn, step })
      }
      signal.throwIfAborted()
      if (turnEnds && this.inbox.nextStep.length === 0) {
        await this.dispatch.serial('agent/turn-stopping', { turn, signal })
        signal.throwIfAborted()
      }
      if (turnEnds && this.inbox.nextStep.length === 0) break
      target = 'next-step'
    }
  } catch (error: unknown) {
    if (signal.aborted) {
      turnEnds = { kind: 'aborted', reason: signal.reason as AgentCancelCause }
      throw error
    }
    // Every failure is structured: an `LlmError` keeps its facts, anything
    // else flattens to `errorChain` text under the `UNKNOWN` code.
    turnEnds = {
      kind: 'error',
      error: error instanceof LlmError
        ? error.failure
        : { message: errorChain(error), code: 'UNKNOWN' },
    }
    this.throwError(error)
  } finally {
    try {
      this.session.append('turn/end', { turn, reason: turnEnds! })
    } catch (error: unknown) {
      this.throwError(error)
    }
  }
  if (!this.inbox.hasPending) return false
  phase.abort = new AbortController()
  // A fresh controller makes a latch set on the old one stale: the live driver claims the queue itself.
  phase.wakeRequested = false
  phase.step = 0
  return true
}
```

**逐段讲解**（这是全仓库最重要的循环，值得逐行理解）：

| 代码段 | 语义 |
| --- | --- |
| `turn/start` 先于一切 | 回合边界先落日志。模型不可见这些事件（surface 折叠处理），但**审计、恢复、统计**全部依赖它们。 |
| 循环内先 preStep | 每步先 claim + 装配 + pre-step waterfall（3.6.3）。 |
| `reject` → `blocked` | pre-step 拒绝 = 回合以 `blocked` 结束，返回 false 结束驱动器（比如部署方在 `agent/pre-step` 里拦下了违规请求）。 |
| `turnEnds && messages.length === 0` | 已决定结束且无新消息 → 关闭回合。 |
| `step 0 无消息` → completed | 被清掉的唤醒消息仍拥有初始 turn 边界，但**不花费模型调用**。 |
| `user/message` 逐个 append | decision 的消息以 `surfaceOp: 'append'` 写日志——**模型可见历史由日志派生**，这里只负责记录。 |
| **max-tokens 粘性** | `if (turnEnds === null \|\| turnEnds.kind !== 'max-tokens') turnEnds = stepEnd`：一旦某 step 打到 max-tokens，后续正常完成的 step 也不能把回合结果**降级**（从 max-tokens 改回 completed）。 |
| `step/end` 在 finally | 失败、取消也要有 step/end——`step/start` 与 `step/end` 严格配对，这是统计（4.x session-stats）的权威依据。 |
| `agent/turn-stopping`（serial） | 回合关闭前的最后反向控制点：监听者 `steer()` → inbox 有新 pending → 条件不满足 → **再走一步**。"数据决定，监听器顺序改变不了结果"。 |
| catch 里的结构化 | LlmError 保留 facts；其他任何错误 flatten 成 `{message: errorChain(error), code:'UNKNOWN'}`（errorChain 递归拼出 cause 链）。 |
| finally 必写 turn/end | **任何出口**都有 turn/end——completed / error / aborted / blocked / max-tokens 都显式记录。 |
| 返回 true 前重置 | 开下一轮前换**新鲜 AbortController** + 清 wakeRequested + step 归零——**一个 turn 一个 abort 域**，上一轮打的 latch 作废（活驱动器自己 claim 队列）。 |

<!--FIG turn-flow-->

### 3.6.5 step()：单步执行（模型流式消费 + 工具调度）

```ts
private async step(assembly: PromptAssembly): Promise<StepEndReason | null> {
  if (this.phase.kind !== 'running') throw new Error(`agent "${this.id}": step outside running phase`)
  const { turn, step, abort: { signal } } = this.phase
  signal.throwIfAborted()
  const system = renderPrompt(assembly)

  while (true) {
    const { request, preparedCall } = await this.buildRequest(
      turn, step, assembly.tools, system, this.session.deriveMessages(), signal,
    )
    const assembler = new BlockAssembler()
    const chunkSeqs: number[] = []
    const stream = preparedCall?.stream(request) ?? this.loopCtx.llm.stream(request)
    signal.throwIfAborted()
    for await (const chunk of stream) {
      signal.throwIfAborted()
      chunkSeqs.push(this.session.append('assistant/chunk', { turn, step, chunk }).seq)
      assembler.push(chunk)
    }
    signal.throwIfAborted()
    const finish = assembler.finish
    if (finish.kind === 'error' || finish.kind === 'aborted') {
      const action = await this.dispatch.waterfall(
        'agent/request-error', {
          turn, step,
          provider: request.provider,
          failure: finish.failure,
          retryPolicy: preparedCall?.retryPolicy,
          signal,
        },
        () => Promise.resolve<RequestErrorAction>(undefined),
      )
      signal.throwIfAborted()
      if (action?.kind !== 'retry') {
        throw new LlmError(finish.failure.message, finish.failure.code, finish.failure)
      }
      continue   // retry the same step
    }

    const message = createAssistantMessage({
      content: assembler.blocks(),
      source: {
        provider: request.provider,
        model: request.model,
        ...assembler.replayState !== undefined ? { replayState: assembler.replayState } : {},
      },
    })
    this.session.append(
      'assistant/message',
      { turn, step, message, ...assembler.usage === undefined ? {} : { usage: assembler.usage } },
      { surfaceOp: 'append', sourceEventSeqs: chunkSeqs },
    )
    if (finish.kind === 'max-tokens') return { kind: 'max-tokens' }

    const toolCalls = message.content.filter(block => block.type === 'tool-call')
    if (toolCalls.length === 0) return { kind: 'completed' }
    const { concluded } = await executeToolCalls(
      this.loopCtx, turn, step, toolCalls, signal,
      context => this.inbox.splice('next-step', this.inbox.nextStep.length, 0, [context]),
    )
    return concluded ? { kind: 'completed' } : null
  }
}
```

**逐段讲解**：

| 代码段 | 语义 |
| --- | --- |
| `preparedCall?.stream(request) ?? this.loopCtx.llm.stream(request)` | **adapter 绑定优先**：buildRequest 已通过 `llm.prepareCall(config, signal)` 解析 exact-model defaults（可能给了锁定 adapter 的 prepared stream 与 retryPolicy）；没有则回落全局 llm 服务（middleware 层场景）。 |
| chunk 逐块入日志 | 每个 `assistant/chunk` 事件记录 seq（chunkSeqs 数组）。之后 `assistant/message` 用 `sourceEventSeqs` 关联来源——**surface 折叠与 token 计费可以精确知道一条消息由哪些 chunk 构成**（重放/快照/估价都用得上）。 |
| `BlockAssembler` | 把流式 chunk 重组成 block 数组（text 拼接、tool-call 聚合），并产出 finish（completed/max-tokens/error/aborted）、usage、replayState。 |
| request-error waterfall | 流失败先问扩展点：监听者返回 `{kind:'retry'}` 则 `continue` 重试同一 step（llm-retry 就是挂在这里的，见 4.x）；否则 `throw new LlmError(...)`——失败被结构化，绝不裸抛。 |
| 无 tool-call → completed | 模型给出普通文本答复，step 完成。 |
| `executeToolCalls(...)` | 调度这步的所有 tool-call（见 3.6.6）；`concluded`（某工具结果带 `concludesTurn`）→ completed；否则 `return null`——**step 不结束回合，循环再请求模型一次**（同一个 assistant turn 内继续）。 |
| `context => this.inbox.splice('next-step', …)` | 工具执行产生的 result context（spill 引用、观察到的文件状态等）被塞进下一步 inbox——这就是"工具结果作为下一步模型上下文"的通道。 |

### 3.6.6 buildRequest：冻结配置 + 请求头记账

```ts
private async buildRequest(turn, step, tools, system, boundaryMessages, signal) {
  const { session } = this
  // A loop instance starts from its declared route, restoring only an explicit
  // effort owned by that exact model. Later steps re-resolve marked defaults.
  const persistedHeader = session.requestHeader()
  const persistedConfig = persistedHeader?.config
  const route = { provider: this.options.provider ?? '', model: this.options.model ?? '' }
  const reasoningEffort = persistedConfig?.provider === route.provider
    && persistedConfig.model === route.model
    && persistedHeader?.adapterDefaults?.reasoningEffort !== true
    ? persistedConfig.reasoningEffort
    : undefined
  const maxTokens = this.options.maxTokens
  const seedConfig = deepFreeze(structuredClone(
    this.requestHeaderLogged
      ? requestProposal(persistedHeader!)
      : { ...route, ...reasoningEffort === undefined ? {} : { reasoningEffort },
          ...maxTokens === undefined ? {} : { maxTokens } },
  ))
  const proposedConfig = await this.dispatch.waterfall(
    'agent/request', { turn, step, signal }, () => Promise.resolve(seedConfig),
  )
  signal.throwIfAborted()
  if (!proposedConfig.provider || !proposedConfig.model) {
    throw new Error(`agent "${this.id}" has no provider/model: set AgentOptions.provider and AgentOptions.model or supply both via the agent/request waterfall`)
  }
  let config: LlmCallConfig
  let preparedCall: PreparedLlmCall | undefined
  try {
    preparedCall = await this.loopCtx.llm.prepareCall(proposedConfig, signal)
    config = preparedCall.config
  } catch (error: unknown) {
    // Middleware may serve an unregistered route; terminal dispatch still requires an adapter.
    if (!(error instanceof LlmError) || error.code !== 'NO_ADAPTER') throw error
    config = proposedConfig
  }
  signal.throwIfAborted()

  const header = canonicalHeader({
    config,
    ...preparedCall === undefined ? {} : { adapterDefaults: preparedCall.adapterDefaults },
    ...system ? { system } : {},
    ...tools.length > 0 ? { tools } : {},
  })
  const baseline = this.session.requestHeader()
  if (!this.requestHeaderLogged) {
    this.session.append('request/header', { header, reason: baseline === undefined ? 'initial' : 'resume' })
    this.requestHeaderLogged = true
  } else if (baseline === undefined || !headerEquals(baseline, header)) {
    this.session.append('request/header', { header, reason: 'change' })
  }
  // request/context 事件当 provider/model/contextWindow 变化时追加
  ...
  const request = markAgentLoopRequest(deepFreeze({
    ...header.config,
    messages: boundaryMessages,
    ...header.system !== undefined ? { system: header.system } : {},
    ...header.tools !== undefined ? { tools: header.tools } : {},
    sessionId: this.session.id,
    signal,
  }))
  return { request, ...preparedCall === undefined ? {} : { preparedCall } }
}
```

**讲解**：

- **first request 从声明路由出发**；之后从持久化 `request/header` 取提案（`requestProposal` 会剥离 adapter 标记过的字段——`adapterDefaults.reasoningEffort === true` 表示该值由 adapter 补丁，插件提案时不该带着它）；
- `agent/request` waterfall 是模型选路扩展点（UI 的 /model 切换、per-session 覆盖都挂这里）；
- `prepareCall` 把配置解析为**精确模型 defaults**；`NO_ADAPTER` 错误被宽容（middleware 可能服务未注册路由），其余错误照抛；
- **请求头记账**：首次 append `reason:'initial'|'resume'`，之后仅在 `headerEquals` 判定改变时 append `reason:'change'`——**日志里"这次请求用了什么配置"永远可查**；
- 最终 request 对象 deepFreeze + `markAgentLoopRequest`（打标记，让下游能识别这是 loop 发出的请求）。

### 3.6.7 executeToolCalls：工具调度器

代码路径：`packages/core/agent-loop/src/tool-calls.ts`（289 行）。

```ts
export async function executeToolCalls(
  ctx: Context, turn: number, step: number,
  toolCalls: ToolCallBlock[], signal: AbortSignal,
  acceptContext: (context: UserMessage) => void,
): Promise<{ concluded: boolean }> {
  const agent = ctx.agents.requireInitiator()
  const { session } = agent

  const planned: PlannedCall[] = toolCalls.map(block => ({
    block,
    exec: {
      callId: block.id,
      name: block.name,
      arguments: parseArguments(block.arguments),
      agent,
      signal,
    },
  }))

  let next = 0
  let concluded = false
  while (next < planned.length) {
    // Commit before classifying again so registry changes affect unstarted calls.
    const first = planned[next]!
    const mode = ctx.tools.executionMode(first.exec).kind
    const group = mode === 'parallel' ? planned.slice(next) : [first]
    const outcome = await runGroup(ctx, turn, step, group, mode, signal, acceptContext)
    next += outcome.consumed
    concluded ||= outcome.concluded
    if (outcome.aborted) {
      for (const call of planned.slice(next)) appendSkippedToolCall(session, turn, step, call.block)
      return { concluded }
    }
  }
  return { concluded }
}

/** Parse model arguments, preserving invalid JSON as text and mapping empty input to `{}`. */
function parseArguments(raw: string): unknown {
  try {
    return raw ? JSON.parse(raw) : {}
  } catch {
    return raw
  }
}
```

**讲解**：

- **每个调度窗口开始时重新分类**（`executionMode(first.exec)` 每次现算）——注册表在运行期可变，**未开始的调用按最新模式调度**（提交后再分类，registry 变化影响的是尚未开始的调用）；
- `parallel` 组 = 从当前位置到末尾一块打；`exclusive` = 孤身一个（**屏障**：其余调用等它完成）；
- **abort 时给未开始的调用写合成结果**（`appendSkippedToolCall`，`TOOL_ABORTED_BEFORE_DISPATCH`）——头注释明说：**replay 必须保持有效**，日志里每个 `tool/call` 都要有配对结果，重放才不会出现悬空调用；调度器内部故障则**不伪造结果**（宁可缺失）；
- 结果按**模型顺序**提交（Slot 保持顺序），尽管分派是并发重叠的——模型看到的 tool/result 顺序永远与调用顺序一致；
- `ctx.agents.requireInitiator()`：通过 AsyncLocalStorage 找回发起这次执行的 agent（从 Agent 上下文外调用时也能追溯）。

`runGroup` 内部：exclusive 等待当前池排空再进入；每调用 append `tool/call` → `tools/pre-execute` waterfall + guard → 执行 → append `tool/result`；abort 时排空已开始调用并提交结果、接受其 context 进批次。

### 3.6.8 runtime-context：复用上下文投影

`runtime-context.ts`（76 行）的 `RuntimeContextProjection`：把 system prompt sections + 复用上下文投影成 per-step 的模型上下文（处理 context 段的顺序与按 turn 去重）。preStep 里 `runtimeContext.project(joinContextSections(sections), sections)` 的输出就是注入下一个 step 的 `UserMessage`。

## 3.7 core/agent-default-model 与 core/agent-tool-presentation

两个小包职责清晰：

- `agent-default-model`（107 行）：提供默认模型设置服务 `AgentDefaultModelConfig`（extends Service，挂在 `ctx.agentDefaultModel`），`currentSelection()` 供各 entry point（headless/CLI/web）在创建 agent 前读取当前默认 provider/model；把 `{current, assembled}` 默认模型选择引用装进 agent 上下文的 `installModelSelection(ctx, ref)` 则定义于 `core/agent`（`model-selection.ts:39`）。
- `agent-tool-presentation`（72 行）：声明每个 agent 的工具呈现形态——`Config.mode = native / code / both` 决定"一个 agent 的工具按什么形态呈现"（Code Mode 原生 / 原生 / 两者兼备），消费 `tools` 的 mode 配置与 `codeRuntime.language`，是 3.4.4 Code Mode 的装配决策者。

## 3.8 core 串起来：一次完整 turn 的代码级时间线

1. `agents.create({…})`（bundle/headless 或 host 层）→ meta 校验 → mint scope → `setup` 装配 → 发布 `agent/created`；
2. `agent.followup(userMessage)` → `send(msg, 'next-turn', true)` → inbox.splice → `wakeDriver()` → `kick()`（`agents.withInitiator(this, …)`）；
3. `turn()`：append `turn/start` → `preStep()`（claim + assemble + 复用上下文 + pre-step waterfall）→ append `user/message`（surfaceOp append）→ append `step/start`；
4. `step()`：`buildRequest`（deriveMessages 派生态 `<system>` + 历史 → prepareCall 绑定 adapter → 必要时 append request/header/context）→ `stream` 消费 chunk 逐块 append `assistant/chunk` → BlockAssembler → append `assistant/message`（sourceEventSeqs）→ 无 tool-call 则 completed；
5. 有 tool-call → `executeToolCalls`：计划 → 分组（exclusive/parallel）→ 每调用 append `tool/call` → pre-execute waterfall + guard → 执行 → append `tool/result`；abort 写合成结果保 replay；结果 context 进下一个 step 的 inbox；
6. `concludesTurn` 或模型无 tool-call → 关闭 step（step/end 在 finally）→ 空 inbox → `agent/turn-stopping`（serial）→ break → append `turn/end`；
7. `kick()` finally 复位 idle（可能重放 latch）→ `whenIdle()` 在 `activityDone` 收敛后 resolve → `sessions.flush(session)` 并行落盘。

> **一句话**：Agent 是"把模型调用事件化"的状态机——每一点进展都落日志，每次决策都过扩展点，每个失败都结构化。