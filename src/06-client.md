# 6. 客户端、宿主、扩展与 SDK

本章覆盖浏览器侧与宿主侧的完整纵深：`packages/client/*`（连接、HMR、模块系统、运行时、web 壳、全部 UI 插件）、`packages/extensions/*`（动态 Cordis 插件四件套）、`packages/host/*`（八个宿主服务）、`packages/acp`、`packages/sdk/*`（协议三件套）、`packages/typert/*`（四个包）、`packages/examples/*` 与 `packages/test-support/*`。

## 6.1 client/connection —— HTTP上行 + WS下行双流

连接层是"**上行走 HTTP 单请求、下行走 WebSocket 双事件流**"的非对称架构。浏览器侧 `ConnectionController`（`src/client/connection.ts`）是唯一的连接主体：它同时泵两条下行流（mux + host），每条流配一个"onOpen"承诺，再加上一次 `host.describe` 单请求，三件事齐了才宣布本 generation 已连接——严格就绪握手保证重连后的 resync 不可能跑在订阅基线之前：

```ts
// src/client/connection.ts —— generation loop 核心
const streamsOpen = Promise.all([
  new Promise<void>((resolve) => { muxOpened = resolve }),
  new Promise<void>((resolve) => { hostOpened = resolve }),
])
const failed = new Promise<void>((resolve) => {
  const settle = (): void => {
    if (gen === this.generation && !ac.signal.aborted) ac.abort()
    resolve()
  }
  void this.pumpStream(this.api.events.mux({}, ac.signal, muxOpened), this.sinks.onMuxEnvelope, settle)
  void this.pumpStream(this.api.events.host({}, ac.signal, hostOpened), this.sinks.onHostEnvelope, settle)
})
try {
  const timeout = new AbortController()
  const [description] = await Promise.all([
    this.api.host.describe({}),
    Promise.race([streamsOpen, sleep(this.config.streamOpenTimeoutMs, timeout.signal)]),
  ])
  ...
  this.attempt = 0
  this.emitState('connected')
```

`loop()` 是一个**代（generation）循环**：每一代自增 `generation`、新建 AbortController、泵流，任一流丢失或就绪握手失败即整代作废，进入带抖动的指数退避（`backoffBaseMs 500 → factor 2 → max 10_000`，实际延迟 cap/2..cap）。两个关键纪律：① **实例私有状态**——generation/attempt 永不进 store，UI 只消费去重的 `ConnectionState`；② **sink 异常隔离**——业务层抛错只 `console.error`，绝不拖垮泵循环。退避期间对任何事件的订阅照常工作，重连后由 runtime 通过另一个 `streamOpenTimeoutMs` 兜底 stragglers。

宿主侧的对偶是 `packages/client/connection/src/websocket-downlink.ts`（connection 包内的宿主半体）的 `WebSocketDownlinks`：`noServer` 模式的 WebSocketServer 从 webserver 收 upgrade，把 `api.events.mux/host` 两个 async 迭代器逐帧写成下行帧。**downlink-only 纪律**写死在协议层——收到任何客户端 message 就 `socket.close(1008, 'downlink only')`，上行流量只允许走 HTTP；`rejectWebSocketUpgrade` 在协议协商前就拒绝不受信的 upgrade（裸 socket 直接回 403）。

**trust wall**（`api-request-trust.ts`）是浏览器对本机 HTTP API 的"困惑代理"防线：三重栅栏——① Host 栅栏防 DNS rebinding（Host 头是 rebinding 无法伪造的，且明文 HTTP 的浏览器读取不带 Origin/Fetch-Metadata，必须靠 Host）；② `sec-fetch-site: cross-site` 显式拒绝；③ Origin 若存在必须与权威完全一致（`null` opaque origin 拒绝）。`assertTrustedAuthority` 要求 `trustedHosts` 配置是规范化的裸 authority——会被 WHATWG 解析悄悄改写的写法（内嵌用户名、零填充端口、非规范 IPv6）一律启动期大声报错。

<!--FIG connection-duplex-->

## 6.2 client/hmr —— 免 watcher 的 stat 轮询 + SSE 事件通道

HMR 刻意不用文件 watcher：`apply()` 里维护 `watched: Map<id, {mtimeMs, size, dirty}>`，按 `pollIntervalMs` 轮询 `statSync`，**先 stat 后 hash** 的次序保住"旧基线可检测"，写一半的 torn read 由下一次 stat 变化自愈；hash 变化才调 `ctx.clientModules.rebuilt(id)` 触发新 rev（`stat-before-rehash` 防"已是最新基线配过期图 rev"）。watch 集与模块图**增量 diff**（`syncWatches`：删已移除行、加新行，`onGraphChanged` 订阅覆盖启动窗口后到达的行，包括本插件自己的行——无自我豁免）。下行通道是 `/plugins/events` SSE：连接即推全量 `graph` 帧，之后每个 rebuild 推 `{type:'rebuilt', id, rev}`；打开时先写 `: connected` 注释行，让客户端/代理立即看到活通道。

