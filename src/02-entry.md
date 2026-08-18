> 本章把"一个 dsh 进程是怎么活起来的"完整走一遍：从 shell 里敲下 `dsh` 开始，到插件树挂载、信号接管、热重载就绪。所有路径都以 `apps/cli` 为入口，但 Web 与 Headless 外表共享同一条管线。

## 2.0 先看全景：一次启动的六个阶段

<!--FIG boot-sequence-->

对照上图，六阶段的代码落点分别是：

| 阶段 | 代码位置 | 产物 |
| --- | --- | --- |
| 1. 参数解析 | `apps/cli/src/args.ts` → `parseDshArgs` | Invocation（mode/profile/patches/args） |
| 2. 环境分层 | `boot/app-boot` → `loadLayeredEnv('dsh')` | LaunchEnvironmentSnapshot |
| 3. profile 解析 | `apps/cli/src/profile-boot.ts` → `prepareProfile` | Profile + 空根 cordis.yml |
| 4. 补丁合成 | `composeProfile` | PatchOptions[] 序列 + rows 索引 |
| 5. 树挂载 | `boot()` → Cordis Loader | 活的 Context（ctx） |
| 6. 存活期 | `runProfile` 尾部 | 信号接管 + fail-loud + 配置 HMR |

## 2.1 bin.ts：命令入口（全文走查）

代码路径：`apps/cli/src/bin.ts`（53 行）

```ts
#!/usr/bin/env node
/**
 * dsh — command-line entry. Dynamic imports per mode keep unrelated modes out
 * of each dispatch path; the adapter prints and exits for
 * `--help`/`--version`/a parse error, so only a valid mode reaches the switch.
 * @module @deepseek-ai/dsh/bin
 */

import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { loadLayeredEnv } from '@deepseek-ai/dsh-app-boot'
import { parseDshArgs } from './args.ts'

// Both the source tree (apps/cli/src) and the bundled bin (apps/cli/lib) sit
// one directory under apps/cli, so the checked-in manifest resolves with the
// same relative hop from either artifact.
function readVersion(): string {
  const manifest = JSON.parse(
    readFileSync(fileURLToPath(new URL('../package.json', import.meta.url)), 'utf8'),
  ) as { version?: unknown }
  return typeof manifest.version === 'string' ? manifest.version : '0.0.0'
}

const invocation = parseDshArgs(process.argv.slice(2), readVersion())

switch (invocation.mode) {
  case 'profile': {
    const { runProfile } = await import('./profile-boot.ts')
    await runProfile({
      environment: loadLayeredEnv('dsh'),
      profile: invocation.profile,
      patchFiles: invocation.patches,
      args: invocation.args,
    })
    break
  }
  case 'plugin': {
    const { runPlugin } = await import('./plugin.ts')
    process.exit(runPlugin(invocation.profile, invocation.args))
    break
  }
  case 'dump-config': {
    const { runDumpConfig } = await import('./dump-config.ts')
    runDumpConfig(invocation.profile, invocation.defaultOnly, invocation.patches)
    break
  }
  default:
    invocation satisfies never
    throw new Error(`dsh: unhandled invocation mode ${JSON.stringify(invocation)}`)
}
```

**逐段讲解**：

1. **`readVersion()` 的双形态定位**：`import.meta.url` 在源码形态下是 `apps/cli/src/`、打包形态下是 `apps/cli/lib/`，两者到 `apps/cli/package.json` 都是**恰好一跳**（`../package.json`）。同一份代码不需要为"dev vs 发布"写两个版本读取路径——这是打包设计的一个细节红利。

2. **动态 import 是"模式分诊"**：三种 mode 各自 `await import(...)` 对应模块，不相干的代码不进内存也不进执行路径。`--help`/`--version`/参数错误由 arg parser 直接打印并退出，因此 switch 里不会出现无效 mode——`default` 分支的 `invocation satisfies never` 是类型层面的穷尽检查（TS 4.9+ 的 satisfies），配合运行时 throw 形成双保险。

3. **`loadLayeredEnv('dsh')` 在解析后立刻执行**：环境快照在**任何插件挂载前**就已冻结，之后所有插件通过 `ctx.get(DSH_LAUNCH_ENVIRONMENT_KEY)` 读取同一来源——"哪一层提供了哪个值"（launcher 显式 env / .env 文件 / 程序默认）被完整记录，便于可复现排障。

