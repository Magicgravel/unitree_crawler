# 宇树（Unitree）文档爬取工具

自动抓取宇树的三类公开文档，统一保存为带元数据的 Markdown：

| 数据源 | 地址 | 抓取方式 |
| --- | --- | --- |
| 文档中心 | <https://support.unitree.com/main/zh/> | 公开目录树接口 + doc-cdn 上的 Markdown 源文件 |
| 帮助中心 | <https://serviceconsole.unitree.com/#/> | 公开目录树接口 + doc-cdn 上的 Markdown 源文件 |
| GitHub | <https://github.com/unitreerobotics/> | 默认读取仓库首页 HTML 提取 README；可开启遍历文件树抓取全部 Markdown |

一条命令抓取全部内容：

```bash
pip install -r requirements.txt
python unitree_crawler.py
```

## 特性

- **直接保存原始 Markdown**：文档中心和帮助中心的每个目录节点都带有
  Markdown 源地址，脚本直接下载原文，不经过 HTML 转换，保留表格、提示块、
  代码块等格式。
- **自动发现文档**：复用 `unitree_doc_links/` 和
  `unitree_help_center_links/` 中的目录树采集器，无需手工维护链接。
- **GitHub 双模式抓取**：默认**完全不调用 GitHub API** —— 仓库列表从组织页
  HTML 读取，README 从仓库首页 HTML 提取，只抓最外层 `README.md`；加
  `--github-tree` 则调用 API 遍历文件树，抓取仓库内全部 `.md` / `.markdown`。
- **增量更新**：默认根据文档更新时间跳过已下载内容；内容未变化时不会重写
  文件。使用 `--force` 可强制全量重抓。
- **并发下载与失败重试**：文档并行下载，单篇失败不会中断整体任务。
- **YAML front matter**：每篇文档都带有标题、来源、更新时间、目录、原始链接
  等字段，方便全文检索和 RAG。
- **索引文件**：同时生成 `index.json` 和 `index.csv`，包含全部文档的元数据、
  文件路径、校验值和抓取状态。
- **GitHub 网络兜底**：遍历文件树时 raw 直连不可用会自动切换镜像，并支持
  `GITHUB_TOKEN` 提高 API 配额。

## 安装

```bash
pip install -r requirements.txt
```

依赖说明：

- `requests`：所有 HTTP 请求
- `PyYAML`：读取 `config.yaml`
- `beautifulsoup4` / `markdownify`：仅在文档源意外返回 HTML 时作为兜底转换

## 使用

### 抓取全部内容

```bash
python unitree_crawler.py
```

默认读取脚本同目录的 `config.yaml`，抓取中英文的文档中心、帮助中心以及
GitHub 仓库文档，输出到 `./output`。

### 只抓某类内容

```bash
# 只抓中文文档中心
python unitree_crawler.py --sources docs --locale zh

# 只抓帮助中心，中英文都抓
python unitree_crawler.py --sources help

# 只抓 GitHub，并且只抓指定仓库（默认只读取仓库首页 HTML 提取 README）
python unitree_crawler.py --sources github --github-repos unitree_sdk2_python,unitree_ros2

# 遍历仓库文件树，抓取仓库内全部 Markdown
python unitree_crawler.py --sources github --github-tree
```

### 先预览再抓取

```bash
python unitree_crawler.py --dry-run
python unitree_crawler.py --sources docs --locale zh --limit 10 --dry-run
```

`--dry-run` 只发现文档并打印计划文件，不下载文档、不生成 Markdown 和索引
（GitHub 文件树缓存可能仍会写入 `.cache/`，用于减少 API 请求）。

### 测试或少量抓取

```bash
# 每个数据源最多抓 20 篇
python unitree_crawler.py --limit 20

# 最多抓 5 个 GitHub 仓库
python unitree_crawler.py --sources github --github-max-repos 5
```

### 强制重新下载

```bash
python unitree_crawler.py --force
```

### 使用 GitHub token

默认模式**完全不调用 GitHub API**（仓库列表和 README 都从 HTML 读取），不会
遇到 API 配额问题，一般不需要 token。只有开启 `--github-tree`（遍历文件树）
时才会消耗较多 API 配额：

```bash
export GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxx
python unitree_crawler.py --sources github --github-tree
```