## 6.3 client/locale —— 命名空间字典 + 两处安装

locale 插件提供 `ctx.locale.register(NS, {zh, en})` 与 `ctx.locale.bind(NS)`（返回跟随当前 locale 的 thunk，注册期文本因此无需重注册即可跟随切换）；`locale-settings.ts` 用 schemastery schema（`LOCALE_IDS = ['zh','en']`）持久化偏好。它同时是 slot 体系 `t` 标准座位的提供者：通过 `ctx.slots.installLocale(face)` **boot-once** 安装，face 的生命周期挂在安装 fiber 上，HMR 换 face 时宿主对象因"locale 是 live getter"（§6.5 hostFace）而不会滞留死引用。

## 6.4 client/modules —— __DSH_BOOT__ 模块表与增量扫描

浏览器端没有 bundler require：模块系统是**引导期就建好的运行时注册表**。`parseBootManifest((globalThis as DshWindow).__DSH_BOOT__)` 把宿主注入的启动清单解析成模块视图 + 插件视图两套行；`ClientModuleSystem`（`src/client/system.ts`) 只做四件事：索引图行、装 `window.__ModuleLoader__` 注册槽、异步拉 bundle（`arrive`，默认 `<script async>`，按行去重共享 in-flight）、同步物化（`materialize`，factory 形式 CJS 无法交付部分导出，**require 环直接致命**）：

```ts
// src/client/system.ts —— 同步 require 的解析分支顺序
private makeRequire(edges: Set<string>): (spec: string) => unknown {
  return (spec: string): unknown => {
    edges.add(spec)
    if (this.seed.has(spec)) return this.seed.get(spec)        // 平台种子词
    if (this.statics.has(spec)) return this.statics.get(spec)  // 壳自有模块
    const id = stripClientSuffix(spec)
    const record = this.loadCache.get(id)
    if (record !== undefined) return record.exports
    if (this.factories.has(id)) return this.materialize(id).exports
    throw new Error(`client-modules: require("${spec}") missed the module table — ...`)
  }
}
```

"增量扫描"体现在 `graphRows` 上：`import()` 遇到未注册工厂时**按图行精确拉取**（不是整包预载），`prefetch()` 供启动屏障预取，`registerStatic()` 供壳注册 shell-own 模块，`invalidate()` 供 HMR 注销。`apply()` 的作用只是把内核预建的实例**登记**为 `ctx.modules`（模块系统不能在插件加载完成前经由插件自身到达——引导例外）。

## 6.5 client/runtime —— SlotRegistry 注销级联与 SessionRuntime 惰性 scope 树

runtime 是浏览器的业务中枢：`apply()` 一次装齐 `SlotRegistry`、`SessionRuntime`、`WorkspaceRuntime`，并把连接帧按类型路由（`onMuxEnvelope → sessions.handleMuxEnvelope`；`host/remote-event` 帧解码后直送 `ctx.remote.$dispatch`；`onConnected → handleConnected + ctx.emit('connection/reset')` 供命令目录等线派生缓存重拉；`onStateChange==='reconnecting'` 是**唯一安全窗口**丢弃 generation 级交互状态）。

`SlotRegistry`（`src/client/slots.ts`）是 slot 系统的 cordis Service 层，纯核心在 ui-slots。**注销级联**的机制很微妙：`register` 特意声明在原型上（`declare readonly register` + 原型赋值），因为 cordis service proxy 在调用时把 `this.ctx` 绑到**调用方的 context**——普通实例箭头属性会冻结到 service 自身根 ctx，悄悄毁掉按插件 fiber 的清理。每个注册包进 `ctx.effect()`，fiber 卸载 = 级联注销；`inject(key, callback)` 把"声明生命周期"也变成嵌套 effect——声明消失即 dispose，再声明则按 epoch 重跑，`INACTIVE_EFFECT` 异常转为永久停用。store 实例轴按 `handle → {scope, refs, instances}` 记账，最后一持者卸载即整轴删除，`pruneStoreScope(sessionId)` 在会话销毁时连持久化状态一起清（死会话可能持有早前页面加载的持久键）。

