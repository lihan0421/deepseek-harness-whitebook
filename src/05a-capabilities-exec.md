# 5a. 能力层（一）：执行与进程域

> 本文是白皮书第 5 章《能力层》的深度解析 A 卷，覆盖「执行与进程域」：文件系统（fs×7）、Shell（shell×9）、子进程（subprocess×2）、终端（terminal×3）、代码运行（code-runtime×2）、Web（web×6）、LSP（lsp×3）、MCP 客户端（mcp-client）、沙箱（sandbox×4）与 E2B 远端运行（e2b×3）。
> 全篇遵循统一模式：**抽象接缝（seam，`ctx.xxx` 契约）→ 实现包 → 策略 / 工具包**，逐包给出「文件路径 → 真实代码段 → 讲解（做什么 / 为什么 / 边界 / 关联）」。所有代码摘录自仓库 `packages/` 源码，路径已标注。B 卷（协作与子智能体域）见 `05b-capabilities-collab.md`。

## 5a.1 文件系统域（fs）

### 5a.1.1 接缝抽象 `FileSystem`（`packages/fs/fs/src/index.ts`）

接缝是一个 Cordis `Service` 子类，挂在 `ctx.fs` 上，声明三类契约：**目标稳定性**（`resolve` 返回恒等 `FsTarget`，别名路径收敛到同一 `targetKey`）、**执行世界路径**（`processPath`/`fileUrl` 把目标映射回进程可见的绝对路径与 `file:` URI，因为宿主平台与执行平台可能不同）、**原子变更**（写与编辑在 provider 内部做 CAS 校验与重组）。最关键的机制是三个事件钩子——`fs/write-intent` 与 `fs/edit-intent` 是 `@mode waterfall` 的单槽决策点（第一个返回意图的监听者胜出，调 `next()` 则放行裸 provider 行为），`fs/observed` 是同步记录型钩子——它们把「观测状态」与「provider 原子执行」解耦：

```ts
  // packages/fs/fs/src/index.ts
  declare module '@deepseek-ai/cordis' {
    interface Events {
      'fs/write-intent'(target: FsTarget, actor: object | undefined,
        next: () => FsWriteIntent | undefined | Promise<FsWriteIntent | undefined>):
        Promise<FsWriteIntent | undefined>
      'fs/edit-intent'(target: FsTarget, actor: object | undefined,
        next: () => { version: FsVersion } | undefined | Promise<{ version: FsVersion } | undefined>):
        Promise<{ version: FsVersion } | undefined>
      'fs/observed'(target: FsTarget, observation: FsObservation, actor: object | undefined): void
    }
  }
```

```ts
  // packages/fs/fs/src/index.ts
  export abstract class FileSystem extends Service {
    constructor(ctx: Context) { super(ctx, 'fs') }
    get sandboxMode(): SandboxMode | undefined { return undefined }
    abstract resolve(path: string, opts?: { cwd?: string; signal?: AbortSignal }): Promise<FsTarget>
    abstract processPath(target: FsTarget): string
    abstract fileUrl(target: FsTarget): string
    abstract contains(parent: FsTarget, child: FsTarget): boolean
  }
```

讲解：`sandboxMode` 默认返回 `undefined`，是工具层「诚实打广告」的能力事实——只有沙箱后端（`fs-sandbox`）会覆盖它，工具层据此决定是否展示升级（escalation）字段；但会话级覆盖可能让生效模式更窄或更宽，所以严格升级判定仍按调用逐次检查，而不是编码在这个默认值里。`fs/observed` 强调同步记录者：抛错会失败整次工具调用，返回 Promise 也不被 await——观测必须是即时写入，不能拖到变更之后。这一接缝把「策略」挤出 provider：provider 只做原子执行，读窗与观测策略留给策略插件（见 5a.1.3）。

### 5a.1.2 本地实现 `LocalFileSystem`（`packages/fs/fs-local/src/index.ts`）

本地后端是 `FileSystem` 的直系实现，核心特色是**按 targetKey 串行化变更**：每个目标维护一条尾部 promise 链，把「读 → 守卫 → 写」窗口锁成不可交错，使并发写/编辑确定性地有序——只有一个赢家，其余看到新版本后以 stale 拒绝：

```ts
  // packages/fs/fs-local/src/index.ts
  export class LocalFileSystem extends FileSystem {
    static Config: z<Config> = z.object({
      cwd: z.string().default(process.cwd()),
      diffBasisMaxBytes: z.number().default(DEFAULT_DIFF_BASIS_MAX_BYTES),
    })
    /** Per-targetKey tail promise: serializes mutating ops so the read→guard→write
     * window can't interleave, making concurrent writes/edits deterministically
     * ordered (one wins, the rest see the new version and reject as stale). */
    private locks = new Map<string, Promise<unknown>>()
```

讲解：`cwd` 是可解析默认值而非包含边界——注释明确警告「不是 containment 边界」，更严的围栏要在后端或权限插件层做。`diffBasisMaxBytes` 限制 diff 基准的读取体积，防止把巨型文件全量读进上下文。locks 字段用 `Map` 而非 `WeakMap`（需要跨异步保持），每个目标一条链，粒度恰好是「一文件一锁」，不会把无关文件互相阻塞。

### 5a.1.3 观测策略 `fs-observation-policy`（`packages/fs/fs-observation-policy/src/index.ts`）

