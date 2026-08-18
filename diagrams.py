# -*- coding: utf-8 -*-
"""CSS diagram builders for the DeepSeek Harness whitepaper.

Figures are pure static HTML/CSS boxes (no JS) so they render on GitHub's
safe HTML preview and in any browser offline. Each figure is registered in
FIG with a key; content markdown references it with `<!--FIG key-->` and
build.py replaces the marker with the generated figure markup.
"""

def box(title, sub=None, cls="a"):
    sub_html = f'<span class="db-sub">{sub}</span>' if sub else ""
    return f'<span class="dbox dbox-{cls}"><span class="db-title">{title}</span>{sub_html}</span>'


def row(*boxes):
    return f'<div class="drow">{"".join(boxes)}</div>'


def edge(label=None, down=True):
    arrow = '<span class="el" style="border-top-color:var(--accent)"></span>' if down else \
            '<span class="el" style="border-bottom:10px solid var(--accent);border-left:7px solid transparent;border-right:7px solid transparent;border-top:none"></span>'
    lab = f'<span class="elab">{label}</span>' if label else ""
    return f'<div class="dedge">{arrow}{lab}</div>'


def step(title, body=None, cls="a"):
    b = f'<span class="ds-title">{title}</span>'
    if body:
        b += f" {body}"
    return f'<div class="dstep ds-{cls}">{b}</div>'


def flow_steps(*steps):
    return "".join(f'<div class="dflow">{s}</div>' + edge() for s in steps)


def fig(title, inner):
    return f'<div class="fig"><p class="fig-title">{title}</p>{inner}</div>'


def sides(left_html, right_html, gap_label=None):
    lab = f"<div class='dedge'><span class='el' style='border-right:10px solid var(--accent);border-top:7px solid transparent;border-bottom:7px solid transparent;border-left:none'></span><span class='elab'>{gap_label}</span></div>" if gap_label else ""
    return f'<div class="dsides"><div class="ds-col">{left_html}</div>{lab}<div class="ds-col">{right_html}</div></div>'


# ---------------------------------------------------------------------------
# Figure registry
# ---------------------------------------------------------------------------
FIG = {}

FIG["repo-architecture"] = fig(
    "全仓分层架构：外表 → 启动 → 运行时核心 → 能力层 → 实现/协议",
    row(box("apps/cli & web", "dsh 命令 · Web 装配", "d"), box("examples/*", "acp / headless / jsonrpc demo", "d")) +
    edge("外层装配") +
    row(box("boot/app-boot · boot/cmdline", "启动胶水 · fail-loud · HMR", "d")) +
    edge("profile/bundle/patch 补丁栈") +
    row(box("packages/core", "scope · session · system-prompt · tools · agent · agent-loop", "a")) +
    edge("能力 seam 注入 ctx.*") +
    row(box("能力 seam", "llm · fs · shell · subprocess · sandbox · spill · storage · web · subagent · workflow · …", "b")) +
    edge("实现包 / 策略包 / 工具包") +
    row(box("*-local · *-sqlite · *-e2b", "本地 / 持久化 / 远端沙箱实现", "e"), box("*-policy · guard · hooks", "策略与守卫", "c")) +
    row(box("sdk / acp / api / typert", "跨进程协议面", "e"), box("client/*, host/*", "Web 宿主与 React UI", "e"))
)

FIG["patch-stack"] = fig(
    "Profile 补丁栈：越往下越先应用，越往上优先级越高",
    "<div class='dstack'>" +
    row(box("--patch 覆盖层 + 遥测开关", "命令行 overlay，最高优先级", "c")) +
    edge("覆盖") +
    row(box("$DSH_HOME/cordis.patch.yml", "机器级用户层（所有 profile 生效）", "d")) +
    edge("覆盖") +
    row(box("profile/cordis.patch.yml", "profile 级用户层", "d")) +
    edge("覆盖") +
    row(box("dsh.profile.bundles 各层", "base → web-app / headless 的补丁行", "b")) +
    edge("打底") +
    row(box("cordis.yml 空根配置 []", "每次启动重写，防止写回污染", "a")) +
    "</div>"
)