`SessionRuntime`（`src/client/sessions/service.ts`）面向"**惰性 scope 树**"：每个会话一个 `ScopeRecord`，`scopes: Map<SessionId, ScopeRecord>` 按需物化；`watched`（staged session id）严格跟随 `list.current` 并跨掩蔽空档保持上一值——重连重拉期间 selection 短暂缺席不会移动舞台，冻结视图活到舞台移开；被移除的会话进 `deferredRemovals`，其 teardown 等到舞台离开。`currentProvideInfo` 作为唯一原子投影源：选择变化与提供者名单变化都经它重发 bundle，名单变动不会搁浅已挂载条目。

<!--FIG slot-tree-->

## 6.6 client/schema-form —— 表单 Schema 模型

schema-form 是"设置/插件配置表单"的 schema 运行时：`model.ts` 的 `rehydrateSchema(serialized)` 把序列化 schema 还原为 `SchemaNode` 树，`validateDraft(schema, draft)` 校验草稿，`nodeAtPath` 支持路径寻址（表单深层字段的读写依赖它）；`invariant.ts` 以 invariants 插件形式登记"schema 形状不变式"。全包无 React——schema 是纯数据，渲染交给 settings 系列插件。

## 6.7 client/web —— bootWebShell 两阶段启动

`AppWebEntry`（`src/boot.tsx`）是 web 壳的内核：**先出 loading 页，再换真 UI，一次性翻转**。两阶段：阶段一（cordis 不存在时）解析 `__DSH_BOOT__` → 建 `ClientModuleSystem`（`registerStatic(APP_SHELL_ID, AppShell)` 与 `registerStatic(MODULES_ID, ModulesClient)` 装两个 shell-own 模块）→ `createRoot` 渲染 `AppRoot` → 与此同时**并行预取 immediately 层**；阶段二（cordis 就绪后）`ctx.plugin(Loader)` → **在产生任何 entry 之前注入 `loader.internal = this.modules`**（裸 dynamic import 在浏览器里是必死的 tripwire，绝不能成为路径）→ 等预取屏障 → 按 `[MODULES_ID, ...plugins, APP_SHELL_ID]` 并发建 entry → `loader.await()` 后**全量 sweep**：

```ts
// src/boot.tsx —— 全 ACTIVE 否则 fail loud，逐条点名谁/什么/哪个服务
if (state === 'pending') {
  const missing = Object.keys(entry.fiber.inject).filter(service => ctx.get(service) === undefined)
  failures.push(`${name}: pending (waiting for service${missing.length === 1 ? '' : 's'}: ${missing.join(', ') || 'unknown'})`)
}
...
if (failures.length > 0) throw new Error(`web boot: ${failures.length} entries did not activate\n${failures.join('\n')}`)
```

预取失败静默（import 端会重载并拥有响亮失败），屏障因此不会让一个坏 bundle 毁掉整场启动；boot 链失败不 reject——loading 页留在原地渲染失败报告，只有 manifest 缺失/畸形才 reject。app-shell 装配（`app-shell.ts`）本身是一个伪包 entry：它完成 `ctx.slots.install(createSlotRenderer())`（渲染器安装是 shell 领地，但 `ctx.slots` 要等 runtime entry 激活才有——落在这个 inject 集保证次序的 entry 上），并惰性闭包 `renderApp` 保证跨 AppRoot 重渲染身份稳定。

<!--FIG bootwebshell-->

## 6.8 client/web-react —— 唯一的 hook 构造器

```ts
// src/bind.ts —— 任何裸 observable 快照源 → 类型化 uSES selector hook
export function bindSnapshotSelector<T>(w: HostObservable<T>): SnapshotSelectorHook<T> {
  const subscribe = (fn: () => void) => w.subscribe(fn)
  const getSnapshot = () => w.getSnapshot()
  return function useSelector<S>(sel: (s: T) => S, eq?: (a: S, b: S) => boolean): S {
    return useSyncExternalStoreWithSelector(subscribe, getSnapshot, undefined, sel, eq)
  }
}
```

客户端栈里**只有一个 hook 构造器**：引擎、宿主一律外销裸源（`HostObservable<T>` = subscribe/getSnapshot），绑定只发生在 React 侧。subscribe/getSnapshot 每源捕获一次成稳定闭包（顺带重绑方法型源的 `this`），组件跨渲染永不再订阅；`scoped-slots` / `session-provider` / `use-invoke` 分别提供 slot 作用域注入、会话提供者与调用面。

## 6.9 client/ui-* —— 三十一个 UI 插件

<!--FIG ui-slot-tree-->