这是一个**事件-only 插件：不注册任何服务**。核心是一个 `ObservedStateGate`：外层 `WeakMap<owner, Map<targetKey, FsObservation>>`——owner 弱引用（会话被回收即释放状态），判别联合让「确认不存在」与「从未见过」语义分开。`read-before-edit` 版本守卫的全部逻辑都在 `editIntent`：

```ts
  // packages/fs/fs-observation-policy/src/index.ts
  editIntent(target: FsTarget, actor: object | undefined): { version: FsVersion } {
    const owner = this.owner(actor)
    const prior = owner ? this.get(owner, target.targetKey) : undefined
    if (!owner || prior === undefined) {
      throw new FsError(`edit requires reading "${target.displayPath}" first`, 'FS_NOT_OBSERVED')
    }
    if (prior.kind === 'absent') {
      throw new FsError(`cannot edit "${target.displayPath}": not found`, 'FS_NOT_FOUND')
    }
    return { version: prior.version }
  }
```

```ts
  // packages/fs/fs-observation-policy/src/index.ts
  writeIntent(target: FsTarget, actor: object | undefined): FsWriteIntent {
    const owner = this.owner(actor)
    const prior = owner ? this.get(owner, target.targetKey) : undefined
    return prior?.kind === 'present'
      ? { kind: 'replaceIfVersion', version: prior.version }
      : { kind: 'createIfAbsent' }
  }
```

讲解：编辑必须先读——未曾读过抛 `FS_NOT_OBSERVED`，确认过不存在抛 `FS_NOT_FOUND`，读过则拿观测到的版本做 CAS 基底返回给 provider 执行原子校验。写则是「见过 → 按版本替换；没见过/确认为缺失 → 仅在不存在时创建」，天然实现 no-clobber。owner 从事件 actor 派生（通常是 agent 会话）；无主调用（直接工具调用）可自由读但永远无法满足写/编辑前置。注释里还记录了 oxlint/tsc 分析器分歧的工程后果，足见这套代码对分析器一致性要求之高。不带此插件时工具保持裸 provider 的无条件变更行为——策略是可选加固，不是默认。

### 5a.1.4 沙箱围栏 `fs-sandbox`（`packages/fs/fs-sandbox/src/index.ts` 与 `containment.ts`）

沙箱后端在 provider 基类之外**唯一新增**的是每次调用的策略围栏 `checkedTarget`：围栏是 TRUSTED 代码对 MODEL 控制的路径做检查（见文件头注释），`danger-full-access` 直接放行，`read-only` 抛结构化 `FS_SANDBOX_DENIED`，`workspace-write` 则做**新鲜路径包容检查**——这正是防 TOCTOU 的关键：

```ts
  // packages/fs/fs-sandbox/src/index.ts
  private async checkedTarget(target: FsTarget, sandboxPolicy?: SandboxExecutionPolicy): Promise<FsTarget> {
    const policy = sandboxPolicy ?? this.ctx.sandboxPolicy.resolve()
    const { mode } = policy
    if (mode === 'danger-full-access') return target
    if (mode === 'read-only') {
      throw new FsError(`cannot write "${target.displayPath}": file access denied under read-only mode`, 'FS_SANDBOX_DENIED')
    }
    // workspace-write: containment on the FRESH canonical path (catches a
    // symlink ancestor swapped since the tool resolved this target), and the
    // mutation delegates with THIS fresh target — never the stale one.
    const fresh = await this.resolve(target.displayPath)
    let contained = false
    for (const root of writableRoots(policy)) {
      if (await isPathUnder(fresh.targetKey, root)) { contained = true; break }
    }
    if (!contained) {
      throw new FsError(`cannot write "${target.displayPath}": file access denied under workspace-write mode`, 'FS_SANDBOX_DENIED')
    }
    return fresh
  }
```

```ts
  // packages/fs/fs-sandbox/src/containment.ts
  function isLexicallyUnder(path: string, root: string, caseSensitive: boolean): boolean {
    const comparableTarget = comparablePath(path, caseSensitive)
    const comparableRoot = comparablePath(root, caseSensitive)
    if (comparableTarget === comparableRoot) return true
    const prefix = comparableRoot.endsWith(sep) ? comparableRoot : comparableRoot + sep
    return comparableTarget.startsWith(prefix)
  }
  // ...同文件: isPathUnder 还会在拼写不一致时走 fs 身份比较: sameIdentity = dev/ino 相等
```

讲解：工具在入口解析过一次 target，但解析与写入之间符号链接祖先可能被换掉——`checkedTarget` 用**当前**的 displayPath 重新 `resolve` 拿新鲜规范路径做包含检查，并要求变更委托用这个新鲜 target 而非旧引用，双重防 TOCTOU。包含判定 `isPathUnder` 先走词法快路径（规范拼写），失败再沿现存祖先链比较 `dev`/`ino` 文件系统身份，识别 Windows 长名/8.3 别名与大小写等价而不把包含弱化成文本近似。`writableRoots` 是策略解析结果（见 5a.9 沙箱域），升级重试则住在工具层（`tool-fs`）。

### 5a.1.5 模型工具 `tool-fs`（`packages/fs/tool-fs/src/*`）

四个工具 `read` / `read_image` / `write` / `edit` 注册在 `apply` 组合里，执行体对直接调用者保留防御性复检：

```ts
  // packages/fs/tool-fs/src/read.ts
  export function applyReadTool(ctx: Context, caps: ReadToolCaps): void {
    ctx.tools.register(defineTool({
      name: 'read',
      // ...
    }))
  }
  // read-image.ts 注册 name: 'read_image'；write.ts → 'write'；edit.ts → 'edit'
```

