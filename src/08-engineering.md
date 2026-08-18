# 8. 工程化设施

## 8.1 scripts 族：可审计的自动化分类账

根目录 `scripts/` 下有 149 个文件，绝大多数遵循**成对模式**：`scripts/xxx.ts` 实现 + `scripts/xxx.spec.ts` 回归测试（实测 46 个 `.spec.ts`；如 `archived-agent-notes`、`change-scope`、`clean`、`cordis-config-files`、`cordis-core-api`、`coverage-exempt`、`gen-client-catalog`、`package-invariants`、`paired-markdown-derivatives`、`run-gates`、`run-oxlint`、`translation-pairing` 等 30+ 对）。脚本不是一次性手工作业，而是被测试钉住的可维护代码。按职责可分为六族：

| 族 | 代表脚本 | 说明 |
|---|---|---|
| 构建发布 | `build-exe-for-python-sdk.ts`（+`-native-pty.ts`）、`build-python-release.py`、`publication-payload.ts`、`publish-npm-baseline.ts` | 产物打包、版本化发布、npm 基线核对 |
| 依赖约束 | `check-workspace-constraints.ts`、`rescope-vendor.ts`、`check-vendor-manifest.sh`、`check-macos-deployment-target.py`、`knip`、`publint` | workspace 内引用纪律、vendor 清单、死依赖、包面卫生 |
| 生成 | `gen-client-catalog` / `gen-config-catalog` / `gen-cordis-catalog` / `gen-cordis-api` / `gen-module-graph` / `gen-doc-graphs` / `gen-persistence-catalog` / `gen-scoped-events` / `gen-tool-catalog` / `gen-third-party-notices` / `gen-translation-brief` + `cordis-walk.ts` 扫描内核 | 从源码扫描生成文档/图/目录/第三方声明，产物进 git |
| 清理 | `clean.ts`、`archived-agent-notes.ts` | 构建产物清场、过期 agent note 归档（含 blob hash 校验） |
| 快照/迁移 | `migrate-packed-session-fixtures.ts`、`session-fixture-layout.ts`、`coverage-exempt.ts` | 测试快照夹具的迁移与布局，heavy 套件覆盖豁免清单 |
| 监护 | `verify-*` 一族（md-wrap / md-links / doc-refs / package-paths / package-invariants / dsh-package-licenses / config-source-ownership / mermaid / public-repository-links / doc-site-fragments）、`doc-typecheck.ts`、`run-gates.ts`、`ci-workflow.spec.ts`、`client-tsconfig.spec.ts` | 文档、包、配置、CI 工作流自身的声明式体检 |

恢复力来自"脚本即测试"与"文档即契约"：`run-gates.ts` 把所有 `check:ci:*` lane 组装成一个可本地重放的关卡序列，`ci-workflow.spec.ts` 静态断言 CI 工作流文件与 lane 清单一致——CI 配置漂移本身也会红。

## 8.2 构建链路：tsdown 双面 + pnpm workspace 白名单

根 `package.json` 的构建分两派（`DSH_BUILD_FACE`）：**host 面**走 `tsc -b tsconfig.host.json && tsdown --env.DSH_BUILD_FACE host`，**client 面**走 `tsc -b tsconfig.client.json && tsdown --env.DSH_BUILD_FACE client`，最后 `pnpm --filter @deepseek-ai/dsh-web-frontend run build` 产出浏览器应用。每个包自带 `tsdown.config.ts`（client 包是 `tsdown.client.ts`），typert 的 `typertPlugin` 作为 rolldown 插件在打包时把装饰器降级并**按 face 发出 Host-for-Client 产物**（见 §6.14）。

```jsonc
// package.json（根）—— 构建脚本即架构陈述
"build": "npm run build:lib && npm run build:web",
"build:lib:host": "tsc -b tsconfig.host.json && tsdown --env.DSH_BUILD_FACE host",
"build:lib:client": "tsc -b tsconfig.client.json && tsdown --env.DSH_BUILD_FACE client",
"build:web": "pnpm --filter @deepseek-ai/dsh-web-frontend run build"
```

依赖侧是 **pnpm workspace + overrides vendored + allowBuilds 白名单**三重约束（`pnpm-workspace.yaml`）：