**ui-conversation** 是会话区主视图：skeleton（`src/client/skeleton/`）负责输入框的浏览器兼容层（`isSafariBrowser` / `repairSafariTextareaLayout` 修 Safari 文本域布局），composer 是 `src/client/input/` 的 `InputMachine` + `ComposerBlockRegistry` + `ComposerSubmissionPolicy`：draft 文本中嵌入 `PLACEHOLDER = '￼'` 占位符表达已提交块，`projectClipboard` 在粘贴时把块重新投映为文本，提交策略统一裁决"可提交/需确认"。`conversation-nodes/` 注册各节点渲染器。

**ui-trajectory** 的"七分支贡献账本"在入口一次 `apply` 里结清：locale 字典 + 六个 register 分支（消息定义、请求头定义、助手定义、工具定义、紧凑化定义、会话快照构建器）+ 最后一个 slot 注册——七个贡献全部走 `ctx.effect` 或 `ctx.slots.inject`，插件卸载即整账注销：

```ts
// src/client/index.ts —— 七分支账本
registerTrajectoryMessageDefinitions(ctx)
registerTrajectoryRequestHeaderDefinition(ctx)
registerTrajectoryAssistantDefinition(ctx)
registerTrajectoryToolDefinition(ctx)
registerTrajectoryCompactionDefinitions(ctx)
registerTrajectoryConversationView(ctx)
ctx.slots.inject('conversation.view', () => ctx.slots.register({
  name: 'conversation.view', id: 'trajectory', order: 10, locale: NS,
  label: () => t('view.trajectory'),   // thunk，跟随当前 locale
  inject: (sessionId) => { ... loadOlder / setActualDuration ... },
}, TrajectoryView))
```

**ui-commands**：`CommandUiRuntime extends Service`（`src/client/service.ts`，454 行）实现命令目录（`directory.ts`）——目录是**线派生缓存**，`connection/reset` 事件即失效重拉（§6.5）；命令弹层 `PopupSelectView` 同 slot 体系注册。**ui-input-trigger**：`core/detect.ts` 是从 caret 向左扫描的纯函数触发器检测——`/` 与 `@` 只在词边界开启（draft 开头、空白后、标点后），两个 URL 例外（`https:/…` 的 scheme 冒号后、`//` 的第二个斜杠）被测试钉死；guard tier（plain/claimed/frozen）随输入阶段压制触发。

**ui-sidebar**：`SidebarRoot.tsx` 声明会话/工作区/布局的侧栏座位，`inject = ['slots','layout','sessions','workspaces','locale']`。**ui-agents 相关**：`ui-agent-preset` 提供 agent 预设选择器；`ui-subagent`/`ui-tool`/`ui-skill` 是"纯 UI、零宿主行为"的典范——host 面 `export function apply(): void {}` 空实现（ui-skill 的 package.json description 即 "Web skill references and the dedicated skill tool row"，提供技能引用与专属技能工具行），仅靠 `exports["./client"]` 的 `dsh.client` 声明让浏览器半体被发现（§6.10 的 client 发现机制）。**ui-settings-plugins / ui-settings-plugin-inventory**：插件管理页，配合 host 侧 `plugin-inventory` 网关（§6.11）。**ui-theme**：`apply` 里两处惰性注入——有 settings 时注册持久化 schema（`THEME_SETTINGS_NAMESPACE`），有 webServer 时 `tapIndex` 把**首屏主题**注入 HTML（`injectBootTheme`，无 JS 时的预插件 palette）。**ui-cordis** 的卡片模型在 §6.10。

### 6.9.1 会话内容族（attachment / deliverables / message-feedback / user-questions）

**ui-attachment**：纯 React 附件原子组件——draft 图片轨道（`draft-image` rail）、消息图库（`gallery`）、原图灯箱（`original-image`），消费宿主 `ctx.attachments`（§4.x）的内容寻址引用。

**ui-deliverables**：把"已产出文件"行注册进 chat 的 turn-tail 链（`conversationEvents.register(deliverablesDefinition)`），并提供 `chatFileMentions` 服务把结尾散文中内联的代码文件名链接到产出文件——`inject = ['slots','locale','conversationEvents','connection']`，连接层用于按需拉取文件内容。

**ui-message-feedback**：每条 assistant 消息的赞/踩控件，挂进 `conversation.chat.assistant-actions` 链槽；每会话一个 `MessageFeedbackController` 驱动，数据经 `remote.messageFeedback` Host Remote（§4.x message-feedback 的浏览器半面）。

**ui-user-questions**：Web 端 `ask_user_question` 特性——宿主工具挂载 + composer 接管式提问 UI（问题卡片、选项/文本输入、取消），UI 进 `conversation.chat.node` / overlay 槽，RPC 走 host user-questions Remote。