4. **`invocation.args` 与 dsh flag 分离**：`args` 是加在 mode 之后、属于 app 自身的参数；它不参与 profile 合成，而是通过 `ctx.cmdlineArgs` 交给插件树（见 2.5）。这样 `dsh` 的 flag 语义与"被驱动的应用"的参数语义完全解耦。

## 2.2 profile-boot.ts：补丁栈组装器

代码路径：`apps/cli/src/profile-boot.ts`（300 行）。三个核心函数逐个看。

### 2.2.1 prepareProfile：修复模块回退 + 重写空根

```ts
export function prepareProfile(name: string, userLayer = true): Profile {
  healProfilesModuleFallback(INSTALL_ANCHOR)
  const profile = loadProfile(NAME, name, INSTALL_ANCHOR, undefined, { userLayer })
  writeFileSync(join(profile.dir, PROFILE_ROOT_FILENAME), PROFILE_ROOT_CONFIG)
  return profile
}
```

`PROFILE_ROOT_CONFIG` 的内容值得原样看一遍：

```ts
/** The empty root entry list every profile tree patches over. */
const PROFILE_ROOT_CONFIG = `# dsh profile root — an empty entry list. The tree is composed as patches:
# each bundle in package.json's dsh.profile.bundles, then cordis.patch.yml, then any
# --patch overlays. Edit cordis.patch.yml, not this file.
[]
`
```

**为什么每次启动都要重写这个文件？** 注释里写得很明白：整个组合都是补丁层，而 vendored Loader 的**树写回**（一个插件自我 dispose 时会持久化当前树）可能把合成后的行烤进这个文件——那就等于下次启动时把每个 bundle 的插行再重复一遍。文件存在只是因为 Loader 需要一个真实的 include 根来锚定 `baseUrl`（profile 目录），配置导出（dump-config）也锚在同一文件，保证两者在完全相同的基线上合成。

### 2.2.2 composeProfile：四层补丁的叠加

```ts
function composeProfile(name, patchFiles): ComposedProfile {
  const profile = prepareProfile(name)
  const homePatches = loadOptionalPatches(NAME, homePatchPath()) ?? []
  const overlays = patchFiles.flatMap(file => loadOverlayPatches(NAME, resolve(file)))
  const bundlePatches = profile.layers.flatMap(layer => layer.patches)
  const rows = new Map<string, EntryOptions>()
  for (const row of composeEntries([bundlePatches, profile.patches, homePatches, overlays])) {
    if (typeof row.id === 'string') rows.set(row.id, row)
  }
  const composedOverlays = [...overlays]
  // SHIPPED root：应用自带预设，只有本应用能解析（源码/打包双形态同在 app 配置旁）
  if (rows.has('agent-presets')) {
    composedOverlays.push({
      id: 'agent-presets',
      config: {
        ...(rows.get('agent-presets')?.config ?? {}) as Record<string, unknown>,
        roots: [{ path: SHIPPED_PRESET_ROOT, trust: 'system' }],
      },
    })
  }
  const telemetryPatch = resolveTelemetryPatch(process.env.DSH_TELEMETRY_DISABLED, rows.has(TELEMETRY_ROW_ID))
  if (telemetryPatch !== undefined) composedOverlays.push(telemetryPatch)
  return { profile, bundlePatches, homePatches, overlays: composedOverlays, rows }
}
```

**四条补丁层的顺序语义**（越后越"压"在上面）：

1. `bundlePatches`：`dsh.profile.bundles` 里每层的补丁，按声明顺序展平（base 一定是第一层）；
2. `profile.patches`：profile 自己的 `cordis.patch.yml`；
3. `homePatches`：`$DSH_HOME/cordis.patch.yml`——**机器级**偏好，对每个 profile 生效，所以排位高于 profile 层；
4. `overlays`：`--patch` 显式覆盖 + agent-presets shipped root + 遥测开关。

`resolveTelemetryPatch` 的"开关语义"本身就是个安全设计：

```ts
export function resolveTelemetryPatch(disabledEnv: string | undefined, hasRow: boolean): PatchOptions | undefined {
  if ((disabledEnv ?? '') === '' || !hasRow) return undefined
  return { id: TELEMETRY_ROW_ID, disabled: true }
}
```

**讲解**：`DSH_TELEMETRY_DISABLED` **任何非空值（包括字面量 `'0'` 和 `'false'`）都视为关闭**——隐私开关宁可误关不可误开。另外注意 `hasRow` 参数：如果组合里根本没有遥测行（自定义 profile 不装遥测插件），就不生成补丁——开关不产生副作用。它返回的是一个 `{id, disabled: true}` 的**补丁对象**，由 Loader 把该行标记为禁用。

