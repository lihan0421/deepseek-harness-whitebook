> 通读全仓后，六个反复出现的模式构成了这个系统的"语法"。本章把它们归纳成可迁移的心智模型，并给出按图索骥的阅读路径。

## 9.1 六个核心设计模式

<!--FIG pattern-map-->

### 模式一：Seam 三角 —— 抽象契约 / 具体实现 / 策略与工具

这是全仓最普遍的形态。以文件系统为例：

| 角色 | 包 | 内容 |
| --- | --- | --- |
| 抽象 seam | `packages/fs/fs` | `FileSystem` 抽象服务（`ctx.fs`）、`FsError`/`FsTarget`/`FsWriteIntent` 词汇表、能力事件 |
| 实现包 | `fs-local` / `fs-sandbox` / `fs-e2b` | 宿主机内核 / per-call 围栏 / 远端 E2B 世界 |
| 策略包 | `fs-observation-policy` | read-before-edit 版本守卫 |
| 工具包 | `tool-fs` / `tool-fs-search` / `tool-str-replace-editor` | 模型面对接：schema、展示、沙箱升级编排 |

推开到每个域（shell、subprocess、sandbox、storage、web、subagent、workflow…）都是同一结构。**识别一个域 = 找到 `ctx.xxx` 注入点 + 它的 `*-local` 实现 + 它的 `tool-*` 消费方。**

### 模式二：日志即事实 —— append-only 事件源 + 派生一切

会话日志是唯一事实来源（第 3 章）。派生链：

```
事件日志（turn/*, step/*, user/assistant/tool/*, request/*）
  ├─ surface 折叠 → 模型可见消息历史
  ├─ token-meter 折返 → token 用量与上下文压力
  ├─ session-stats 折返 → 计数与墙钟时间
  ├─ title 折叠 → 会话标题（findLast）
  ├─ telemetry 投影 → OTel 记录
  └─ replay → 确定性回归测试
```

**规则**：写不改写；观察者订阅 `session/event` / 响应 `session/flush`；一切派生必须是纯折叠（同一输入同一输出），所以 replay 可以信任日志重放。

### 模式三：作用域隔离 —— 一个进程里多个 agent 互不干扰

`dsh-scope`（3.1）的 `ScopeKey` 对象身份 + 父子链：注册视图向下继承、事件准入向上延伸。全局注册默认对全可见，agent 内注册只对自己可见，agent 销毁时 scope 卸载即回滚。**代价是注册必须走 `ScopedLayers.effect`（返回 disposer），这是所有 register/restrict/guard/section 的统一接口。**

### 模式四：扩展点 = Cordis 事件 + mode —— 决策点全部可插拔

四种 mode 构成全部扩展语义：

| mode | 语义 | 代表事件 |
| --- | --- | --- |
| emit | 广播，不等待结果 | `agent/created`、`agent/status`、`session/event` |
| waterfall | 返回值是下一个的输入，可改写 | `agent/pre-step`、`agent/request`、`tools/pre-execute`、`system-prompt/assemble` |
| serial | 严格顺序，可 veto / 追加动作 | `agent/turn-stopping` |
| parallel | 并行等待全部 | `session/flush` |

agent 生命周期的每个关键决策都是一个可踢的扩展点：**step 进不进、请求怎么发、失败怎么恢复、回合何时关**。插件的组合能力来自"谁都能监听，谁都能改写"。

### 模式五：配置即代码 —— Profile/Bundle/Patch 补丁栈

一切能力是 profile 里的"行"（第 2 章）：bundle 层（base/web-app/headless）→ profile 用户层 → home 层 → `--patch` 覆盖。三个纪律：**顺序不可破坏**（越后越压）、**补丁对象按次克隆**（防热重载引用污染）、**空根配置每次重写**（防 Loader 写回烤进合成行）。能力不是 import 进来的，是作为一行行配置挂到树上的——这也是"插件卸载即回滚"的自然结果。

### 模式六：守卫严于放行 —— fail-closed 的全面纪律

最保守的假设贯穿全仓：

- **沙箱**：landlock-run 的 ruleset 未强制 → 不 exec（fail-closed）；Windows ACL 后端"child is NEVER spawned unrestricted"；
- **工具守卫**：guard 单调（只能拒绝不能强放行）；`run_code` 名字无条件保留；
- **隐私**：`DSH_TELEMETRY_DISABLED` 任何非空值都关闭；anonymous-user-id 绝不从 hostname/网络派生；
- **数据**：seed 事件逐条白名单校验、旧格式显式拒绝；附件字节级校验；
- **权限**：tool 定义可见（catalog）≠ 可执行（authority 运行时校验）；
- **错误**：拒绝原因以结构化错误码传给模型（`FS_SANDBOX_DENIED`、`TOOL_TIMEOUT`…），而非散文。

## 9.2 按图索骥：推荐阅读路径

**第一阶段（2 小时）**：第 1 章 → 第 2.4.2 节（headless 最小驱动器）→ 第 3.6 节（ReactLoopAgent）。建立"最小可运行心智模型"。

**第二阶段（半天）**：第 3 章其余部分 + 第 4 章 llm/session 域。理解请求链路与持久化。

**第三阶段（按需）**：第 5 章（能力层，选自己关心的域）→ 第 6 章（客户端）→ 第 7 章（原生）。

**验证理解的方式**：读每一个 `ctx.xxx` 注入点，回答三个问题——①谁实现它？②谁消费它？③它的事件谁在听？能答上这三个问题，这个域就通了。

## 9.3 归档对照

本白皮书是 `DEEPSEEK_HARNESS_CODE_HANDBOOK.md`（单文件 Markdown 版）的结构化 HTML 深化版。两版均为 commit `99f6f02fec` 起生成；仓库根目录另有早期五份专题文档（PROJECT_MANUAL / STARTUP_SEQUENCE / SOURCE_READING / CORE_AND_PLUGIN_LIFECYCLE / CORE_CODE_LEVEL，即 `DEEPSEEK_HARNESS_PROJECT_MANUAL.md` 等五个文件），内容已被本白皮书并入并超越。