FIG["boot-sequence"] = fig(
    "dsh 启动时序（apps/cli → profile-boot）",
    flow_steps(
        step("bin.ts · parseDshArgs", "readVersion() → mode=profile → 动态 import", "a"),
        step("loadLayeredEnv('dsh')", "环境变量分层快照 LaunchEnvironmentSnapshot", "b"),
        step("prepareProfile()", "healProfilesModuleFallback → loadProfile → 重写 cordis.yml=[]", "b"),
        step("composeProfile()", "bundles + user layers + overlays + telemetry 开关", "d"),
        step("boot() 挂载插件树", "provide(launchEnv) · provideCmdline · fail-loud · 信号接管", "c"),
        step("watchUserPatches + HMR", "配置级热重载（web 组合禁用模块级 hmr）", "e"),
    )
)

FIG["agent-phases"] = fig(
    "ReactLoopAgent 三相位状态机（idle / maintenance / running）",
    "<div class='dstack'>" +
    row(box("idle", "lastTurn", "a")) +
    edge() +
    row(box("running", "abort · turn · step · wakeRequested", "b")) +
    edge("turn 结束 / 无 pending") +
    row(box("idle", "lastTurn = turn", "a")) +
    "</div>" +
    "<p class='small-note' style='margin-top:10px'>maintenance 相位对外映射为 idle；每个 running/maintenance 相位持有自己的 AbortController，cancel 只 abort 当前相位，驱动器开下一轮前换新 controller。</p>"
)

FIG["turn-flow"] = fig(
    "一次 turn 的 step 循环（agent-loop/turn() → step() → executeToolCalls()）",
    flow_steps(
        step("turn/start 事件入日志", "turn = phase.turn + 1", "a"),
        step("preStep()：claim inbox + 装配 prompt", "systemPrompt.assemble → agent/pre-step waterfall → 注入复用上下文", "a"),
        step("user/message 事件入日志", "surfaceOp: append", "a"),
        step("buildRequest() → llm.stream()", "deriveMessages 派生历史 · agent/request waterfall · preparedCall 绑定 adapter", "b"),
        step("块级流式消费", "assistant/chunk 逐块入日志 → BlockAssembler → assistant/message(sourceEventSeqs)", "b"),
        step("有 tool-call？", "无 → completed 结束 step", "e"),
        step("executeToolCalls()", "exclusive 屏障 / parallel 池 · tool/call+tool/result 事件 · concludesTurn ?", "c"),
        step("agent/turn-stopping (serial)", "nextStep 空且 turnEnds → 关闭 turn（可被 steer() 推翻）", "d"),
        step("turn/end 事件", "reason: completed / error / aborted / max-tokens / blocked", "c"),
    )
)

FIG["tool-pipeline"] = fig(
    "工具执行管线：pre-execute(waterfall) → guard(单调) → 执行 → post → result",
    "<div class='dstack'>" +
    row(box("tools/pre-execute", "waterfall · 可改写输入/拒绝", "d")) +
    edge("通过") +
    row(box("guard 单调守卫", "任何 guard 可拒，无 guard 可强放行", "c")) +
    edge("通过") +
    row(box("scheduler 执行", "exclusive / parallel · per-call 沙箱 · timeout· signal", "b")) +
    edge("结果") +
    row(box("tool/result 事件 + 展示", "concludesTurn? · spill 替换 · 结果上下文进下一步 inbox", "a")) +
    "</div>"
)

FIG["scope-tree"] = fig(
    "scope 树：注册视图向下继承，事件准入向上延伸",
    "<div class='dstack'>" +
    row(box("全局 scope（根）", "全局工具 / prompt section / 监听者", "d")) +
    edge("ScopeKey: agent-A") +
    row(box("agent-A scope", "agent 内注册的工具 / 事件", "a"), box("agent-B scope", "agent 内注册的工具 / 事件", "a")) +
    edge("嵌套（fork 时）") +
    row(box("subagent-A1 scope", "子 agent 私有层", "c")) +
    "</div>" +
    "<p class='small-note' style='margin-top:10px'>绑定关系存于 WeakMap（scopeParents），环检测后写入；谁 bind 谁拿到唯一 rebind 权限。</p>"
)