### 6.9.2 会话状态族（goal / jobs / plan / workflow-run）

**ui-goal**：`GoalBar` 停靠在 composer 上方的 `conversation.input.dock` 槽。纯投影模式——实时目标经 `useProjection('goal')` 到达（历史尾页播种 + 会话增量更新），变更经 `remote.goals` RPC（§4.x goal 的浏览器半面）。

**ui-jobs**：会话头后台任务入口，渲染该会话 `ctx.jobs` 记录。数据**完全来自 `jobsBySession` 列表镜像**（runtime 从 `session/jobs` 帧镜像）——插件不发任何 RPC，是"投影消费"的教科书用例。

**ui-plan**：计划模式 composer 控件，占 `conversation.input.plan` 命名槽，渲染激活态 chip；`/plan` 命令通道走 `remote.commands`，chip 文案由 plan 投影的有效目标决定（§4.x plan-mode 的浏览器半面）。

**ui-workflow-run**：持久化 workflow-run 会话节点——`conversationEvents.register(workflowRunDefinition)` 注册事件定义 + 嵌套成员披露 UI；会话投影中的 workflow-run 数据由 Host `dsh-workflow-*`（§5b）支撑。

### 6.9.3 模型与权限族（model-selection / permission-presets）

**ui-model-selection**：两个入口共享一个每会话目录（`ModelDirectoryResolver` / `ctx.modelDirectories`）——`/model` popupSelect 贡献 + composer 命名槽 `conversation.input.model` 的按钮行，作用于 `session.models` / `session.selectModel`；`ui-settings-models` 是它的设置面。

**ui-permission-presets**：挂在宿主 `/permission` 命令上的 popupSelect 装饰——平铺预设列表、当前值标 active、pick 即切换；另有一个新会话默认行进 General 设置（`settings.general.item` 槽），读权限投影（§4.x）。

### 6.9.4 设置域（settings / settings-general / settings-models）

**ui-settings**：设置域基座插件——提供 `ctx.settingsScope`（设置的 Host 传输：每个偏好行经它绑定持久化段落）并拥有 settings 槽族（`settings.section`、`settings.general.item`、`settings.plugins.*`、`settings.onboarding`）的**规范槽型契约**；`inject = []`（被注入方而非注入方）。

**ui-settings-general**：设置壳与产品 onboarding——渲染 `sidebar.settings` occupant（面板 chrome、分节导航、onboarding 舞台），注册 General 页"无主复制"内容（语言、主题、权限预设行）+ 版本化欢迎通知；注册都经 `slots.inject`，**不假定加载顺序**。

**ui-settings-models**：Models 设置页与 onboarding 对话框（内部测试 + 官方 DeepSeek 两套有序引导），共享本包 modal 封装，`onboarding-copy.ts` 承载引导文案；`remote.modelDirectories` / 凭据 join，Host 侧由 apiproxy 的 model API 支撑。

### 6.9.5 工作区与目录族（workspace / directory-picker-×2）

**ui-workspace**：`WorkspaceBrowser` 填 `sidebar.workspaces` 洞（整个浏览区）、`WorkspacePicker` 填 `conversation.hero.workspace` 洞；**两个 directory-flow 洞刻意留空**给 browse/native 后端填充（见下）——注入面 `['slots','sessions','workspaces','locale']`。

**ui-directory-picker-browse**：应用内"选择工作区目录"对话框后端，通过 `slots.inject` 占据 `conversation.hero.workspace.directoryFlow` 与 `sidebar.workspaces.directoryFlow` 两个洞，驱动 node 半的 `host.listDirectory`/创建原语；**不假定 ui-workspace 的加载顺序**（slots.inject 声明式挂载）。

**ui-directory-picker-native**：OS 原生选择器的 renderless occupant——每次 `open` 驱动 `host.pickDirectory`，结果回报给工作区流；与 browse 版**互斥二选一**，由宿主 `directory-picker-auto` 的引导决议决定挂哪个（§6.11）。

### 6.9.6 基础设施族（primitives / slots / layout）

**ui-primitives**：纯 React 原子组件库（**零 cordis**）——控件（Button/Input/Menu/Modal/HoverCard）、图标集、markdown 渲染（micromark + shiki + katex 流水线）、JSON 检视器与 ANSI 渲染；被几乎全部 ui-* 包消费，是 web 静态模块表的 shell-bundled 成员（§6.4）。