```yaml
# pnpm-workspace.yaml —— 节选（packages/overrides/allowBuilds 三段；另有 linkWorkspacePackages、
# peerDependencyRules、minimumReleaseAgeExclude、patchedDependencies(node-pty patch) 等键未列出）
packages:
  - vendor/*            # vendored 框架源码（cordis、cosmokit、schemastery 等 9 个包）也是 workspace 成员
  - packages/*/*
  - native/landlock-run
  - native/landlock-run/packages/*   # landlock-run 的 N-API 矩阵（entry + linux-x64/arm64 预编译）
  - apps/*
  - website              # VitePress 文档站
  - examples             # 只解析依赖、不参与构建的 demo（见 8.2 下文）
  - python/sdk-runtime  # 单 exe 部署根：纯依赖清单，闭包即产物
overrides:
  '@deepseek-ai/cosmokit': 'link:vendor/cosmokit'     # 本地钉死 vendored 源码
  '@deepseek-ai/schemastery': 'link:vendor/schemastery'
allowBuilds:  # pnpm 10+ strictDepBuilds：未列出的 install 脚本 = 硬错误（默认拒绝）
  esbuild: true
  lefthook: true
  node-pty: true
  koffi: true
  node-addon-require-builtin: false
  '@google/genai': false    # 有脚本但都是 no-op，显式拒绝
  protobufjs: false
  '@deepseek-ai/dsh-subprocess-local@file:packages/subprocess/subprocess-local': true  # Python runtime 部署要恢复 node-pty helper 可执行位
```

`examples/` 以"只解析依赖、不参与构建"的方式加入 workspace（tsdown 的显式 glob 排除它们），使 demo 可以走真实包 `exports→lib` 解析而无需为 demo 构建。

<!--FIG build-pipeline-->

## 8.3 测试金字塔：六套 vitest 配置 + test-support 复用层

测试按六套配置分层（`vitest.config.ts` / `vitest.web.config.ts` / `vitest.e2e.config.ts` / `vitest.snapshot.config.ts` / `vitest.web-stress.config.ts` / `vitest.web.perf.config.ts`），共享 `vitest.shared.ts` 里的装饰器预转换插件（标准 TS 装饰器在 Vite parser 之前用 `ts.transpileModule` 降级）：

- **unit（默认）**：`vitest run`，纯 node，覆盖绝大多数包；`test:gui` 只跑 client+host。
- **web**：`test:web` 先 `build` 再测**已构建产物**（浏览器真身，jsdom/浏览器双跑），`DSH_SNAPSHOT=refresh` 重录快照。
- **e2e**：`vitest --config vitest.e2e.config.ts`，起真进程的端到端工作流（`e2e.yml` / `e2b-e2e.yml` 双流水线）。
- **snapshot**：`test:snapshot`（`DSH_SNAPSHOT=record` 录制 / `refresh` 重刷），acp 场景、web 构建产物都进快照钉死。
- **stress**：`test:web:stress`，llm-mock-server 随机故障谱高压。
- **perf**：`test:web:perf`，`DSH_SNAPSHOT=replay` 回放录制轨迹。

复用层是 `packages/test-support/` 六个包（§6.16）：`llm-mock-server` 提供 24 项行为故障谱，`llm-replay` 提供录制/回放，`acp-snapshot` 提供场景套件工厂，`agent-loop-testkit` 提供 agent 循环依赖挂载，`client-runtime` 提供测试 runtime，`loader-smoke` 提供模式感知启动解析——金字塔上层（e2e、快照、perf）全部站在同一套夹具上。`coverage-exempt.ts` 显式登记 heavy 套件在 `DSH_COVERAGE_EXEMPT_HEAVY` 下的豁免。

## 8.4 CI 双场：Linux 企业场 + Windows 原生场

`.github/workflows/` 15 条流水线构成双场格局。**主场 Linux**：`ci.yml` 的 enterprise 作业（static / coverage / consumers）跑在带 failover 池的 runner 上（`vm-backup` 池接管即故障切换，无需改工作流），每个兼容性契约（Node 版本矩阵）一条独立 hosted 作业；**Windows 场**：`windows-native` 作业保有完整原生内核清单，配套 `check:ci:windows-blocking / check:ci:windows-complete / check:ci:windows-observational` 三级门禁（`check:windows-wine` 用 wine 在 Linux 上预演 Windows 门禁），Node-pty 的 ConPTY、koffi 的 `MoveFileExW` 写穿发布这类平台行为只在真 Windows 上验证。门禁集中在 `pnpm run check:ci` 一个入口：

```jsonc
// package.json —— 门禁 lane 即 CI 作业清单（run-gates.ts 驱动）
"check:all": "tsx scripts/run-gates.ts check-all",
"check:ci": "tsx scripts/run-gates.ts ci-primary",
"check:ci:linux-primary": "tsx scripts/run-gates.ts ci-linux-primary",
"check:ci:static": "tsx scripts/run-gates.ts ci-static",
"check:ci:coverage": "tsx scripts/run-gates.ts ci-coverage",
"check:ci:snapshot": "tsx scripts/run-gates.ts ci-snapshot",
"check:ci:artifacts": "tsx scripts/run-gates.ts ci-artifacts"
```

