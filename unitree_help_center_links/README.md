# 宇树帮助中心文档链接采集

获取 <https://serviceconsole.unitree.com/#/help>（中文）和
<https://global-serviceconsole.unitree.com/#/help>（英文）帮助中心里的全部文档链接。

## 原理

帮助中心是 Vue 单页应用，直接抓 HTML 只能得到一个空壳。页面使用的公开接口是：

```text
GET https://robot-api.unitree.com/doc?space=help&locale=zh
GET https://robot-api.unitree.com/doc?space=help&locale=en
```

接口返回完整目录树（栏目 + 文章）。每个节点的 `updateTime` 字段就是页面
“更新时间”显示的时间。脚本深度优先遍历整棵树，按页面路由规则拼接链接：

```text
https://serviceconsole.unitree.com/#/help/<path>
https://global-serviceconsole.unitree.com/#/help/<path>
```

## 安装

```bash
pip install -r requirements.txt
```

## 使用

```bash
python unitree_help_center_links.py                          # 终端表格（含更新时间）
python unitree_help_center_links.py --format urls            # 纯链接，每行一个
python unitree_help_center_links.py --format json -o help.json
python unitree_help_center_links.py --format csv  -o help.csv
python unitree_help_center_links.py --format tsv  -o help.tsv  # 更新时间<TAB>链接
python unitree_help_center_links.py --sort updated           # 按更新时间从新到旧
python unitree_help_center_links.py --articles-only          # 只保留文章，不含栏目
python unitree_help_center_links.py --locale en              # 英文帮助中心
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--locale` | `zh`（默认）或 `en` |
| `--format` | `auto` / `table` / `urls` / `json` / `csv` / `tsv` |
| `-o, --output` | 输出文件；不指定则打印到终端 |
| `--sort` | `default`（页面目录顺序）/ `updated`（更新时间从新到旧） |
| `--articles-only` | 只输出叶子节点（文章），不包含栏目页 |
| `--timeout` / `--retries` | 请求超时与重试次数 |

## 在代码中调用

```python
from unitree_help_center_links import get_document_links, get_document_urls

links = get_document_links(locale="zh")
for item in links:
    print(item["updated_at"], item["title"], item["page_url"])

urls = get_document_urls(locale="zh")          # 只要链接字符串
newest = get_document_links(locale="zh", sort_by="updated", articles_only=True)
```

每个条目包含：

| 字段 | 说明 |
| --- | --- |
| `locale` | 语言 |
| `section` | 一级栏目 |
| `title` | 文档标题 |
| `path` | URL 中的文档标识 |
| `breadcrumb` | 祖先栏目列表 |
| `directory` | 完整目录路径 |
| `level` | 目录层级，0 为一级栏目 |
| `type` | `article`（文章）/ `category`（栏目） |
| `page_url` | 帮助中心网页链接 |
| `source_url` | 文档 Markdown 源文件（doc-cdn）链接 |
| `description` | 文档摘要 |
| `updated_at` | 更新时间，`YYYY-MM-DD HH:MM:SS`，来自接口 `updateTime` |