**ui-slots**：插槽注册表**纯核心**（零运行时依赖、无 cordis）——`SlotMap` 声明合并（`declare module '@deepseek-ai/dsh-client-ui-slots'`）、四种 `SlotKind`（single/list/keyed/chain）、`SlotScope`（root/session-maybe/session）、单一 `register` 组合 API；`SlotCore` 构造时播种唯一的先验声明 `root`（single/root，框架所有）——**整棵渲染树的根洞**；加载期校验（未声明即注册、重复声明、跨 scope 挂共享 store）全部 fail loud，渲染热路径零复查。

**ui-layout**：壳插件——一次 `register()` 把 `AppFrame` 贡献进 runtime 内建 `root` 槽，同时**声明四个子槽**（sidebar / conversation / details / shell.overlay），并座列四个洞与 `ctx.layout` 视图状态服务（导航 + 面板）；`web/app-shell` 的 inject 列表含 `layout`，`ui-sidebar`、`ui-workspace` 注册进它声明的槽。

## 6.10 extensions —— 动态 Cordis 插件四件套

**cordis-host-runner** 是核心：宿主任务把动态包的 HOST 半体放进 `node:vm` 新 realm（`sandbox.ts`）——全局只有带包标签的透写 console、`harness` 注册助手（`harness.handle` 注册 Host 方法、`harness.defineTool/registerTool` 定义模型可见工具）、btoa/atob/TextEncoder 等裸 realm 缺失的编码原语，**Node API 全换成可调用陷阱**（`NODE_API_REDIRECTS`：require/setTimeout/fetch 等调用即抛错并指引 cordis 服务替代）——但注释坦承"这是可检查可回收，不是隔离：host-realm 助手函数仍是逃逸通道"。`DUAL_REALM_INSTANCEOF_PRELUDE` 给 VM 构造函数补 `Symbol.hasInstance`，让 `instanceof` 同时认 VM 值与宿主值。invoke 面（`index.ts` 的 `@Remote('invoke')`）是**陈旧 run 校验 + handler 表**：

```ts
// src/index.ts —— 三类失败各有代码的 invoke
const run = plugin.run
if (run.pluginRunId !== pluginRunId) {
  return { ok: false, code: 'stale-run', message: `activation "${pluginRunId}" is no longer active` }
}
const handler = run.handlers.get(method)
if (handler === undefined) {
  return { ok: false, code: 'method-not-found', message: `dynamic plugin "${pluginId}" registered no Host method "${method}"` }
}
```

**cordis-client-runner** 是浏览器半体：`client/runtime.ts` 等十个文件（api-catalog / evaluator / guard / index / inspect-registry / orchestrator / providers / runtime / slot-catalog / timer）把动态插件在**闭包里求值**（非 vm），自带 facade、slot 目录、api 目录、guard、orchestrator、timer；HOST 半体与 CLIENT 半体因此是两套运行环境——"双半插件"：host 半体在 vm 沙箱、client 半体在页面闭包，共用同一份 `pluginRunId` 作为身份与陈旧性判据。**tool-cordis** 把动态包封装成模型可见工具：`providers.ts` 提供器、`api-catalog.ts`/`inspect.ts` 探查目录、`prompt.ts`/`present.ts` 提示与表现、`fiber-state.ts` 与 runner 生命周期对齐。**ui-cordis** 的卡片模型（`client/card-model.ts` + `CordisPanel`/`CordisDefineRow`/`CordisRunRow`）把"定义/运行/动作"三态渲染成槽位卡片，`inventory.ts` 经 `DynamicCordisRunnerService` 的 remote 面拉取清单。

## 6.11 host —— 八个宿主包

**webserver**：`WebServer extends Service` 持有 exact/prefixes 两张路由表 + upgrade 表 + index 变换 taps，重复注册即抛，注册返回 disposer（全部随 fiber 卸载）；listen 前无路由命中一律 404，与"启动期插件尚未注册"共存。**frontend-static**：SPA 分发器，经 webserver 的 index taps 把 `__DSH_BOOT__`、theme 等注入 HTML。**apiproxy**：`ApiProxyService` 是 16 个域（`api/` 下 agent-presets/approvals/credentials/downloads/events/goals/host/jobs/llm/questions/rpc/sessions/settings/skills/subagents/workspace 各配 `.schema.ts`，另有 rpc-map/session-search/index 等共 35 个 API 文件）的 RPC 桥，`fetch/` 目录提供浏览器侧 Fetch 实现，`api-proxy.ts` 把 websocket-downlink 的帧转成 `ServerRequest` 交付 session 层。**directory-picker×4**：`directory-picker`（错误类型 + 服务契约）与三个后端——`directory-picker-native`（OS 原生对话框）、`directory-picker-browse`（浏览器目录浏览，`boundedInsert` 窗口化列表 + `raceAbort`）、`directory-picker-auto`（探针决策：`canExecute` + `resolveDirectoryPickerBackend` 按宿主事实选后端）。**plugin-inventory**：`PluginInventoryGateway extends TypertRemoteService`，把 host 侧插件清单以 remote 服务形式供 settings 页查询。

