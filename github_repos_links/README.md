# GitHub 账户仓库列表采集

获取某个 GitHub 用户或组织下的全部公开代码仓库，输出每个仓库的**名称、
创建/更新时间、网页链接**等信息。

## 原理

脚本调用 GitHub 官方 REST API：

```text
GET https://api.github.com/users/<account>/repos?per_page=100&page=1&type=owner&sort=updated
```

接口每页最多返回 100 条。脚本自动翻页直到取完，然后整理为统一字段，
并支持按更新时间、创建时间、最后推送时间或名称排序。

GitHub 的仓库地址可以直接由 API 返回的 `html_url` 得到，例如：

```text
https://github.com/unitreerobotics/unitree_ros
```

## 安装

```bash
pip install -r requirements.txt
```

## 使用

```bash
python github_repos_links.py unitreerobotics                    # 终端表格
python github_repos_links.py unitreerobotics --format urls      # 每行一个链接
python github_repos_links.py unitreerobotics --format json -o repos.json
python github_repos_links.py unitreerobotics --format csv  -o repos.csv
python github_repos_links.py unitreerobotics --format tsv  -o repos.tsv
python github_repos_links.py unitreerobotics --sort name        # 按名称 A-Z
python github_repos_links.py unitreerobotics --sort created --direction asc
python github_repos_links.py unitreerobotics --exclude-forks    # 不包含 fork
python github_repos_links.py https://github.com/unitreerobotics
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `account` | 用户名/组织名，也支持 `@name` 或主页 URL |
| `--format` | `auto` / `table` / `urls` / `json` / `csv` / `tsv` |
| `-o, --output` | 输出文件；不指定则打印到终端 |
| `--sort` | `updated`（默认）/ `created` / `pushed` / `name` |
| `--direction` | `asc` / `desc`；默认 `name` 为升序，其余为降序 |
| `--exclude-forks` | 不输出 fork 仓库，默认包含 |
| `--timeout` / `--retries` | 请求超时与重试次数 |
| `--token` | API token；建议改用环境变量，避免出现在命令历史中 |

`tsv` 格式每行为：

```text
更新时间<TAB>仓库名称<TAB>仓库链接
```

## 在代码中调用

```python
from github_repos_links import (
    get_all_repos,
    get_repo_names,
    get_repo_urls,
    get_repo_update_times,
)

repos = get_all_repos("unitreerobotics")
for repo in repos:
    print(repo["name"], repo["updated_at"], repo["html_url"])

names = get_repo_names("unitreerobotics")          # 名称列表
urls = get_repo_urls("unitreerobotics")            # 链接列表
times = get_repo_update_times("unitreerobotics")   # {链接: 更新时间}
```

`get_all_repos` 的常用参数：

```python
repos = get_all_repos(
    "unitreerobotics",
    include_forks=False,   # 排除 fork
    sort="created",        # updated / created / pushed / name
    direction="asc",       # 默认 name 升序，其余降序
    timeout=20,
    retries=4,
)
```

每个仓库条目包含：

| 字段 | 说明 |
| --- | --- |
| `id` | 仓库数字 ID |
| `name` | 仓库名称 |
| `full_name` | `账户名/仓库名` |
| `html_url` | 仓库网页链接 |
| `description` | 仓库简介 |
| `created_at` | 创建时间，ISO 8601 UTC |
| `updated_at` | 最近更新时间，ISO 8601 UTC |
| `pushed_at` | 最近推送时间；空仓库可能为空字符串 |
| `language` | 主要语言 |
| `stars` / `forks` | Star 数 / Fork 数 |
| `fork` / `archived` | 是否 fork / 是否已归档 |
| `default_branch` | 默认分支 |
| `visibility` | `public` 或 `private` |
| `license` | 许可证标识或名称 |

## API 配额与访问范围

- 本脚本使用的 `/users/<account>/repos` 接口只列出**公开仓库**，不包括私有仓库。
- 未登录时 GitHub API 每小时限制 60 次请求；本脚本每次翻页只消耗 1 次。
- 设置 `GITHUB_TOKEN` 或 `GH_TOKEN` 后配额通常为每小时 5000 次：

```bash
export GITHUB_TOKEN=ghp_xxxxxxxx
python github_repos_links.py unitreerobotics
```

- token 主要用于提高请求配额；即使设置 token，也不能借此读取他人的私有仓库。
- 账户不存在、token 失效或配额耗尽时，脚本会给出中文错误提示并返回退出码 1。