未登录时 GitHub API 每小时只能请求 60 次；遍历全部仓库的文件树会接近这个
额度。也可以把 token 写在 `config.yaml` 的 `github_token` 字段，或通过
`--github-token` 传入（不推荐，容易留在命令历史中）。

## 在代码中调用

```python
from unitree_crawler import UnitreeCrawler

crawler = UnitreeCrawler(
    sources=("docs", "help"),
    locales=("zh",),
    output_dir="./output",
)
exit_code = crawler.run()

# 只发现文档、不下载
tasks = crawler.discover()
for task in tasks[:10]:
    print(task.file)
```

`UnitreeCrawler` 的所有参数都是可选的，未指定的参数回退到 `config.yaml`。

## 输出结构

```text
output/
├── docs/
│   └── zh/
│       └── 通用人形机器人/
│           └── H1 SDK 开发指南/
│               ├── 关于 H1.md
│               └── 操作指南/
│                   └── 快速开始.md
├── help/
│   └── zh/
│       └── 产品使用/
│           └── Go2/
│               └── 最新遥控器按键.md
├── github/
│   └── unitree_sdk2_python/
│       ├── README.md
│       └── example/
│           └── g1/
│               └── readme.md
├── index.json
├── index.csv
└── .crawler_state.json
```

说明：

- 文档中心按“分组 / 文档 / 目录层级”保存；帮助中心按“栏目 / 子栏目”保存。
- GitHub 保留仓库内的原始相对路径。
- 标题中的 `/`、`?`、`*` 等非法文件名字符会替换为 `-`；同名文件会自动追加
  路径或序号区分。
- `.crawler_state.json` 是增量抓取状态。删除它后下次会重新检查并下载全部
  文档（已存在且内容相同的文件不会重复写入）。

## Markdown 元数据

每个文件的头部都有一段 YAML front matter：

```markdown
---
title: "关于 H1"
source: "docs"
locale: "zh"
group: "通用人形机器人"
space: "H1 SDK 开发指南"
path: "About_H1"
page_url: "https://support.unitree.com/home/zh/H1_developer/About_H1"
source_url: "https://doc-cdn.unitree.com/10/166/zh/10_166_zh"
updated_at: "2026-03-12 23:02:13"
---
```

GitHub 文档额外包含 `repo`、`repo_url`、`branch`、`file_path` 字段。
GitHub 没有单文件更新时间接口，因此 `updated_at` 使用仓库最后一次推送时间。

`index.json` 的结构：

```json
{
  "generated_at": "2026-11-16T20:00:00+08:00",
  "github_account": "unitreerobotics",
  "summary": {
    "docs": {"saved": 619, "skipped": 0, "empty": 0, "failed": 0, "total": 619}
  },
  "documents": [
    {
      "source": "docs",
      "locale": "zh",
      "title": "关于 H1",
      "page_url": "https://support.unitree.com/home/zh/H1_developer/About_H1",
      "file": "docs/zh/通用人形机器人/H1 SDK 开发指南/关于 H1.md",
      "sha256": "...",
      "status": "saved"
    }
  ]
}
```

`status` 取值：

| 状态 | 含义 |
| --- | --- |
| `saved` | 新写入或内容已更新 |
| `unchanged` | 内容与已有文件一致，未重写 |
| `skipped` | 增量状态命中，直接跳过下载 |
| `empty` | 文档源内容为空（帮助中心的栏目页常见） |
| `failed` | 下载失败，错误信息记录在 `error` 字段 |

对已有输出目录做子集抓取（例如只抓某个 GitHub 仓库）时，`index.json` /
`index.csv` 会保留仍然存在的历史条目，不会被本次子集运行覆盖。

## 配置文件

`config.yaml` 中的常用选项：

```yaml
github_url: https://github.com/unitreerobotics/
output_dir: ./output

sources: [docs, help, github]   # 抓取哪些数据源
locales: [zh, en]               # 抓取哪些语言
workers: 8                      # 并发下载数
timeout: 30                     # 单请求超时（秒）
retries: 4                      # 失败重试次数

github_include_forks: false
github_mirrors:
  - https://ghproxy.net/
github_traverse_tree: false        # 是否遍历仓库文件树抓取全部 Markdown
# github_token: ghp_xxx
# github_repos: [unitree_sdk2_python, unitree_ros2]
```