## 6.12 acp —— 自动化专用 Agent Client Protocol 服务器

`packages/acp/acp`（4 个源文件）是**纯自动化协议面**：在 stdio 上跑 JSON-RPC 的 ACP 服务器，把 harness 的生命周期翻译成 ACP wire 词汇（initialize / tool 调用 / 会话事件），供**外部自动化编排器**（如驱动 dsh 跑评测的测试框架）无 UI 地驱动 agent。它不做任何产品决策——输出端是"automation-only"的窄面（代码注释原文），与 UI 的富交互面刻意分开。

关键机制是 **inflight 结算账本**：工具调用的返回不是"谁先注册谁先回"，而是按请求 id 记账、按会话事件序列结算——`content.ts` 负责把助手消息的 content 块（text/tool-call）与 ACP 的 content 类型互译（`packages/acp/acp/src/content.ts`，本次 release 新增），保证 `reasoning` 等块类型在双向映射中不丢字段。**设计点**：acp 只做"协议翻译 + 生命周期桥"，真正的 agent 世界（session/工具/沙箱）全部来自 `ctx.agents` 等既有服务——它是外表（surface）家族里最"薄"的一员。

## 6.13 sdk —— 跨进程 stdio JSON-RPC 三件套

`sdk/protocol`、`sdk/client`、`sdk/server` 构成"把 dsh runtime 变成子进程服务"的完整协议栈：

**protocol**（`src/` 四个文件）是**换行分隔 JSON-RPC**（newline-delimited）传输层：消息前后缀 `\n`，一次读一行、JSON.parse 一帧；线程安全的**写锁**保证并发调用方不会把两个帧拼在一起。它定义了 `rpc/` 里 request/response/notification 的类型词汇与错误码。

**server** 是插件形态的服务端：`sdk/server` 以 Cordis 插件挂进 runtime，把 `process.stdin/stdout` 变成 RPC 分发器——任何 `ctx.xxx` 服务都可以注册成可调用的 RPC method（register 表驱动，动态可扩）。

**client**（`packages/sdk/client/src/client.ts`，类名 `HarnessClient`）是 TS 侧客户端：`spawn()` 拉起 runtime 子进程 → `initialize` 握手 → 返回带方法绑定的句柄。它驱动**同一个单文件 exe 运行时**（与 Python SDK 共用），因此"Node 程序里嵌一个 dsh runtime"与"Python 程序里嵌一个 dsh runtime"走的是同一条 stdio 协议——这就是第 7 章 python/sdk 的基础。

## 6.14 typert —— 模型驱动的 TypeScript 代码生成四件套

typert（Typert Remote Protocol）解决的问题很特别：**让模型的类型反射不依赖编译器**。四个包分工：

```text
typert/protocol  —— Remote 元数据与 provider 协议（编译无关）
typert/registry  —— 运行时注册表：生成的包反射 + Zod schema
typert/generator —— TS 项目分析器 + 模型驱动的 artifact 生成器
typert/loader    —— Loader 集成：生成产物的挂载
```

**generator** 的管线（`discover → analyze → emit → validateExport`）：先用 TS 的 AST 工具**发现**项目里的公开类型，**分析**其依赖图，然后**emit** 成"反射元数据 + Zod schema"产物（模型可执行、编译器无关），最后 `validateExport` 校验产物导出面与源码一致——**生成物漂移在构建期即报错**。产物注册进 `registry` 后，任意运行时都能按名字查类型的 Zod schema 或元数据（如 `TypertLookupMap` 的 `agent`/`session` 查找，见第 3 章）。

它的消费场景贯穿全仓：`api/remotes` 用 typert 把宿主服务暴露成远端可调用的类型安全 API；`client` 的 RPC 面、`session-projection` 的 schema 都挂在这套反射体系上。一句话：**typert 让"类型"变成了可序列化、可查询、可校验的运行时数据**。

## 6.15 examples —— 三种可运行 demo

`examples/` 的每个子目录自带 `cordis.yml`，通过根 `examples/package.json` 的**联合 workspace 成员**解析插件（`workspace:*` 走 `exports→lib`）：