讲解：包注释自述：「Model-facing read, read_image, write, and edit tools over `ctx.fs`. This package owns schemas, validation…」。工具层不碰文件系统实现：schema 校验、沙箱能力通告（`ctx.fs.sandboxMode` → 决定升级字段是否出现）、escalation 配对（权限恳请 ⇔ 理由）都在这里。`applyReadImageTool` 通过 `ctx.inject(['attachments'])` 注入附件能力，只有提供图片附件服务时该工具才注册。

### 5a.1.6 ripgrep 检索 `tool-fs-search`（`packages/fs/tool-fs-search/src/*`）

`grep` 工具直接 spawn 打包的 `@vscode/ripgrep` 二进制（不依赖系统 rg），走 `ctx.subprocess.spawn()` 用固定 argv 模板执行，输出用 `rg --json` 逐行 JSON 解析，避免冒号切分歧义：

```ts
  // packages/fs/tool-fs-search/src/index.ts（模块 doc）
  // This single plugin registers both tools; the binary ships inside the npm
  // dependency, so no system `rg` … execute through `ctx.subprocess.spawn()`
  // with fixed ripgrep argv templates — …
```

```ts
  // packages/fs/tool-fs-search/src/grep.ts（模块 doc）
  // Execution spawns the packaged ripgrep binary (`@vscode/ripgrep`) directly
  // through the subprocess seam with a plain argv vector using a fixed
  // line-oriented `rg --json` command so file path, line number, and line text
  // parse without colon-splitting ambiguity — this module owns the model-facing
  // schema, argument validation, argv construction, `--json` record parsing,
  // per-line preview retention, match retention, grouping, and formatting;
  // process concerns stay behind `ctx.subprocess`.
```

讲解：进程关心全部留在子进程接缝后面，工具模块只做「schema → argv → 解析 → 展示」。`SEARCH_RAW_OUTPUT_OVERFLOW` 是原始 stdout 体积上限（防整库搜索结果撑爆上下文），配套 `GLOB_MAX_RESULTS`、`GLOB_VCS_EXCLUDES` 等 glob 侧护栏。另一个工具是目录/文件发现（glob），本地工作区探测是进程支持的 rg 工作流，所以同样从 `ctx.subprocess` 走。

### 5a.1.7 字符串替换编辑器 `tool-str-replace-editor`（`packages/fs/tool-str-replace-editor/src/index.ts`）

编辑工具先**全量枚举**旧串的所有出现位置与对应行号（供多选歧义处理），再取首个偏移执行原子替换；找不到字面匹配抛 `FS_EDIT_NOT_FOUND`：

```ts
  // packages/fs/tool-str-replace-editor/src/index.ts
  const offsets: number[] = []
  let offset = 0
  while (true) {
    const match = content.indexOf(search, offset)
    if (match < 0) return offsets
    offsets.push(match)
    offset = match + search.length
  }
```

```ts
  // packages/fs/tool-str-replace-editor/src/index.ts
  const offset = offsets[0]
  if (offset === undefined) {
    throw new FsError(
      `No replacement was performed, old_str \`${oldValue}\` did not appear verbatim in ${target.displayPath}.`,
      'FS_EDIT_NOT_FOUND',
    )
  }
```

讲解：`MutationPolicy` 构造时检查一致性——如果挂载的 fs 会限制（`ctx.fs.sandboxMode !== undefined`）而 `ctx.sandboxPolicy` 缺失，直接抛错拒绝启动（fail-loud），避免「沙箱后端 + 无策略」的静默越权组合。替换走 `editText` 原子路径，因此观测策略的 read-before-edit 守卫同样生效——这是编辑类工具与上文的策略层串联的典型例子。

## 5a.2 Shell 域（shell）

### 5a.2.1 接缝抽象 `ShellExecutor`（`packages/shell/shell/src/index.ts`）

`ctx.shell` 契约把「前台运行」与「后台进程」拆成 `run` 与 `start` 两个抽象方法，并强制实现包先 `resolve`（补齐默认、钳制上限）再执行——调用方不许把裸 request 递给 run/start：

```ts
  // packages/shell/shell/src/index.ts
  export abstract class ShellExecutor extends Service {
    constructor(ctx: Context) { super(ctx, 'shell') }

    get sandboxMode(): SandboxMode | undefined { return undefined }

    /** Apply implementation-owned defaults and caps to a request before execution. */
    abstract resolve(request: ShellExecRequest): ShellExecSpec

    /** Run a command in the foreground; resolves when it finishes. */
    abstract run(spec: ShellExecSpec): Promise<ShellRunResult>

    /** Start a background process and return its handle immediately. */
    abstract start(spec: ShellExecSpec): ShellProcess
  }
```

讲解：非零退出、超时杀、abort 杀都**解析为带描述性结果的返回值而非 reject**——工具层不需要 catch 来区分「命令失败」与「执行机故障」。后台进程的生死随 `ctx.subprocess` 释放而停止并 await，因此进程存活边界属于子进程接缝，executor 单独热重载不会泄漏孤儿进程。

### 5a.2.2 本地 bash `bash-local`（`packages/shell/bash-local/src/index.ts`）

实现就是 `bash -c <command>` 的受管执行：配置先过 `assertServiceableBashConfig`（timeoutMs/maxOutputBytes/maxSpillBytes/graceMs 等全部校验为正有限数，graceMs 还不许越过 `MAX_TIMER_DELAY_MS`），执行统一走 `runArgv` 以复用前台生命周期、环境、超时与取消语义：

```ts
  // packages/shell/bash-local/src/index.ts
  async run(spec: ShellExecSpec): Promise<ShellRunResult> {
    return this.runArgv(spec, ['bash', '-c', spec.command])
  }