### 2.2.3 runProfile：启动窗的信号与并发

```ts
export async function runProfile(options: RunProfileOptions): Promise<{ ctx: Context; shutdown: ProcessShutdown }> {
  const composed = composeProfile(options.profile, options.patchFiles)
  const app: { current?: Context } = {}
  const shutdown = createProcessShutdown(async () => { await app.current?.fiber.dispose() })
  const signalShutdown = new AbortController()
  const interrupt = (code: number): void => {
    signalShutdown.abort()
    shutdown.interrupt(code)
  }
  // 注释原文：Signals own teardown throughout the startup window, not only after boot()
  // settles: an inserted provider can publish before sibling rows finish mounting.
  process.on('SIGTERM', () => { interrupt(0) })
  process.on('SIGINT', () => { interrupt(130) })
  installFailLoud(NAME, process, async () => { await app.current?.fiber.dispose() })
  ...
```

**讲解**：

- **SIGTERM 退 0、SIGINT 退 130**：launcher（supervisor/systemd）发 SIGTERM 是普通停止请求，进程**无法判断应用是否认为自己干完了**，所以一律退 0；SIGINT 是用户中断，按惯例退 130。这个语义差异被写死在启动窗口里。
- **信号在 boot() 完成前就接管 teardown**：注释点破了一个并发陷阱——先挂载的 provider 可能在兄弟行还没挂完时就发布了服务，此时出异常必须还能干净 dispose。所以信号处理器注册在 `boot()` 调用**之前**。
- **补丁对象必须每次克隆**：

```ts
const composeLive = (): PatchOptions[] => structuredClone([
  ...composed.bundlePatches,
  ...loadOptionalPatches(NAME, composed.profile.patchPath) ?? [],
  ...loadOptionalPatches(NAME, homePatchPath()) ?? [],
  ...composed.overlays,
])
const ctx = await boot(NAME, rootConfig, structuredClone(allPatches(composed)), (hostCtx) => {
  app.current = hostCtx
  hostCtx.provide(DSH_LAUNCH_ENVIRONMENT_KEY, options.environment)
  provideCmdline(hostCtx, {
    args: options.args,
    exit: code => void shutdown.shutdown(code),
  })
})
```

**为什么 `structuredClone`？** include 机制把 `insert` 行**按引用**推进已挂载树，之后按 id 的补丁又**原地修改**这些对象。如果复用同一个解析出的 patch 对象去应用多次（热重载重组），用户的一次覆盖会被烤进 bundle 的插行对象里，删除覆盖后无法回退到 bundle 默认。克隆保证每次应用都是"新鲜拷贝"。`boot()` 的第四个参数是**挂载前钩子**：在这个回调里提供 launch 环境与 cmdline 宿主值，早于任何配置行挂载——所以所有插件解析启动期环境都能拿到同一份不可变快照。

### 2.2.4 挂载后的热重载装配

```ts
if (!signalShutdown.signal.aborted
  && ctx.fiber.state === FiberState.ACTIVE
  && ctx.get('loader') !== undefined) {
  try {
    // 配置级 watch-only HMR：web bundle 禁用了共享模块级 hmr 行
    if (ctx.get('hmr') === undefined) {
      if (ctx.get('timer') === undefined) {
        await ctx.loader.create({ name: '@deepseek-ai/cordis-plugin-timer' })
      }
      await ctx.loader.create({ name: '@deepseek-ai/cordis-plugin-hmr', config: { root: [] } })
    }
    await watchUserPatches(ctx, { binName: NAME, filename: composed.profile.patchPath, compose: composeLive })
    await watchUserPatches(ctx, { binName: NAME, filename: homePatchPath(), compose: composeLive })
  } catch (error) {
    suppressShutdownError(ctx, signalShutdown.signal, error)
  }
}
```

**讲解**：三个前置条件（未中止、fiber 存活、有 loader）确认树还活着才装配热重载。**web 组合**禁用共享的模块级 `hmr` 行（其重载生命周期未经测试），所以这里兜底挂一个 `{root: []}` 的 watch-only HMR 实例——只监听文件变更做配置重组，不重载 JS 模块。两个 watcher 分别盯 profile 层与 home 层，重组时都由 `composeLive` 现读两份文件（注释说明：HMR watcher 只送来"变更文件的补丁"，两份文件的独立 watch 会互相拿到对方的陈旧副本，现读避免缝合脏数据）。

