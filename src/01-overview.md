> 本章回答三个问题：这个仓库**是什么**、**有多大**、**靠哪几个机制活**。读完你就能带着正确的心理模型进入后续所有章节。

## 1.1 一句话定位

DeepSeek Harness 不是"又一个聊天应用"，而是一个**可组合的 Agent Runtime 平台**：

- 以 **Cordis 插件树**（profile/bundle/patch 三层配置编排）作为运行时骨架；
- 以 **事件源（event-sourced）会话日志**作为唯一事实来源（single source of truth）；
- 以 **"抽象 seam + 具体实现 + 策略/工具"** 三层模式把每一项能力（文件系统、shell、沙箱、子代理、搜索…）做成可替换、可插拔、可被模型工具调用的服务；
- 同一套 runtime 同时支撑 **CLI、Headless 一次性任务、Web GUI、跨进程 SDK（stdio JSON-RPC）、ACP（Agent Client Protocol）自动化服务器** 等多种外表（surface）。

引用官方 README 的原话：它把"运行一个 agent 需要的一切"（会话、记忆、工具、安全、持久化、遥测）拆成可以任意拼装的乐高块。

<!--FIG repo-architecture-->

## 1.2 规模与结构

```
apps/           2 个应用装配：cli（dsh 命令）、web（浏览器端）
packages/       44 个分类，约 200 个包（packages/*/* 两级结构）
native/         landlock-run：Linux Landlock 沙箱启动器（C11，静态链接）
python/         sdk（Python 客户端）+ sdk-runtime（打包运行时）
docs/           架构与子系统文档（含 cookbook、cordis-api）
examples/       可运行 demo（acp-agent / headless-agent / jsonrpc-agent…）
scripts/        工程脚本（构建、校验、测试支撑）
website/        文档站（VitePress）
vendor/         vendored 框架包（cosmokit、schemastery）
patches/        pnpm 补丁（node-pty@1.2.0-beta.15 等）
```

代码量分布（src 源文件，以 `wc -l` 实测）：

| 域 | 行数 | 形态 |
| --- | --- | --- |
| packages/core/* | ~13.6K | 小而专：8 个包，每个 2~10 个源文件 |
| packages/client/* | ~5.5K + ui-* | ui-conversation 92 个源文件、ui-primitives 68 个 |
| packages/host/apiproxy | 42 个源文件 | 宿主侧最大的聚合插件之一 |
| 其余约 190 个包 | 各 2~12 个 | **"小而专"是普遍形态** |

## 1.3 技术栈

| 层 | 选型 |
| --- | --- |
| 插件框架 | `@schemastery/cordis`（vendored，fork 增强） |
| 配置 schema | `@schemastery/schemastery`（z 对象 schema，profile/patch 均由其校验） |
| 工具链 | TypeScript + pnpm workspace + tsdown 构建 + vitest 测试 |
| Lint/校验 | oxlint、knip（依赖去重）、lefthook（git hooks）、jscpd |
| 包命名 | 全部 `@deepseek-ai/dsh-*`（workspace:* 内部依赖） |
| 原生 | C11（landlock-run，musl 静态链接）、node-pty、@vscode/ripgrep |
| 数据后端 | JSONL（默认）、SQLite（搜索/持久化/键值）、OTel（遥测） |

`pnpm-workspace.yaml` 里有两行值得注意的 overrides：

```yaml
overrides:
  '@deepseek-ai/cosmokit': 'link:vendor/cosmokit'
  '@deepseek-ai/schemastery': 'link:vendor/schemastery'
```

**解析**：框架层（Cordis 的底层基座 cosmokit 与 schema 库 schemastery）被**锁死在仓库内 vendored 源码**上——不随上游漂移，全体插件共享同一份框架实现。这是 monorepo 稳定性的第一道锁。

## 1.4 五个必须理解的核心机制

### 机制一：Profile / Bundle / Patch 三层配置编排

`dsh` 的每种运行形态由 `dsh.profile.bundles` 声明的 bundle 层 + 用户 `cordis.patch.yml` + `--patch` 覆盖层叠加而成，整个插件树从"空根配置"（`[]`）上打补丁长出来。详见第 2 章。

<!--FIG patch-stack-->

### 机制二：作用域（scope）

`@deepseek-ai/dsh-scope` 用 `ScopeKey`（对象身份）给 Cordis 上下文"打标签"，使注册（工具、系统提示词 section）限定在某 agent 的 scope 内，事件（`agent/*`、`session/*`）按 scope 路由。这是"一个进程里多个 agent 互不干扰"的基础，详见 3.1。

### 机制三：会话即事件日志

所有经历（turn/step、user/assistant 消息、tool 调用与结果、request/header 等）以不可变事件追加写入 `Session`，模型可见历史由 surface 层**从日志派生**。持久化是插件侧职责（订阅 `session/event`、响应 `session/flush`）。详见 3.2。

### 机制四：Agent = 契约 + 循环实现

`packages/core/agent` 定义 `Agent` 接口、注册表与事件词汇；`packages/core/agent-loop` 提供唯一具体实现 `ReactLoopAgent`（turn → step → model call → tool execution 的驱动器）。详见 3.5~3.6。

### 机制五：Tools 是"执行管线"而非"函数表"

`tools/pre-execute`(waterfall) → guard（单调守卫）→ 执行 → result，支持并行调度、独占屏障、per-call 沙箱、超时、`concludesTurn` 语义与 Code Mode（把全部工具折叠为一个 `run_code` 工具）。详见 3.4。

## 1.5 一张图看分层依赖

```
apps/cli, apps/web（外表层）
  └─ boot/app-boot, boot/cmdline（启动胶水）
      └─ bundle/base, headless, web-app（profile 补丁层）
          └─ packages/core/*（agent/session/tools/system-prompt/scope/agent-loop）
              └─ 能力 seam（llm, fs, shell, subprocess, sandbox, spill, storage…）
                  └─ 实现包（*-local, *-sqlite, *-e2b…）+ 策略包（*-policy）+ 工具包（tool-*）
                      └─ 客户端/host 层（client/*, host/*）与协议层（sdk/*, acp, api, typert）
```

## 1.6 术语约定（全书通用）

- **seam（接缝）**：抽象服务契约包，以 `ctx.xxx` 注入（如 `ctx.fs`、`ctx.shell`），只定义词汇表与生命周期，不实现具体后端。
- **实现包**：seam 的具体后端（`fs-local`、`bash-local`）。
- **策略/工具包**：消费 seam 做策略决策或暴露给模型的 tool（`tool-fs`、`sandbox-policy`）。
- **scope（作用域）**：见机制二。
- **Cordis**：整个系统所基于的插件框架；profile 即一棵 Cordis 插件树。

> 后续章节中的代码引用均标注文件路径（如 `packages/core/agent-loop/src/agent.ts:172`），可用编辑器或 `git grep` 直接跳转核对；所有摘录与当前仓库 commit `99f6f02fec` 逐字一致。