```

讲解：`runArgv` 是给子类换壳的执行入口——「在执行边界替换公共命令的 shell argv」后仍享受同一套语义。限流（timeoutMs vs maxTimeoutMs 两级）与溢出（maxOutputBytes + maxSpillBytes 落盘）构成输出护栏，与 B 卷 `util/output-retention` 的预算机制一脉相承。

### 5a.2.3 沙箱 bash `bash-sandbox`（`packages/shell/bash-sandbox/src/index.ts`）

沙箱变体不做任何自身的隔离实现，而是通过策略解析后把 argv 交给 `ctx.sandbox.confine`：

```ts
  // packages/shell/bash-sandbox/src/index.ts
  private confine(command: string, policy: SandboxPolicy): ConfinedArgv {
    return this.ctx.sandbox.confine(['bash', '-c', command], policy)
  }
```

讲解：这是接缝链的典型一跳：`bash-sandbox → ctx.sandbox`（沙箱接缝，见 5a.2.8）→ 平台实现（bwrap/landlock/Windows ACL）。confine 返回「provider 的确切 argv 与 settle 分类事实」，执行仍走 executor 语义。工具层读 `sandboxMode` 决定是否展示升级字段，升级请求会带着 justification 重新解析策略。

### 5a.2.4 / 5a.2.5 PowerShell 对（`pwsh-local`、`pwsh-sandbox`）

PowerShell 侧是 bash 侧的刻意镜像——源码注释标注 `jscpd:ignore-start -- deliberate call-for-call mirror of dsh-bash-local`，即「逐调用镜像是有意的」，并链接了 Agent Note 说明双工具/双执行器为何不合并。启动形态为 `pwsh -NoLogo -NoProfile -NonInteractive -Command <command>`（受管、非交互、无 profile 污染）：

```ts
  // packages/shell/pwsh-local/src/index.ts（模块 doc）
  // …as `pwsh -NoLogo -NoProfile -NonInteractive -Command <command>` in a managed
```

讲解：`-NonInteractive` 防止 PowerShell 特有的交互提示挂死调用；`-NoProfile` 隔离用户 profile 的环境污染，保证可复现。pwsh-sandbox 与 bash-sandbox 同构：confine(argv) 包装后交给沙箱接缝；区别只在解析层（`resolve.ts` 里 Windows 参数引号规则与 bash 不同）。

### 5a.2.6 环境注册表 `shell-env`（`packages/shell/shell-env/src/index.ts`）

`ctx.shellEnv` 是**可信的、逐执行的 `DSH_*` 变量注册表**：每次模型 shell 调用都重建命名空间，清掉环境里残留的 `DSH_*`（只保留注册表声明的键，键名还须匹配 `^[A-Z][A-Z0-9_]*$` 之类的白名单后缀），再按 contributor 声明填充：

```ts
  // packages/shell/shell-env/src/index.ts
  const DSH_SHELL_KEY = `${DSH_ENV_PREFIX}SHELL` as const
  const DSH_SESSION_ID_KEY = `${DSH_ENV_PREFIX}SESSION_ID` as const
  const DSH_SESSION_JSONL_KEY = `${DSH_ENV_PREFIX}SESSION_JSONL` as const
  // ...
  [DSH_SESSION_ID_KEY] = execution.agent.session.header.id
```

讲解：这些变量是「受信、逐执行」的——会话 id、session JSONL 路径（给子进程持久化跨会话读）、`DSH_HOME`（来自 `dsh-home-paths` 的 `DSH_HOME_ENV`，默认 `~/.dsh`）。模型脚本可读它们以获得与自己会话绑定的持久化位置，但写不进去：命名空间每次重建，环境注入点是工具层，模型没有修改入口。这防的是「模型脚本把假 `DSH_SESSION_ID` 传给子进程冒充会话」一类欺骗。

### 5a.2.7 模型工具 `tool-bash` / `tool-bash-persistent` / `tool-pwsh`

`tool-bash` 是前台 bash 工具，两个关键设计。其一，**背景任务**：`run_in_background`（默认 true）把长命令变成作业——调用立即返回 job id，用 `job_output` / `job_kill` 读写，且背景进程通过 `ctx.jobs` 注册，享用作业取消传播：

```ts
  // packages/shell/tool-bash/src/background.ts（模块 doc 摘）
  // register process handles with `ctx.jobs`; their work uses job cancellation …
```

其二，**沙箱升级**：工具描述动态生成——存在可升级模式时才写升级引导文案，且严格限定「不得投机升级：升级必须扎根于真实拒绝——通常是本条命令刚撞上的那一发；被驳回的升级对该命令是终局，停止并解释，不得绕行」：

```ts
  // packages/shell/tool-bash/src/index.ts
  + 'succeed, escalate immediately in the same turn — the one sanctioned exception to a denial: retry '
  + '… Never escalate speculatively: ground the request in a real denial — normally the one this command '
  + 'just hit; escalating up front is fine only when this session already denied the same access. '
  + 'A rejected escalation is final for that command — stop and explain, never work around it …'