命令行参数优先于配置文件。特别注意：

- `doc_center_en` / `help_center_en` 设为 `null` 或删除后，对应英文站点会被跳过。
- `github_traverse_tree: false`（默认）时完全不调用 GitHub API：仓库列表从组织
  页 HTML 读取，README 从仓库首页 HTML 提取，只抓最外层 `README.md`。
- `github_mirrors` 只影响开启文件树遍历时 GitHub raw 下载和 Markdown 中相对
  图片地址的重写；文档中心与帮助中心使用宇树自己的 CDN，不需要镜像。
- GitHub 相对图片会解析成绝对地址。当前网络无法直连 raw 时，会自动重写成
  实际生效的镜像地址，保证图片能打开。

## 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--config PATH` | 配置文件路径 |
| `--sources docs,help,github` | 抓取的数据源 |
| `--locale zh,en,all` | 抓取语言 |
| `-o, --output-dir DIR` | 输出目录 |
| `--workers N` | 并发下载数 |
| `--timeout N` | 单请求超时秒数 |
| `--retries N` | 失败重试次数 |
| `--limit N` | 每个数据源最多抓 N 篇（测试用） |
| `--force` | 忽略增量状态，强制重新下载 |
| `--dry-run` | 只发现文档，不下载 |
| `--github-account NAME` | GitHub 账户名 |
| `--github-token TOKEN` | GitHub token |
| `--github-repos A,B` | 只抓指定仓库 |
| `--github-max-repos N` | 最多抓 N 个仓库 |
| `--github-forks` | 包含 fork 仓库 |
| `--github-tree` | 遍历仓库文件树抓取全部 Markdown（默认关闭，仅读 README） |
| `--github-mirror URL` | raw 镜像前缀，可重复 |
| `--github-exclude GLOB` | 排除仓库内路径，可重复 |
| `-v, --verbose` | 输出调试日志 |
| `-q, --quiet` | 不输出进度日志（仍输出汇总） |

## 常见问题

### 帮助中心有文档是空的

帮助中心的栏目节点（如“产品使用”“Go2”）本身可能没有正文，只用于跳转。
这类节点在索引中标记为 `empty`，不会生成空 Markdown 文件。

### GitHub API 返回 403 / 配额用尽

默认模式不调用 GitHub API，不会遇到配额问题。只有开启 `--github-tree` 时才会
消耗较多 API 配额，此时脚本会自动使用本地缓存的文件树，并对没有缓存的仓库
降级为只抓 `README.md`。设置 `GITHUB_TOKEN` 后重新运行即可补全：

```bash
export GITHUB_TOKEN=ghp_xxx
python unitree_crawler.py --sources github --github-tree
```

### GitHub 页面读取不到（默认模式）

默认模式需要能访问 `github.com` 的两个页面：组织仓库列表页
`https://github.com/orgs/<owner>/repositories`（枚举仓库）和仓库首页
`https://github.com/<owner>/<repo>`（提取 README）。如果该域名被网络阻断或超时，
会记录为抓取失败；此时可以改用文件树模式配合 raw 镜像：

```bash
python unitree_crawler.py --sources github --github-tree
```

> 注意：默认模式依赖 GitHub 网页的 HTML 结构（内嵌 JSON / 链接），GitHub 若
> 改版可能导致解析失效；如需稳定，请使用 `--github-tree` 走官方 API。

### raw.githubusercontent.com 连接被重置

`config.yaml` 中默认配置了 `https://ghproxy.net/` 镜像。直连失败后脚本会自动
切换过去。也可以配置其他镜像：

```yaml
github_mirrors:
  - https://ghproxy.net/
  - https://gh-proxy.com/
```

### 想重新抓取全部内容

```bash
python unitree_crawler.py --force
```

或者删除输出目录下的 `.crawler_state.json`。

## 项目结构

```text
unitree_crawler.py                         # 主爬虫：发现 → 下载 → 写 Markdown → 建索引
utils.py                                   # HTML → Markdown 兜底转换
config.yaml                                # 配置
unitree_doc_links/unitree_doc_links.py     # 文档中心目录树采集
unitree_help_center_links/unitree_help_center_links.py  # 帮助中心目录树采集
github_repos_links/github_repos_links.py               # GitHub 仓库列表采集
```
