# 7. 原生与 Python 层

## 7.1 native/landlock-run —— self-restrict-then-exec 的 Landlock 启动器

`native/landlock-run` 是独立的原生 workspace（`@deepseek-ai/node-addon-landlock-run-workspace`），Linux 构建产物是**独立可执行的 launcher**（`native/landlock-run/packages/entry/src/main.c`，仅 298 行，`main()` + `execvp`，非可加载的原生插件）；`packages/entry` 的 JS seam（`src/index.ts`）按平台 `require.resolve` 解析 `@deepseek-ai/node-addon-landlock-run-<platform>-<arch>` 预编译包（linux-x64 / linux-arm64，static musl），再以子进程（`spawnSync`）执行二进制并解析其 probe 输出——launcher 与 JS seam 的 CLI 契约随包族一起版本化。它的机制一句话可以概括：**先自我限制，再 exec 被包装的命令**——ruleset 在 `execve` 之后被继承，所以被包装的命令及其全部子进程都处于 Landlock 约束之下，而调用方进程自身不受影响。CLI 契约刻意镜像了 `bwrap` runner 的 argv 形状（`landlock-run [--ro <path>]... [--rw <path>]... -- <argv>...` 与 `landlock-run --probe`），使 executor 可以无缝把 sandbox 实现从 bubblewrap 换成内核原生 Landlock。

C11 无库审计面是最值得注意的设计：Landlock 没有 libc 包装器，所以三个 syscall 号直接硬编码（`__NR_landlock_create_ruleset 444` / `add_rule 445` / `restrict_self 446`，post-2011 统一 syscall 表在所有架构上一致），路径解析、argv 解析、错误报告全部手写，依赖面为零：

```c
/* packages/entry/src/main.c — Landlock UAPI 本地定义，不依赖 <linux/landlock.h> */
struct landlock_path_beneath_attr {
  uint64_t allowed_access;
  int32_t parent_fd;
} __attribute__((packed));
#define LL_FS_REFER       (UINT64_C(1) << 13) /* ABI 2 */
#define LL_FS_TRUNCATE    (UINT64_C(1) << 14) /* ABI 3 (ABI 4 只加了 TCP 位) */
#define LL_FS_IOCTL_DEV   (UINT64_C(1) << 15) /* ABI 5 */
#define MAX_ABI 5L
```

fail-closed 纪律贯穿三处：① 内核不支持/禁用 Landlock 时（`ENOSYS`/`EOPNOTSUPP`）**绝不无限制 exec**，直接退出；② `--ro/--rw` 的根路径打不开时拒绝启动（"silently narrowing the granted set would be safe, but running with a profile the caller did not get is not worth the ambiguity"）；③ 所有启动器致命错误打印 `landlock-run: <message>` 并退出码 **125**——一个被包装命令几乎不会使用的码，executor 借此把"启动器失败"与"命令失败"区分开：

```c
/* packages/entry/src/main.c — restrict_self：ABI 协商 + no_new_privs + 施加规则集 */
static int restrict_self(const struct cli *cli, int *partial) {
  long abi = syscall(__NR_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
  if (abi < 0) return fail(NOT_ENFORCED_MESSAGE, NULL);   /* fail CLOSED，绝不 exec 无限制 */
  *partial = abi < MAX_ABI;
  uint64_t handled = fs_mask_for_abi(abi < MAX_ABI ? abi : MAX_ABI);
  ...
  if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) return fail("landlock ruleset error", strerror(errno));
  if (syscall(__NR_landlock_restrict_self, ruleset_fd, 0) != 0) return fail(...);
  return 0;
}
```

`--probe` 是 executor 的功能探针：在一个短命进程里真实构建并施加"最大规则集"（对 `/` 只读），只有真正 restriction 成功了才回报 `landlock: fully enforced` / `landlock: partially enforced (older ABI)`——`--version` 式检查会漏过"有 syscall 但拒绝执行"的内核，实际限制是唯一诚实的信号。主流程在 `restrict_self` 成功后立即 `execvp(cli.command[0], cli.command)` 并只在此失败时返回错误。

<!--FIG landlock-->

## 7.2 python/sdk 的 HarnessClient —— 两线程 + 结算账本的同步 JSON-RPC 客户端

`python/sdk/src/deepseek_harness/client.py` 是纯标准库实现的**同步** JSON-RPC 客户端：`subprocess.Popen` 拉起 SDK runtime 可执行文件，stdin 写请求、stdout 读响应、stderr 读诊断。线程模型围绕一个关键事实设计——**queue.Queue 线程安全，所以请求方线程可以阻塞等自己的响应，reader 线程只负责往里放**：

```python
# python/sdk/src/deepseek_harness/client.py
class HarnessClient:
    def __init__(self, config: HarnessConfig | None = None) -> None:
        self._lock = threading.Lock()            # 生命周期守卫：start/close 互斥
        self._write_lock = threading.Lock()      # 串行化 stdin 写入（整帧原子）
        self._responses: dict[str, queue.Queue[JsonValue | BaseException]] = {}  # request_id → 等待队列
        self._session_parents: dict[str, str] = {}  # 子会话 → 父会话（subagent 血统）
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
```