```

`tool-bash-persistent` 则建立在终端接缝（见 5a.4）的 owner-scoped PTY 之上：`DELAY` 语义、滚动缓存分页（`SCROLLBACK_PAGE_LINES = 1_000` 行仅够定位刚发出的完成标记，完整 scrollback 仅在命令定居或需部分输出时组装）、`POLL_INTERVAL_MS = 25`、越界丢头/截尾的占位消息，以及会话级提示「当前 shell 被重置过」。`tool-pwsh`（`name: 'pwsh'`）是同一模板的 PowerShell 面。

## 5a.3 子进程域（subprocess）

### 5a.3.1 接缝抽象 `SubprocessRuntime`（`packages/subprocess/subprocess/src/index.ts`）

```ts
  // packages/subprocess/subprocess/src/index.ts
  export abstract class SubprocessRuntime extends Service {
    abstract resolveExecutable(…): …
    abstract spawn(spec: SubprocessSpawnSpec): SubprocessHandle
    abstract spawnTerminal(spec: SubprocessTerminalSpawnSpec): Promise<SubprocessTerminalHandle>
  }
```

讲解：子进程是几乎一切执行域的「原子级」接缝——shell、ripgrep、LSP、远端运行时都建立在它上面。`resolveExecutable` 把命令解析成可执行文件（含 PATH/扩展名逻辑），`spawn` 给普通进程，`spawnTerminal` 给 PTY 形态。

### 5a.3.2 本地实现 `subprocess-local`（`packages/subprocess/subprocess-local/src/index.ts`）

```ts
  // packages/subprocess/subprocess-local/src/index.ts
  export class LocalSubprocessRuntime extends SubprocessRuntime { … }
  // 含路径歧义保护：命令带 '/' 或 Windows '\\' 视为路径而非 PATH 查找
  const extensions = process.platform === 'win32' && extname(command) === ''
```

讲解：本地实现处理平台差异（Windows 上无扩展名命令要逐一尝试 `PATHEXT` 扩展名）与路径/命令歧义（含分隔符视为路径）。`spawn` 返回 `SubprocessHandle`——跨接缝统一取消、退出与环境清理的生命周期句柄。

## 5a.4 终端域（terminal）

### 5a.4.1 接缝 `terminal`（`packages/terminal/terminal/src/index.ts`）

`ctx.terminals` 是**owner-scoped 持久 PTY 注册表**：后端（如 terminal-bash）own 终端机制，服务 own id 铸造、发布、授权与清理等待。id 是不透明、registry 铸造的 `TerminalSessionId`，每个会话绑定一个 `Agent` owner；所有清理按 owner 聚合（`ownerCleanups: Map<Agent, …>`），`closing`/`settled` promise 暴露进行中的关闭与已定的结局。任何对他人会话的访问都必须以 owner 授权为前提——**身份与授权在注册表层，不在 PTY 层**。

### 5a.4.2 后端 `terminal-bash` 与**沙箱模式变更栅栏**（`packages/terminal/terminal-bash/src/index.ts`）

后端把 bash PTY 架在 `ctx.subprocess.spawnTerminal` 上。它最重要的创新是**模式变更栅栏**：持久会话开着时禁止会话把沙箱模式改宽——否则已逃逸到沙箱外的常驻 shell 会继续以旧（宽）权限执行。栅栏挂在 `internal/dispatch` 的全局监听上，按 owner 用 WeakMap 记忆：

```ts
  // packages/terminal/terminal-bash/src/index.ts
  const sandboxModeFences = new WeakMap<Agent, SandboxModeFenceState>()
  owner.ctx.on('internal/dispatch', (_mode, eventName, args) => {
    if (eventName !== 'session/event') return
    const [session, event] = args as [Session, SessionEvent]
    if (session !== owner.session || event.type !== 'sandbox/mode') return
    const currentMode = effectiveSandboxMode(session.events) ?? state.sandboxPolicy.defaultMode
    if (event.data.mode === currentMode || !state.pty.hasOwnerActivity(owner)) return
    throw new Error(
      `cannot change sandbox mode from "${currentMode}" to "${event.data.mode}" while persistent terminal sessions are open or being created; wait for creation to settle and close them first`,
    )
  }, { global: true })
```

讲解：`effectiveSandboxMode` 从会话事件日志折出当前生效模式（fold），与请求的新模式比对；owner 还有活动会话（`hasOwnerActivity`，含「正在创建」）时变更被拒。模式只许收窄或先关终端——这是把「安全状态」与「可持久对象状态」耦合检查的教科书案例：持久 shell 一旦逃逸，权限变更必须与其生命周期协商。

### 5a.4.3 工具 `tool-terminal`（`packages/terminal/tool-terminal/src/index.ts`）

「六个模型面持久终端工具。Owner 身份来自确切……」，即一组按 owner 隔离的 PTY 工具；`TerminalSessionId` 直接复用于工具参数的 id 类型，保证模型拿到的 id 就是注册表铸造的不透明 id，无法猜测他人会话。

## 5a.5 代码运行域（code-runtime）

### 5a.5.1 接缝 `CodeRuntime`（`packages/code-runtime/code-runtime/src/index.ts`）

```ts
  // packages/code-runtime/code-runtime/src/index.ts
  export abstract class CodeRuntime extends Service {
    abstract readonly language: string
    abstract readonly isolation: string
    abstract run(request: CodeRunRequest): Promise<CodeRunResult>
  }
