# -*- coding: utf-8 -*-
"""Build the DeepSeek Harness whitepaper: markdown src -> static HTML chapters.

Usage:  python build.py            (build all chapters + index.html)
        python build.py 03-core    (build one chapter only)

Pipeline:
  1. read src/<ch>.md
  2. replace <!--FIG key--> markers with generated CSS diagram markup
  3. python-markdown render (pygments-highlighted code, tables, TOC)
  4. wrap in shared template (topnav, prev/next, footer)
  5. write chapters/<ch>.html   |   index.html generated from CHAPTERS table
"""
from __future__ import annotations

import html
import re
import sys
from pathlib import Path

import markdown

from diagrams import FIG

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
OUT = ROOT / "chapters"

# (file_stem, 章节号, 标题, 一句话描述)
CHAPTERS = [
    ("01-overview", "1", "仓库总览：Agent Runtime 平台", "定位、规模、技术栈与五个核心机制"),
    ("02-entry", "2", "工程入口与启动链路", "apps/cli → profile-boot 补丁栈 → boot 挂载 → bundle 三件套"),
    ("03-core", "3", "packages/core：Agent Runtime 心脏", "scope / session / system-prompt / tools / agent / agent-loop 逐包代码级解析"),
    ("04-services", "4", "模型与数据服务层", "llm / 凭证设置 / 存储 / spill / 压缩 / 会话持久化 / 投影 / 遥测 / 目标调度 / 守卫钩子"),
    ("05a-capabilities-exec", "5a", "能力层（一）：执行与进程域", "fs / shell / subprocess / terminal / sandbox / mcp / web / lsp / code-runtime / e2b"),
    ("05b-capabilities-collab", "5b", "能力层（二）：协作、子智能体与工作流", "skill / interaction / workflow / subagent / preset / util / workspace"),
    ("06-client", "6", "客户端、宿主、扩展与 SDK", "web shell / React UI / 双流连接 / host / extensions / acp / sdk / typert"),
    ("07-native-python", "7", "原生与 Python 层", "landlock-run（C11 沙箱启动器）与 python SDK"),
    ("08-engineering", "8", "工程化设施", "scripts / 测试金字塔 / 构建发布 / 规范化文件"),
    ("09-patterns", "9", "核心设计模式总结", "六个贯穿全仓的模式与阅读路径"),
]

MD = markdown.Markdown(
    extensions=[
        "fenced_code",
        "tables",
        "toc",
        "attr_list",
        "sane_lists",
        "codehilite",
    ],
    extension_configs={
        "codehilite": {
            "guess_lang": False,
            "css_class": "codehilite",
            # Inline light-theme token colors (xcode), so pages render readable
            # in any environment (GitHub safe preview, offline) without shipping
            # a separate Pygments CSS file.
            "noclasses": True,
            "pygments_style": "xcode",
        },
        "toc": {
            "permalink": False,
        },
    },
)


def render_body(text: str) -> tuple[str, list]:
    # 先替换图占位符，再做 markdown 渲染
    def repl(m):
        key = m.group(1).strip()
        if key not in FIG:
            print(f"  !! unknown FIG marker: {key}", file=sys.stderr)
            return f"<!-- unknown FIG:{key} -->"
        return FIG[key]
    text = re.sub(r"<!--\s*FIG\s+([\w-]+)\s*-->", repl, text)
    MD.reset()
    body = MD.convert(text)
    toc = []
    for tok in MD.toc_tokens:
        toc.append((tok.get("level"), tok.get("id"), tok.get("name").strip()))
    return body, toc


def check_fences(path: Path) -> list[str]:
    """Warn if the markdown source has unbalanced code fences (a col-0 opener
    with no col-0 closer — typically an indented closer line)."""
    text = path.read_text(encoding="utf-8").splitlines()
    depth = sum(1 for line in text if re.match(r"^```", line))
    return [f"  !! {path.name}: odd number of fence lines ({depth})"] if depth % 2 else []