配套专用流水线：`e2e.yml` + `e2b-e2e.yml`（E2B 沙箱端到端）、`sandbox.yml`（Landlock/bash 沙箱矩阵）、`landlock-run.yml` + `landlock-run-release.yml`（原生插件矩阵+发布）、`build-exe-for-python-sdk.yml`、`python-release.yml`、`release.yml`、`release-vendor.yml`、`pi-ai-provider-e2e.yml`（可选 LLM 后端 pi-ai 的端到端）、`docs-pages.yml`、`expected-filenames.yml`（文件名清单）、`issue-lifecycle.yml` / `issue-policy.yml`（issue 治理）。

## 8.5 规范化文件：AGENTS.md、tsconfig 分叉、docs i18n 三语

**AGENTS.md** 分层存在：根、`packages/`、`scripts/`、`native/landlock-run/` 各有自己的 AGENTS.md，向 agent（和人类）声明该层的不变量——例如 scripts/AGENTS.md（仅 3 行）声明 gate 脚本的调用纪律（pnpm shell-free、仓库相对 glob 规范化、平台适配留在各自 gate 内），examples/AGENTS.md 声明"只解析依赖、非构建目标"。

**tsconfig 分叉**是双面架构的类型系统投影：`tsconfig.json` 聚合 `tsconfig.host.json` 与 `tsconfig.client.json` 两个检查单元，因为**两侧在同一个 key 下合并 cordis Context（sessions、loader）却提供不同服务，一个程序无法同时看到两边**；重叠叶包（session/llm/tools/apiproxy 等）构建一次、由每侧的引用共享（`tsconfig.base.client.json` 从客户端视角约束浏览器纯度）。`tsconfig.host.json` 的注释原文：「Host aggregate (one of the two check units; see tsconfig.json) ... the two sides merge cordis Context under the same keys, one program cannot see both.」

**docs i18n 三语机制**：每个文档三件套 `*.md`（英文）+ `*.zh.md`（中文）+ `*.i18n.yaml`（配对一致性记录）；`CONTRIBUTING.i18n.yaml` 存两侧 git blob hash，编辑任一侧后须带另一侧并 `pnpm run verify-translation-pairing --write` 重录：

```yaml
# CONTRIBUTING.i18n.yaml —— 双语配对一致性凭据
CONTRIBUTING.md: 9f30e23a6d9567db7d6097cb82e481b16dda299e
CONTRIBUTING.zh.md: 35eb0b87fc4d9af11bef616039570dc5e6a1b309
```

中文与英文**平等权威**（不是翻译关系），hash 对不上就红。`gen-translation-brief.ts` / `translation-pairing.ts` / `paired-markdown-derivatives.ts` 是这套机制的生成与校验端。

## 8.6 发布流程：tag 门禁 + 双通道

npm 与 Python 双通道都采用 **tag 门禁 + 手工 dispatch + 全局串行**：

- **npm 通道**（`release.yml`）：manual dispatch 限定"**必须从 `dsh-v*` tag 触发**"（`Must run from a dsh-v* tag`），master 分支 + release 脚本读 tag 出包；发布作业串行化共享的 dist-tag 状态，`release-vendor.yml` 单独处理 vendor 包。
- **Python 通道**（`python-release.yml`）：先复用 `build-exe-for-python-sdk.yml` 构建单文件 exe 与 wheel，`REF_TYPE=tag && REF_NAME=python-v$REPOSITORY_VERSION` 硬校验（`Publication must run from tag python-v$REPOSITORY_VERSION`），`twine check` + 双 environment 门禁（`pypi-runtime` 发布 runtime wheel，`pypi` 发布主包），公共发布全局串行、dry-run 隔离。
- **原生通道**（`landlock-run-release.yml`）：`release:bump → commit → assemble-prebuilds → verify → pack → publish → verify-packed-install` 七步脚本链（`native/landlock-run/package.json`），linux-x64/arm64 预编译矩阵随 npm 发布。

## 8.7 本章参考命令

以下命令全部取自根 `package.json` 与 `pnpm-workspace.yaml`（仓库要求 `pnpm@11.7.0`，见 `packageManager` 字段）：

```bash
# 1. 安装依赖（pnpm 10 严格构建白名单 + vendored overrides 在此生效）
pnpm install

# 2. 跑默认单元测试（vitest，六套配置中最大的一层）
pnpm run test

# 3. 构建全部包（host 面 + client 面 + web 前端，产物被 web/snapshot/perf 测试依赖）
pnpm run build

# 4. 跑浏览器层测试（先构建再测已构建产物；DSH_SNAPSHOT=refresh 可重录快照）
pnpm run test:web

# 5. 跑完整门禁序列（= CI 主 lane 的本地可重放版本，含 static/coverage/snapshot/artifacts/consumers）
pnpm run check:ci

# 可选：端到端（起真进程）、快照、压力
pnpm run test:e2e
pnpm run test:snapshot
pnpm run test:web:stress
```