```

讲解：`language`/`isolation` 是模型可见的能力事实（决定工具描述与提示词），`run` 返回结构化结果。这个接缝让「在 worker 线程跑 JS」与「在 E2B 沙箱跑 Python」对工具层呈现同一形状。

### 5a.5.2 worker-thread 实现与 **eventLoopUtilization 预算**（`packages/code-runtime/code-runtime-worker-thread/src/index.ts`）

worker 实现用 `worker.performance.eventLoopUtilization()` 计量**忙时预算**——按实测事件循环活跃时间计费，而不是墙钟：

```ts
  // packages/code-runtime/code-runtime-worker-thread/src/index.ts
  // Busy-time budget in milliseconds: the run fails with kind `'timeout'`
  // once the worker's MEASURED event-loop active time
  // (`worker.performance.eventLoopUtilization()`) exceeds this. Metering
  // measured busy time — not wall time, not host-side pending-call
  // bookkeeping — is what makes the budget both fair (a program awaiting a
  // slow tool accrues nothing) and ungameable (a hot loop accrues whether
  // or not a decoy dispatch is in flight).
  computeMs?: number
```

```ts
  // packages/code-runtime/code-runtime-worker-thread/src/index.ts
  const ELU_POLL_INTERVAL_MS = 25   // 采样节奏，预算过期粒度即一个间隔