`_responses` 是"inflight 结算账本"：`request()` 先注册 `request_id → Queue`，持 `_write_lock` 向 stdin 写一整帧，然后 `waiter.get()` 阻塞；`_reader_thread`（`dsh-runtime-reader`，daemon）解析一行 JSON，按 `id` 命中队列放入结果或异常并 `pop` 注销。`close()` 时 `_fail_waiters` 把所有悬挂队列注入 `TransportClosedError`，已注册的 `session/notification` 订阅经 `_notification_subscribers` 分发。`_session_parents` 支撑 subagent 血统：spawn 时记录 `child_id → parent_id`，会话状态查询沿父链上溯，客户端因此不需要维护会话树，只有一张扁平映射。

三把锁的分工边界：`_write_lock` 保证**请求帧不交错**（多线程并发 `session_prompt` 不会写出半帧）；`_lock` 只保护生命周期（双线程同时 `start()` 只 spawn 一个进程）；reader 线程只写队列、请求线程只读队列，dict 访问全部落在单线程段内。整体是"无共享、传队列"的同步桥接模型。

<!--FIG python-threads-->

## 7.3 api.py —— Session.run 与 final_response 派生

`python/sdk/src/deepseek_harness/api.py` 把裸客户端包装成会话语义。`Session.run()` 的循环完全由通知流驱动：先 `subscribe_session_notifications` 建立订阅，发 `session_prompt`，然后**等第一个 `agent/inbox/spliced` 回执**（按 `message_id` 匹配插入的消息，证明输入已进入收件箱），再持续收集 `session.event` 直到收到 `session.status == idle`——idle 是 turn 结束的权威信号，不靠超时猜测：

```python
# python/sdk/src/deepseek_harness/api.py
            received = False
            while True:
                notification = subscription.next()
                if not received:
                    if not _is_inbox_receipt(notification, self.id, message_id):
                        continue
                    received = True
                collect(notification)
                if (notification.method == "session.status"
                        and notification.payload.get("sessionId") == self.id
                        and notification.payload.get("status") == "idle"):
                    break
        return RunResult(session_id=self.id,
                         final_response=final_response(events),
                         finish_reason=finish_reason(events), ...)
```

`final_response` 是**派生而非存储**：倒序遍历事件流，取最后一个 `assistant/message` 事件中 content 里所有 `type == "text"` 块拼接——即"助手最后说出的话"：

```python
def final_response(events: list[JsonObject]) -> str:
    for event in reversed(events):
        if event.get("type") != "assistant/message":
            continue
        content = ...  # data.message.content 或 data.content，须为 list
        parts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "".join(parts)
    return ""
```

`finish_reason` 同理取最后一个 `turn/end` 的 `data.reason.kind`，缺字符串 kind 时抛 `SdkProtocolError`——派生失败必须响亮，不能静默返回 None。`models.py` 是一组小数据类：`Notification` / `IncomingRequest`（`@dataclass(slots=True)`）承载订阅分发的对象，`ServerInfo` / `InitializeResponse` 是 pydantic `BaseModel` 用于 `initialize` 握手校验。`errors.py` 是四层异常族：`HarnessError`（基类）→ `TransportClosedError` / `SdkProtocolError` / `JsonRpcError`，分别对应进程死亡、协议违约、对端错误帧。

## 7.4 python/sdk-runtime —— 单文件 exe 打包链路

`python/sdk` 发布的是**随附的 runtime 可执行文件**而非解释器代码：`scripts/build-exe-for-python-sdk.ts` 用 `@yao-pkg/pkg@6.21.0` 的 `--sea` 单文件模式，把 `dsh-jsonrpc-agent-pkg` 这个纯依赖闭包打成 `dist-exe/dsh-jsonrpc-agent-pkg`（`DEFAULT_NODE_RANGE = 'node24'`——SEA 模式要求 Node ≥ 22）：

```ts
// scripts/build-exe-for-python-sdk.ts —— 构建常量即部署契约
const DEPLOY_ROOT_PACKAGE = 'dsh-jsonrpc-agent-pkg'   // 闭包清单：其依赖定义 exe 内容
const ENTRY_BIN = 'node_modules/@deepseek-ai/dsh-sdk-jsonrpc-demo/lib/packaged-bin.js'
const PKG_SPEC = '@yao-pkg/pkg@6.21.0'                // 钉死版本，可复现构建
const PYTHON_RUNTIME_DIR = 'python/sdk-runtime/src/deepseek_harness_runtime/runtime'
```

关键点是 **whole-tree assets**：Cordis 的运行时裸包导入（`require('cordis')` 等）是 pkg 静态分析看不见的，所以先把 `node_modules` 闭包按清单整体搬进 staged 目录（symlink-free）再交给 pkg；`python/sdk-runtime/hatch_build.py`（hatchling build hook）与 `platforms.json` 协作，在隔离的 wheel 构建里校验 `tag → executable` 平台清单（linux-x64 / linux-arm64 / macos-arm64，**不含 Windows**）后随 wheel 分发，`HarnessClient._default_launch_args()` 按平台挑选对应可执行文件。构建/发布由 `python-release.yml` 与 `landlock-run-release.yml` 两条 CI 流水线把关（后者矩阵发布 linux-x64/arm64 预编译）。