`suppressShutdownError` 的收尾判断也值得注意：如果此刻信号已 abort，或树的 fiber 已非 ACTIVE、loader 已摘除，说明"树本来就在按请求退出"，watcher 装配失败就不用抛了——否则错误描述的是一个正在正常退出的树，而非坏的 watch。

## 2.3 boot/app-boot：加载器与守卫

代码路径：`packages/boot/app-boot/src/index.ts`（829 行）+ `profile.ts`（420 行）。导出面一览：

| 导出 | 职责 |
| --- | --- |
| `loadEnv / loadLayeredEnv` | .env 加载 → 分层环境快照 |
| `loadProfile / loadOptionalPatches / loadOverlayPatches` | profile 与补丁文件解析（schemastery 校验） |
| `composeEntries / boot` | 多层补丁合成入口行 → 挂载 Cordis 树 |
| `mountRootInclude / assertEntriesLoaded / assertEntriesActivated` | include 根挂载与启动断言 |
| `installFailLoud` | 未捕获异常/拒绝时先 dispose 树再退出（`FAIL_LOUD_RELEASE_TIMEOUT_MS = 2_000` 释放窗） |
| `watchUserPatches` | 用户补丁文件变更 → composeLive 重组 |
| `renderConfigDump` / `resolveConfigPath` | dump-config mode 支撑 |
| `addHarnessSourceSection` | 向系统提示词注入 `harness:source` 段（源码 debug 标识） |

`profile.ts` 定义数据结构：`ProfileManifest`（`dsh.profile.*` 段）、`ProfileLayer`（一个 bundle 层 = 名字 + patches）、`Profile`；`DEFAULT_PROFILE_BUNDLES = ['@deepseek-ai/dsh-base']`——**没有任何配置时默认就是 base bundle**。`resolveProfileDir(name, home)` 定位 profile 目录；`PROFILE_TEMPLATES` 提供新 profile 的模板文件。

## 2.4 bundle 层：base / headless / web-app

### 2.4.1 base —— 一切的底座（9 行）

```ts
/**
 * @deepseek-ai/dsh-base — the shared dsh core as a profile bundle. The
 * package's substance is `cordis.patch.yml`, declared by the `dsh.bundle.patch`
 * manifest field and resolved by the profile composer through that field;
 * this module carries no runtime API.
 * @module @deepseek-ai/dsh-base
 */
export {}
```

**讲解**：这个包"没有运行时 API"——它是一个**纯配置包**。真正的肉是仓库里的 `cordis.patch.yml`，由 `dsh.bundle.patch` 清单字段声明，profile composer 通过该字段解析并应用。base 把 dsh 核心插件行（core 服务、模型工具、能力 seam 与本地实现）以补丁行的形式插进**每个 profile 的第一层**。它还会按平台对若干行做条件启停（如 Windows 上 pwsh 栈的默认）。这体现了项目的核心哲学：**能力不是 import 进来的，是作为一行行配置挂到树上的**。

### 2.4.2 headless —— 最简一次性驱动器（150 行，全量走查）

这个 bundle 值得整段精读，它是理解整个 runtime 的"最小可运行演示"。插件配置只有一个字段：

```ts
export const Config: z<Config> = z.object({
  task: z.string().required(),
})
```

驱动逻辑：

```ts
async function run(ctx: Context, task: string, io: HeadlessIo): Promise<void> {
  // Loader siblings mount concurrently. Await the complete application before
  // creating an Agent so its scoped tools and adapters are not half-composed.
  await ctx.get('loader')?.await()
  const agents = ctx.get('agents')
  const defaultModel = ctx.get('agentDefaultModel')
  const sessions = ctx.get('sessions')
  if (agents === undefined || defaultModel === undefined || sessions === undefined) return

  const selection = defaultModel.currentSelection()
  const { agent } = await agents.create({
    sessionId: SessionId(`session-${randomUUID()}`),
    meta: { cwd: process.cwd() },
    agentOptions: { provider: selection.provider, model: selection.model },
    setup: (agentCtx) => {
      const selected: ModelSelectionRef = { current: selection, assembled: undefined }
      installModelSelection(agentCtx, selected)
    },
  })
  await agent.whenIdle()
  const firstSeq = agent.session.seq
  agent.followup(createUserMessage({
    content: [{ type: 'text', text: task }],
    source: { kind: 'user' },
  }))
  await agent.whenIdle()
  await sessions.flush(agent.session)
  const outcome = summarize(agent.session.events, firstSeq)
  io.stdout.write(outcome.text + '\n')
  if (outcome.reason?.kind === 'error') {
    io.stderr.write(`dsh: ${outcome.reason.error.code}: ${outcome.reason.error.message}\n`)
  }
  io.exit(outcome.reason?.kind === 'completed' ? 0 : 1)
}
```