| demo | 形态 | 演示点 |
| --- | --- | --- |
| `acp-agent` | ACP 自动化服务器 app | agent spine + JSONL 持久化 + ACP transport，stdout 跑 JSON-RPC bin |
| `headless-agent` | `agent-spine-demo` 的顶层运行形态 | 默认无 executor/无 UI 的 agent spine：fallback 会话标题、provider 路由重试、可选持久化 |
| `jsonrpc-agent` | stdio 单命令 | 用真实 Loader 启动外部 Cordis 配置，跑 SDK 的 JSON-RPC 协议 |

**注意区分两层 examples**：顶层 `examples/`（acp-agent / headless-agent / jsonrpc-agent / mcp-memory / web-cordis / web-schedule）是**可运行 demo**——每个子目录自带 `cordis.yml`，通过根 `examples/package.json` 的**联合 workspace member** 解析插件（`workspace:*` 走 `exports→lib`），专为真实 Loader 冒烟（§6.16 loader-smoke）而存在，不是构建目标（tsdown 的显式 glob 排除它们）；`packages/examples/`（`acp-demo` / `agent-spine-demo` / `jsonrpc-demo`）则是**demo app 的包形态**——并入 workspace 的正式包，有自己独立的 `package.json` 与 src，供开发者当作"app 骨架"照抄。

它们是"零装配跑一个 dsh agent"的最短路径，也是 `loader-smoke` 测试的目标（src 模式用 tsx 直启 TS 源码、lib 模式走 built `exports` 模拟安装消费者，`DSH_EXAMPLE_MODE=lib` 切换，见 6.16）。

## 6.16 test-support —— 测试基础设施六件套

```text
acp-snapshot            ACP 测试套件：子进程启动器 + 快照场景 harness + 输出 normalizer
agent-loop-testkit      测 concrete agent loop 的共享前置装配
client-runtime          jsdom 插槽测试运行时（真 Cordis Context + SlotRegistry + web-react）
llm-mock-server         OpenAI 兼容 HTTP/SSE 故障注入服务器
llm-replay              Replay LLM：用录制会话 JSONL 重构模型 chunk
loader-smoke            无 key 真 Loader 示例 smoke：模式感知启动解析
```

**llm-mock-server** 是 24 项行为故障的**可编程 SSE 服务器**（`--seed` 复现随机、`--api-key` Bearer 校验、`--listen-delay-ms` 模拟不可用期、`--sequence` 顺序行为）：

```ts
// llm-mock-server/src/cli.ts —— 故障行为枚举（摘录）
'partial_eof', 'partial_disconnect', 'stall', 'malformed_json', 'malformed_event',
'wrong_content_type', 'rate_limit', 'server_error', 'service_unavailable',
'auth_error', 'invalid_request', 'context_overflow', 'quota_exceeded', 'success',
'reasoning_success', 'tool_call_success', 'max_tokens', 'slow_success', 'random',
```

LLM 恢复测试（transport 故障 / 协议畸形 / 语义空响应三类）全部由它注入。

**llm-replay** 实现 `LlmAdapter` 短路 `llm/stream`，用**录制会话**的 `assistant/chunk` 事件重构每个模型调用脚本；`throw`/`hang` 场景因日志无法单独重建而要求显式覆盖：

```ts
export type ReplayEntry =
  | { kind: 'chunks'; chunks: StreamChunk[] }
  | { kind: 'throw'; chunks: StreamChunk[]; message: string; code: string }
  | { kind: 'hang'; readyFile?: string }   // hang = 写 readyFile 后等待取消
```

**loader-smoke** 的模式感知启动解析是"零构建 dev 路径"的关键：

```ts
export const EXAMPLE_MODE_ENV = 'DSH_EXAMPLE_MODE'
export function resolveExampleMode(raw: string | undefined = process.env[EXAMPLE_MODE_ENV]): ExampleMode {
  switch (raw) {
    case undefined: case '': case 'src': return 'src'
    case 'lib': return 'lib'
    default: throw new Error(...)
  }
}
```

`src` 模式走 tsx 直启 TS 源码（经 tsconfig `paths` 解析 workspace 包），`lib` 模式走 built `exports`——CI 设 `DSH_EXAMPLE_MODE=lib` 模拟真实安装消费者。

## 6.17 本章小结

客户端与协议层的统一结构是**"物理拓扑 → 逻辑封装 → 消费面"**：connection 把 HTTP/WS 的非对称拓扑封装成 generation 循环，runtime 把帧流投影成会话树，ui-* 把会话树渲染成可操作界面；协议面（acp / sdk / typert）则把同一套 runtime 以"自动化 JSON-RPC / 跨进程 stdio / 类型反射"三种形态暴露出去。**同一内核，N 种外表**——这是第 1 章"Agent Runtime 平台"定位在工程上的最终落点。