FIG["seam-triangle"] = fig(
    "Seam 三角：抽象契约 / 具体实现 / 策略与工具",
    sides(
        "<div class='dstack'>" +
        row(box("抽象 seam 包", "ctx.fs · ctx.shell · ctx.sandbox …\nService 契约 + 事件词汇", "a")) +
        edge() +
        row(box("实现包", "fs-local · bash-local · sandbox-local(policy?) · fs-e2b", "b")) +
        "</div>",
        "<div class='dstack'>" +
        row(box("策略包", "sandbox-policy · fs-observation-policy · spill-policy", "d")) +
        edge() +
        row(box("模型工具包", "tool-fs · tool-bash · tool-subagent …", "c")) +
        "</div>",
        "消费与约束",
    )
)

FIG["persistence-coordinator"] = fig(
    "Session 持久化：PersistenceBackend 原语 + Coordinator 通用层",
    "<div class='dstack'>" +
    row(box("Session（事件日志）", "append-only · session/flush 并行持久化", "a")) +
    edge("write-behind 批量窗口") +
    row(box("PersistenceCoordinator", "缓冲 · 序列化 · 游标 · 采纳 · torn-tail 修复 · LRU preparation", "b")) +
    edge("最小原语集") +
    row(box("PersistenceBackend<TornMarker>", "loadStored · readStoredRevision · append · torn tail 标记", "e")) +
    edge("两个后端") +
    row(box("JSONL", "zstd 可选 · readRaw 物理字节 · revision=dev:ino:size…", "c"), box("SQLite", "torn marker=seq 起点 · store_id 身份 · 支持 RawArtifacts=false", "c")) +
    "</div>"
)

FIG["telemetry-pipeline"] = fig(
    "会话遥测管道：捕获 → 脱敏 → 交接 OTel",
    flow_steps(
        step("session/event 热路径", "SessionTelemetryBackend.emit() 非阻塞入队", "a"),
        step("ledger / ops 双通道", "ops 无 event.seq 身份，绝不冒充账本行", "d"),
        step("session-telemetry/record 瀑布", "脱敏只作用于导出副本，canonical 日志永不改写", "b"),
        step("OTel 交接", "LoggerProvider + BatchLogRecordProcessor + OTLP/HTTP，参数 verbatim passthrough", "e"),
    )
)

FIG["sandbox-policy"] = fig(
    "per-call 沙箱策略决策：显式 grant → 会话事件折叠 → 部署默认",
    flow_steps(
        step("调用发起（bash / fs 写 / terminal spawn）", "沙箱可感知的每次能力调用", "a"),
        step("sandboxPolicy.resolve()", "三级优先级：显式 grant > 会话 sandbox/mode 折叠 > 部署默认", "b"),
        step("完全指定的 SandboxExecutionPolicy", "provider 不补默认、工具层不猜上下文", "d"),
        step("执行 / 被拒", "内核或围栏拒绝 → 结构化错误码（FS_SANDBOX_DENIED…）", "c"),
        step("单次加宽重试", "sandbox_permissions + justification → ctx.approval 批准 → 同命令重试一次", "e"),
    )
)

FIG["subagent-backends"] = fig(
    "subagent seam：named-provider registry 与五类后端",
    "<div class='dstack'>" +
    row(box("ctx.subagents", "subagent_run / tool-subagent · named provider 注册表", "a")) +
    edge() +
    row(box("in-process spawn/fork", "共享 in-process-driver，同一 ctx.agents 上跑子 agent", "b"),
        box("dsh-sdk", "stdio JSON-RPC 驱动子进程 runtime", "b"),
        box("ACP", "Agent Client Protocol 子进程", "b")) +
    row(box("claude-code", "官方 Agent SDK 一次性后端", "b"),
        box("codex", "官方 app-server 协议后端", "b")) +
    "</div>"
)

FIG["workflow-worker"] = fig(
    "workflow：模型写的 JS 编排脚本在 worker 线程执行",
    "<div class='dstack'>" +
    row(box("tool-workflow", "模型提交 orchestration script + args", "a")) +
    edge() +
    row(box("ctx.workflowEngine", "标签+载荷 双向协议 · JSON 投影桥接", "b")) +
    edge() +
    row(box("worker_threads.Worker", "脱离宿主事件循环执行 · 能力调用经桥接回宿主", "c")) +
    edge() +
    row(box("workflow/* 事件", "结果投影回会话日志", "e")) +
    "</div>"
)

