# DeepSeek Harness 白皮书（Whitepaper）

本项目（deepseek-ai/deepseek-harness）的**结构化代码解析白皮书**，以静态 HTML 呈现，专为 GitHub 阅读与离线浏览设计：

- **零 JS 依赖**：架构图是纯 CSS 盒子图、代码高亮是构建期 Pygments 生成——GitHub 安全预览（禁脚本）下也能完整渲染；
- **逐包逐代码段**：约 200 个包，每包给出定位、核心抽象（真实签名）、关键代码段（真实摘录 + 逐段讲解）；
- **配套文档**：仓库根目录的 `DEEPSEEK_HARNESS_CODE_HANDBOOK.md` 是同内容的单文件 Markdown 版。

## 目录结构

```
whitepaper/
  index.html         # 首页：架构总览 + 章节导航
  styles.css         # 全部页面的共享样式
  chapters/          # 生成的每章 HTML（自包含、互链）
  src/               # 章节源文件（Markdown，含 <!--FIG key--> 图占位）
  diagrams.py        # CSS 图生成器（20 张架构图）
  build.py           # 构建管线：markdown → 高亮 HTML
```

## 本地构建

```bash
# 依赖：python3 + markdown + pygments
pip install markdown pygments

cd whitepaper
python build.py            # 构建全部章节 + index.html
python build.py 03-core    # 只构建某章
```

## 添加内容

1. 编辑 `src/<章>.md`（或新增章节并在 `build.py` 的 `CHAPTERS` 表注册）；
2. 在需要图的位置写 `<!--FIG key-->`，`key` 在 `diagrams.py` 的 `FIG` 表里注册；
3. `python build.py` 重新构建。

代码摘录规范：必须来自仓库真实源码并标注文件路径（如 `packages/core/agent-loop/src/agent.ts:172`）；讲解保持"做什么 → 为什么 → 边界情况 → 关联"四段式。

## 章节清单

| 章 | 内容 |
| --- | --- |
| 1 | 仓库总览：Agent Runtime 平台、规模、技术栈、五个核心机制 |
| 2 | 工程入口与启动链路（bin.ts → profile-boot → boot → bundle） |
| 3 | packages/core：scope/session/system-prompt/tools/agent/agent-loop |
| 4 | 模型与数据服务层（llm/存储/持久化/投影/遥测/守卫钩子） |
| 5a/5b | 能力层：执行与进程域 / 协作、子智能体与工作流 |
| 6 | 客户端、宿主、扩展与 SDK（web shell/双流连接/acp/typert） |
| 7 | 原生与 Python 层（landlock-run、python sdk） |
| 8 | 工程化设施（scripts/测试金字塔/构建发布） |
| 9 | 核心设计模式总结与阅读路径 |

生成基准 commit：`99f6f02fec`（dsh-0.1.0-rc.7）。