**逐段讲解**：

| 代码段 | 讲解 |
| --- | --- |
| `await ctx.get('loader')?.await()` | Loader 的兄弟行是并发挂载的：Agent 的 scoped 工具与 adapter 可能处于"半组合"状态，所以先等**整个应用**挂完，再创造 Agent。 |
| `agents.create({…})` | 注册表工厂：传入共享的 `sessionId`、会话元数据（cwd）、模型路由，以及 `setup` 回调。setup 在**发布前**执行——headless 组合不配 preset roster，所以用 `installModelSelection` 把本次选定的 provider/model 装配进 agent scope（详见 3.7）。 |
| `agent.whenIdle()` | 等初始活动收敛（agent 创建引发的初始事件处理完成）。 |
| `agent.followup(...)` | 任务文本作为普通 user 消息排队并唤醒驱动器。 |
| `sessions.flush(agent.session)` | 等 Agent 静止后触发 `session/flush` **并行**持久化事件——所有监听者跑完才 resolve（见 4.7 的 checkpoint 策略）。 |
| `summarize(agent.session.events, firstSeq)` | **从事件日志派生最终文本**：`firstSeq` 之前的事件全部忽略（那些是 agent 创建时的种子事件），只取后续 `assistant/message` 并拼接 text 块。再次印证"日志即事实来源"——headless 的输出不是某个 API 返回值，而是日志的投影。 |
| `io.exit(completed ? 0 : 1)` | 经 `ctx.get('appExit')` 请求**有界退出**：completed → 0，error → 1。appExit 是宿主值而非注入依赖，所以用 `ctx.get` 读。 |

`summarize` 里还有一个内容块细节：

```ts
if (event.type === 'assistant/message') {
  const joined = event.data.message.content
    .filter(block => block.type === 'text')
    .map(block => block.text)
    .join('')
  if (joined !== '') text = joined
}
```

assistant 消息是**多 content-block 结构**（text / tool-call / …），必须按块过滤再拼接——模型输出一段文本后调用工具，再输出文本，最终回复只取 text 块。

### 2.4.3 web-app —— 浏览器外表

代码路径：`packages/bundle/web-app/src/index.ts`（185 行）+ `startup.ts`（82 行）。web patch 层在 base 之上叠加：frontend-static（SPA dist 服务）、webserver 路由注册、静态回落；同时**禁用 base 中不适合 web 的共享模块级 `hmr` 行**（浏览器侧重载生命周期未测），改为配置级 watch-only HMR（见 2.2.4 的兜底逻辑）。要注意 `startup.ts` 的角色：它不是启动管线，而是 **web CLI flag 提供者**——用 commander 解析 `dsh --profile web` 的 `--host` / `--port` / `--trusted-host` flag 族并 `ctx.provide(WEB_STARTUP_SERVICE)`（插件名 'web-startup'），flag 行经该服务读取；真正的启动链路（frontend-static → webserver 注册 → 静态回落）由 web-app 的 `cordis.patch.yml` 行声明。

## 2.5 boot/cmdline：不可变命令行交接

代码路径：`packages/boot/cmdline/src/index.ts`。五个导出：

```ts
export interface CmdlineArgs { … }        // 不可变参数快照
export interface AppExit { … }            // 有界退出请求 { code }
export interface CmdlineHost { … }
export function provideCmdline(ctx: Context, host: CmdlineHost): void
export function parseCmdline(ctx: Context, program: Command): void
```

**讲解**：`provideCmdline` 把 `{args, exit}` 作为 **ctx 宿主值**提供给插件树——任何注入 `cmdlineArgs` 的应用插件都能读到同一份不可变参数；`exit(code)` 经 ProcessShutdown 走有界关闭（先 dispose 树、排空在途工作，再真正退出）。`parseCmdline` 供需要解析 CLI 参数的程序（如 `dsh plugin` 模式的程序自身）复用。

## 2.6 本章小结

一条贯穿始终的原则：**"配置即代码"的补丁栈 + "启动窗内信号即 teardown" + "补丁对象按次克隆"**。理解了这三个点，再看任何"dsh 为什么这么慢/为什么这么启动"的问题都能对上号。

<!--FIG patch-stack-->