FIG["connection-duplex"] = fig(
    "浏览器 ↔ 宿主双流拓扑：HTTP-up / WebSocket-down",
    "<div class='dsides'>" +
    "<div class='ds-col'>" +
    row(box("浏览器（client/web）", "ConnectionController · generation loop", "a")) +
    edge() +
    row(box("上行 HTTP /api", "RPC 请求 · 160MiB 上限", "b"), box("下行 WS 两流", "mux 帧流 · host 帧流 · downlink only", "b")) +
    "</div>" +
    "<div class='ds-col'>" +
    row(box("宿主（client/connection 插件）", "webserver 注册 · handleMux/handleHost · 逐帧 JSON.stringify", "c")) +
    "</div>" +
    "</div>"
)

FIG["bootwebshell"] = fig(
    "bootWebShell 两阶段启动（client/web）",
    flow_steps(
        step("阶段一：模块系统", "loader holding · __DSH_BOOT__ 模块表 seed · 增量 dsh.client 扫描", "a"),
        step("骨架与总装", "AppShell / AppFrame · slot 注册", "b"),
        step("阶段二：依赖解析", "SlotRegistry · SessionRuntime · useInvoke 桥", "b"),
        step("AppRoot gate", "所有依赖就绪后放行渲染", "c"),
        step("应用插件装配", "ui-* 插件逐行挂载", "e"),
    )
)

FIG["slot-tree"] = fig(
    "前端 Slot 系统：SlotMap 声明合并 + 运行时注册树",
    "<div class='dstack'>" +
    row(box("SlotMap", "声明合并：slots.xxx 类型表（编译期）", "e")) +
    edge() +
    row(box("SlotRegistry（client/runtime）", "register → injection → effect 注销级联", "a")) +
    edge() +
    row(box("ui-* 组件", "createSlotRenderer · SnapshotSelectorHook · uSES bridge", "b")) +
    "</div>"
)

FIG["landlock"] = fig(
    "landlock-run：自限制后 exec（ruleset 跨 execve 继承）",
    flow_steps(
        step("landlock-run --ro --rw -- <argv>", "--probe 探测内核强制情况", "a"),
        step("安装 Landlock ruleset", "白名单语义：--ro 读+执行，--rw 全访问，其余全拒", "b"),
        step("fail-closed 检查", "ruleset 未强制 → 非零退出且不 exec", "c"),
        step("exec 目标命令", "ruleset 跨 execve 继承，子孙进程全部受限", "d"),
    )
)

FIG["python-threads"] = fig(
    "Python SDK HarnessClient 线程模型（同步 API + 后台 reader）",
    "<div class='dstack'>" +
    row(box("调用方线程", "call() → 注册 id → 阻塞取 _responses[id]", "a")) +
    edge("stdin 写入（_write_lock 保证消息原子）") +
    row(box("runtime 子进程", "newline-delimited JSON-RPC 服务端", "b")) +
    edge("stdout 读取") +
    row(box("reader 线程", "按 id 分发响应 · 通知进订阅队列 · 事件流", "c")) +
    "</div>"
)

FIG["build-pipeline"] = fig(
    "工程化流水线：写码 → 静态检查 → 测试 → 构建 → 发布",
    flow_steps(
        step("lefthook 钩子", "lint（oxlint）· 快速 spec", "a"),
        step("CI（GitLab + GitHub）", "类型检查 · knip · 全量 vitest（unit/web/e2e/snapshot/stress）", "b"),
        step("scripts/* 校验族", "workspace 约束 · vendor 清单 · cordis 配置 · bundle 纯净性", "d"),
        step("tsdown 构建", "dist/lib · apps/cli/lib bin", "e"),
        step("发布", "release branch + rc tag · python sdk 单文件 exe", "c"),
    )
)