def render_chapter(idx: int) -> Path:
    stem, no, title, desc = CHAPTERS[idx]
    src = SRC / f"{stem}.md"
    if not src.exists():
        print(f"  !! missing source {src}")
        return OUT / f"{stem}.html"
    for warn in check_fences(src):
        print(warn)
    print(f"  building {stem} ...")
    body, toc = render_body(src.read_text(encoding="utf-8"))

    toc_html = ""
    if toc:
        items = []
        for lv, tid, name in toc:
            if lv <= 2:
                items.append(
                    f'<li class="toc-l{lv}"><a href="#{tid}">{html.escape(name)}</a></li>'
                )
        toc_html = '<details class="tocbox" open><summary>本页目录</summary><ul>' + "".join(items) + "</ul></details>"

    pv = CHAPTERS[idx - 1] if idx > 0 else None
    nx = CHAPTERS[idx + 1] if idx < len(CHAPTERS) - 1 else None
    prev_html = f'<a href="{pv[0]}.html">← 第{pv[1]}章 {pv[2]}</a>' if pv else "<span></span>"
    next_html = f'<a href="{nx[0]}.html">第{nx[1]}章 {nx[2]} →</a>' if nx else "<span></span>"

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>第{no}章 {title} · DeepSeek Harness 白皮书</title>
<link rel="stylesheet" href="../styles.css">
</head>
<body>
<nav class="topnav">
  <a href="../index.html">🏠 首页</a>
  <span class="crumb">第{no}章 · {title}</span>
  <span style="flex:1"></span>{prev_html}
  <span style="width:14px"></span>{next_html}
</nav>
<div class="container"><main class="page">
<h1><span class="sec-no">第{no}章</span>{title}</h1>
<div class="small-note" style="margin-bottom:18px">{desc}</div>
{toc_html}
{body}
<hr>
<div style="display:flex;justify-content:space-between;font-size:.9rem">
  {prev_html}
  {next_html}
</div>
</main></div>
</body>
</html>
"""
    out = OUT / f"{stem}.html"
    out.write_text(page, encoding="utf-8")
    return out


def build_index() -> Path:
    cards = []
    for stem, no, title, desc in CHAPTERS:
        cards.append(
            f'<a class="chapter-card" href="chapters/{stem}.html">'
            f'<div class="cc-no">第 {no} 章</div><div class="cc-title">{title}</div>'
            f'<div class="cc-desc">{desc}</div></a>'
        )
    hero_arch = FIG["repo-architecture"]
    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeepSeek Harness 白皮书</title>
<link rel="stylesheet" href="styles.css">
</head>
<body>
<div class="container">
<div class="hero">
  <h1>DeepSeek Harness 白皮书</h1>
  <div class="tagline">Agent Runtime 平台 · 全量逐代码段解析（219 个正式包 · 7.7 万行代码）</div>
  <div class="chiplist">
    <span class="chip">commit 99f6f02fec · dsh-0.1.0-rc.7</span>
    <span class="chip">TypeScript monorepo · Cordis 插件框架</span>
    <span class="chip">49 个 packages 分类</span>
    <span class="chip">event-sourced session</span>
    <span class="chip">seam 三层模式</span>
  </div>
</div>
{hero_arch}
<h2 style="margin-top:36px">章节导航</h2>
<div class="chapter-grid">
{"".join(cards)}
</div>
<div class="index-note">
  <p><b>阅读建议</b>：先读第 1 章建立整体认知，第 2 章了解启动链路；第 3 章是核心（Agent runtime 心脏），之后按兴趣跳跃。
  每章的 <code>&lt;!--FIG key--&gt;</code> 架构图均为纯 CSS 静态图，可在 GitHub 安全预览与离线环境正常显示；代码块由 Pygments 构建期高亮，不依赖任何 JS。</p>
  <p><b>配套文档</b>：一份 309KB 的单文件 Markdown 版 <code>DEEPSEEK_HARNESS_CODE_HANDBOOK.md</code> 也位于仓库根目录；本白皮书是其结构化 HTML 深化版。</p>
  <p>生成于 2026-08-18 · 基于 <code>git rev-parse HEAD</code> 对应 commit。</p>
</div>
</div>
</body>
</html>
"""
    out = ROOT / "index.html"
    out.write_text(page, encoding="utf-8")
    return out


def main() -> None:
    OUT.mkdir(exist_ok=True)
    targets = sys.argv[1:]
    if targets:
        for t in targets:
            idx = next((i for i, c in enumerate(CHAPTERS) if c[0].startswith(t)), None)
            if idx is not None:
                render_chapter(idx)
    else:
        for i in range(len(CHAPTERS)):
            render_chapter(i)
    build_index()
    print("index.html rebuilt")


if __name__ == "__main__":
    main()