```

讲解：`computeMs` 见的是「程序真正吃 CPU 的时间」：await 慢工具不积欠，热循环无论如何伪装都不逃费。墙钟上限 `maxWallMs` 是补充背板（防「await 一个没人会 resolve 的 promise」），且被钳在 Node `setTimeout` 上限 `2_147_483_647` ms 内——加载时拒绝超长值，因为 `setTimeout` 会把它们静默钳成 1ms。执行跑在可逃逸的 vm 上下文 + 独立 worker 里：隔离是「防止阻塞宿主、可强制终止」级别的 containment，注释明说它不是安全边界。

## 5a.6 Web 域（web）

### 5a.6.1 接缝 `web` 与 provider 注册表（`packages/web/web/src/index.ts`）

`ctx.web` 是双注册表 + 执行时分派：搜索与抓取各有独立 provider 表，id 冲突即抛 `WEB_DUPLICATE_PROVIDER`；执行时「显式配置的 provider 必须存在且可用；若无配置，恰好一个可用 provider 时自动选中」——选择永不依赖歧义：

```ts
  // packages/web/web/src/index.ts
  registerFetchProvider(provider: WebFetchProvider): () => void {
    return this.registerProvider(this.fetchProviders, provider)
  }
  private registerProvider<P extends { readonly id: string }>(store: Map<string, P>, provider: P): () => void {
    if (store.has(provider.id)) {
      throw new WebError(`a web provider with id "${provider.id}" is already registered`, 'WEB_DUPLICATE_PROVIDER')
    }
    const dispose = this.ctx.effect(function* () {
      store.set(provider.id, provider)
      yield () => store.delete(provider.id)
    }, 'web.registerProvider()')
```

讲解：注册返回 disposer，随调用 fiber 的 effect 作用域回收——热重载/插件卸载即自动注销。`searchProvider`/`fetchProvider` 配置项钉选 provider id，环境变量等运维覆盖在配置层处理。这个「注册表 + 自动单候选」的模式与 subagent 注册表（B 卷）完全同构。

### 5a.6.2 抓取实现 `web-fetch-http`（`packages/web/web-fetch-http/src/*`）

```ts
  // packages/web/web-fetch-http/src/provider.ts（模块 doc）
  // Safe HTTP(S) retrieval for `ctx.web`: validates URLs, follows only same-origin redirects,
  // enforces time and size limits, classifies and decodes text, and leaves presentation to
  // `@deepseek-ai/dsh-tool-web`. Requests carry no browser cookies or ambient credentials.
  //
  // Private-network and SSRF protection is not implemented; do not enable this provider where
  // it can reach sensitive internal targets.
```

讲解：这是全书中少见的「把危险写进文档头」的包——同源重定向、时间/体积上限、内容分类与字符集解码都在 policy.ts；而 SSRF 防护**明说未实现**，部署方自负风险。请求不带浏览器 cookie 与环境凭据，是最小权限抓取。超时统一由 `dsh-timeout` 的 `deadline`/`timeoutOf` 表达。

### 5a.6.3 / 5a.6.4 / 5a.6.5 搜索 provider（`web-search-deepseek` / `web-search-exa` / `web-search-perplexity`）

```ts
  // packages/web/web-search-deepseek/src/provider.ts
  // provider does NOT reuse `$DEEPSEEK_BASE_URL` — only the API key is shared.
  export const DEEPSEEK_DEFAULT_BASE_URL = 'https://api.deepseek.com/anthropic/v1'
```

讲解：三个 provider 都是同一 `WebSearchProvider` 契约的实现，注册名分别为 `deepseek` / `exa` / `perplexity`。DeepSeek 搜索复用 `$DEEPSEEK_API_KEY` 但**故意不复用** `$DEEPSEEK_BASE_URL`（base URL 是给对话 API 的，搜索端点与其分离，防止运维覆盖意外把搜索也指走）。每个 provider 自带掉线/限流的结构化错误并映射回 `WebError` 码，使工具层呈现统一错误面。

### 5a.6.6 工具 `tool-web`（`packages/web/tool-web/src/*`）

```ts
  // packages/web/tool-web/src/index.ts（模块 doc）
  // …an enabled tool remains visible when its provider is unavailable
  // and fails with a structured error at execution time.
```

讲解：`web_search` / `web_fetch` 的注册由 enablement 控制，但**启用后工具常驻可见**——provider 掉线时执行期才抛结构化错误，模型看到的工具面不随 provider 健康度抖动。**回落**语义在 fetch 侧：`fetch.ts` 组装「主 provider 失败 → 备用路由」，而工具层完全不认识具体 provider，只认 `ctx.web` 的解析结果；展示层（turndown HTML→Markdown、`WEB_SEARCH_MAX_RESULTS` 上限）由工具层独占。判据同上：工具层永远不 import 具体 provider 包。

## 5a.7 语言服务器域（lsp）

### 5a.7.1 接缝 `Lsp`（`packages/lsp/lsp/src/index.ts`）

```ts
  // packages/lsp/lsp/src/index.ts
  export class Lsp extends Service implements LspService {
    private readonly providerIds = new Set<LspProviderId>()
    private readonly routes = new Map<string, Route>()
    registerProvider(provider: LspProvider): () => void {
      // Validate and conflict-check everything BEFORE any mutation: an invalid or conflicting
      // registration must publish nothing (fail-loud, all-or-nothing).
      if (this.providerIds.has(id)) {
        throw new LspError(`an LSP provider with id "${id}" is already registered`, 'LSP_CONFLICT')
      }
```

讲解：provider 按 id 注册，路由（route）把「语言 × 能力」映射到具体 provider；注册先全量校验再发布，任何冲突都零副作用（fail-loud, all-or-nothing）。注意 `routes` 预组对：每个 route 总有活 provider，执行不再二选一。

### 5a.7.2 / 5a.7.3 `lsp-stdio` 与 `tool-lsp`

`lsp-stdio` 是 stdio 传输实现：`framing.ts`（LSP 头 + Content-Length 帧）、`connection.ts`（请求/响应/通知走向）、`protocol.ts`（JSON-RPC ↔ LSP 消息翻译）、`translate.ts`（诊断/补全 ↔ 内部模型）。`tool-lsp` 注册 `name: 'lsp'` 工具，并把提示词段注册进 `ctx.systemPrompt.section`（`order: 112`）——工具与提示词共享一个注册源，避免散落。诊断结果经编辑链反馈到 fs 工具，形成「改 → 查 → 修」闭环。

## 5a.8 MCP 客户端（mcp-client）

### 5a.8.1 命名规则 `mcp__<server>__<tool>` 与 SHA-256 标识（`packages/mcp/mcp-client/src/tools.ts`）

远端工具映射成本地函数名 `mcp__<serverName>__<rawName>`。当替换/规范化改变了原名（MCP 工具名可能含点、斜杠等超出 `[A-Za-z0-9_-]` 的字符）时，追加原名与服务器名的 **SHA-256 哈希的 12 个 hex 字符**，保证重名折中后仍可恢复唯一性：

```ts
  // packages/mcp/mcp-client/src/tools.ts
  const joined = `mcp__${serverName}__${rawName}`
  // ...
  const hash = createHash('sha256').update(`${serverName}\0${rawName}`).digest('hex').slice(0, HASH_LENGTH)
  return `${normalized.slice(0, MAX_PUBLIC_NAME_LENGTH - HASH_LENGTH - 1)}_${hash}`
```

讲解：哈希输入用 `\0` 分隔服务器名与原始工具名，杜绝 `("a","b")` 与 `("a\0b","")` 这类拼接碰撞。`MAX_PUBLIC_NAME_LENGTH` 截断保证名字不突破函数名校验上限。前缀保留 `mcp__<serverName>__` 命名空间不变，冲突检测把「同命名空间下的工具名冲突」判为外来名敌对（见 tools.ts 184 行附近注释）而非可静默覆盖。

### 5a.8.2 全量回滚重同步（`packages/mcp/mcp-client/src/index.ts`、`invariant.ts`）

```ts
  // packages/mcp/mcp-client/src/invariant.ts
  // …exposes no independent server-to-tool snapshot after an asynchronous resync.
```

讲解：MCP 服务器能力是异步发现的，但工具注册表必须是同步一致的状态。不变式是：**不存在「服务器到工具快照」的独立中间态**——重同步（工具列表变化）期间要么旧集完整、要么新集完整，绝不给「读到一半」的视图；失败则全量回滚到重同步前集合，与 Cordis 工具注册的原子替换语义对齐。这保护了并行工具调用的执行体不被动态改名抽走地毯。

## 5a.9 沙箱域（sandbox）

### 5a.9.1 接缝 `SandboxProvider` 与词汇表（`packages/sandbox/sandbox/src/index.ts`）

```ts
  // packages/sandbox/sandbox/src/index.ts
  export abstract class SandboxProvider extends Service {
    abstract confine(argv: readonly string[], policy: SandboxPolicy): ConfinedArgv
  }
```

讲解：接缝词汇表极小但精确——`SandboxMode`（`read-only` / `workspace-write` / `danger-full-access`）、`SandboxPolicy`（mode + 工作区根 + 会话 id）、`ConfinedArgv`（provider 的确切 argv 与 settle 分类事实）。`invariant.ts`/`roots.ts`/`escalation.ts` 分别给出模式不变量、可写根推导、升级裁决。confine 是纯函数式转换：不做执行，只产出要 spawn 的 argv，因此 bash/fetch/LSP 都可以共享同一策略对象。

### 5a.9.2 本地平台实现 `sandbox-local`（`packages/sandbox/sandbox-local/src/profiles.ts`）

```ts
  // packages/sandbox/sandbox-local/src/profiles.ts
  import { grantArgs as landlockGrantArgs } from '@deepseek-ai/node-addon-landlock-run'
  export function bwrapProfileArgs(policy: SandboxPolicy): string[] { … }
  export function landlockProfileArgs(policy: SandboxPolicy): string[] {
    // …
    return landlockGrantArgs({ readOnly: ['/'], readWrite })
  }
```

讲解：一套文件效应策略被翻译成三种平台形态——Linux 上 bwrap（mount 命名空间）或 landlock（内核 LSM，`readOnly: ['/']` + 白名单可写集合）、macOS sandbox-exec + SBPL profile。`profiles.ts` 是「策略 → 平台 argv」的单一翻译点，`index.ts` 按平台选中 profile；`invariant.ts` 校验策略与平台组合是否可能。注意 landlock 的默认白名单方向与 bwrap 相反（可写集合显式、其余只读），翻译层统一这层差异。

### 5a.9.3 策略解析 `sandbox-policy` 的**三级优先级**（`packages/sandbox/sandbox-policy/src/index.ts`）

<!--FIG sandbox-policy-->

策略服务在每次能力调用前解析完整策略：**显式批准的覆盖 > 会话最后一次 `sandbox/mode` 事件（折叠自事件日志）> 部署默认**；工作区根取会话 cwd，无会话时回落配置根：

```ts
  // packages/sandbox/sandbox-policy/src/index.ts
  resolve(request: SandboxPolicyRequest = {}): SandboxExecutionPolicy {
    const { session } = request
    return {
      mode: request.mode ?? (session === undefined ? undefined : this.overrideOf(session)) ?? this.defaultMode,
      workspaceRoot: resolveWorkspaceRoot(session?.header.cwd ?? this.workspaceRoot),
      ...session === undefined ? {} : { sessionId: session.id },
    }
  }
  overrideOf(session: Session): SandboxMode | undefined {
    return effectiveSandboxMode(session.events)
  }
```

讲解：会话模式**不存字段而是从事件日志折叠**（`effectiveSandboxMode`），这让 replay 能重建同一模式与根，且系统提示词里渲染的策略上下文（`renderPolicyContext`）与执行期解析同源——提示告诉模型的模式，就是围栏执行的模式。`read-only` 是 fail-safe 默认（模块 doc：『a `mode: 'read-only'` is the fail-safe default』）。每次调用都重新 resolve，升级（approval override）天然按调用生效，无需缓存失效。

### 5a.9.4 Windows ACL 实现 `sandbox-windows-acl`（`packages/sandbox/sandbox-windows-acl/src/token.ts` 等）

Windows 侧不用容器，而是 **`CreateRestrictedToken` + restricting-SID 白名单**：以 `WRITE_RESTRICTED` 方式创建受限令牌，并把 capability-SID 白名单作为拒绝集，把进程按令牌跑起来：

```ts
  // packages/sandbox/sandbox-windows-acl/src/token.ts
  // …logon SID, build the well-known SIDs, and call CreateRestrictedToken with
  // the POC's restricting-SID allowlist. Every API call is checked; any failure …
```

讲解：`findLogonSid` 从令牌组里定位登录会话 SID（`S-1-5-5-x-y`，属性位判别）并 `CopySid`；`CreateRestrictedToken prerequisite failed` 表示找不到 logon SID 时拒绝降级为「不限制」。实现走 `ffi.ts`/`win32-abi.ts` 直接调用 Win32（束腰的 ABI 布局），`workspace-sid.ts` 把工作区根映射为可写 SID、`grant.ts`/`acl.ts` 改写 ACL、`path-boundary.ts` 做路径边界（含 8.3/大小写等价，与 fs-sandbox 同一思路）、`runner.ts`/`spawn.ts` 负责受限令牌托起进程。每步 API 调用都检查返回值——Win32 出错即抛结构化错误，绝不静默放行。

## 5a.10 远端执行域（e2b）

### 5a.10.1 沙箱服务 `e2b`（`packages/e2b/e2b/src/index.ts`）

```ts
  // packages/e2b/e2b/src/index.ts
  export { … } from 'e2b'   // 复用官方 SDK 的类型: CommandHandle / CommandResult / EntryInfo
  export function quoteE2BShellArg(value: string): string { … }
```

讲解：E2B 是外包沙箱（云端容器），接缝面复用官方 SDK 类型，`quoteE2BShellArg` 提供与本地 shell 一致的参数转义——远端也一样要有转义，不能因为「在容器里」就放松注入防护。

### 5a.10.2 / 5a.10.3 `fs-e2b` 与 `subprocess-e2b`

`fs-e2b` 把 `FileSystem` 接缝实现到沙箱容器内的文件系统（`resolve`/`processPath`/`fileUrl` 全部映射到 E2B 会话的路径世界）；`subprocess-e2b` 把 `SubprocessRuntime` 实现到容器（`remote.ts` 的 `asError`/`signalOpts`/`commandOpts`/`delay` 把本地句柄语义翻译成远端调用）。于是上层工具完全无感：同一个 `tool-fs`、`tool-bash` 描述，换一个后端就是全远端执行——接缝设计的最终收益在这里兑现。