FIG["event-derive"] = fig(
    "日志即事实：一切派生都是从事件日志重放的纯折叠",
    "<div class='dstack'>" +
    row(box("Session 事件日志", "turn/* · step/* · user/assistant/tool/* · request/*\nappend-only · 不可变 · 白名单信封", "a")) +
    edge("同一份日志，多个纯折叠消费者") +
    row(box("surface 折叠", "→ 模型可见消息历史", "b"),
        box("token-meter 折返", "→ token 用量与上下文压力", "b"),
        box("session-stats", "→ 计数与墙钟时间", "b")) +
    row(box("title 折叠", "→ 会话标题（findLast）", "b"),
        box("telemetry 投影", "→ OTel / 遥测记录", "b"),
        box("replay", "→ 确定性回归测试", "b")) +
    "</div>"
)

FIG["compaction-flow"] = fig(
    "焦点压缩：surface 上的替换 + 影子价格记账",
    "<div class='dstack'>" +
    row(box("压缩前日志", "旧 user/assistant 回合 · 工具结果 · request/header", "a")) +
    edge("compaction/start 上锁（log-only）") +
    row(box("token-meter 压力触发 / 显式 /compact", "compaction-basic：摘要指令作为 FINAL user message（复用 KV cache）", "d")) +
    edge("shadowedRange / shadowedSeqs 记账") +
    row(box("compaction/summary 事件", "摘要 LLM 调用 facts：provider/model/maxTokens/usage（可重建）", "c")) +
    edge("surface 替换") +
    row(box("压缩后日志", "checkpoint user/message（<compacted-summary>）+\n被遮蔽区间 shadowedSeqs（prune 影子价格扣减）", "b")) +
    "</div>"
)

FIG["subagent-flow"] = fig(
    "子代理消息流：父 agent 通过 ctx.subagents 派生子进程/进程内 agent",
    "<div class='dstack'>" +
    row(box("父 Agent（inbox 驱动）", "tool-subagent / subagent_run 调用", "a")) +
    edge("named-provider registry 选后端") +
    row(box("in-process spawn/fork", "同进程 ctx.agents 上跑子 agent（共享 driver）", "b"),
        box("dsh-sdk / ACP", "stdio JSON-RPC 子进程 runtime", "b"),
        box("claude-code / codex", "官方 CLI 子进程", "b")) +
    edge("子 agent 消息通过 continuation 回传") +
    row(box("父 Agent inbox 回收", "send_message / interrupt_agent / list_agents 全局工具", "c")) +
    "</div>"
)

FIG["ui-slot-tree"] = fig(
    "前端 slot 渲染树：AppRoot → AppFrame → 声明槽 → 组件",
    "<div class='dstack'>" +
    row(box("AppRoot（闸门）", "依赖全部激活后才放行渲染", "d")) +
    edge() +
    row(box("root 槽（内置先验声明）", "ui-layout 的 AppFrame 占据", "a")) +
    edge("声明四个子槽") +
    row(box("sidebar", "会话树 · 工作区 · 设置入口（occupant 体系）", "b"),
        box("conversation", "chat 节点链 · input dock/overlay · 视图切换（chat/trajectory）", "b"),
        box("details / shell.overlay", "详情面板与全局浮层", "b")) +
    edge("ui-* 插件按 slots.inject 声明挂载（顺序无关）") +
    row(box("ui-sidebar · ui-workspace · ui-settings-* · ui-goal · ui-jobs · ui-model-selection …", "每个组件一个槽位注册 + locale 字典 + uSES 快照消费", "c")) +
    "</div>"
)

FIG["pattern-map"] = fig(
    "六个核心设计模式构成系统语法",
    "<div class='dstack'>" +
    row(box("① Seam 三角", "抽象契约/实现/策略工具", "a"), box("② 日志即事实", "append-only 事件源 + 派生", "b")) +
    row(box("③ 作用域隔离", "注册向下继承/事件向上延伸", "c"), box("④ 扩展点=事件+mode", "emit/waterfall/serial/parallel", "d")) +
    row(box("⑤ 配置即代码", "profile/bundle/patch 补丁栈", "e"), box("⑥ 守卫严于放行", "fail-closed · 单调拒绝 · 默认关", "c")) +
    "</div>"
)