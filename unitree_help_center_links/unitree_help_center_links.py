#!/usr/bin/env python3
"""获取宇树帮助中心（https://serviceconsole.unitree.com/#/help）的全部文档链接。

帮助中心是单页应用（SPA），直接请求 HTML 只能拿到一个空的 <div id="app">。
页面数据来自同一个公开 JSON 接口：

    GET https://robot-api.unitree.com/doc?space=help&locale=zh

接口返回整棵文档目录树：每个节点（栏目和文章）都有 path、name、url 等字段，
页面链接规则为：

    https://serviceconsole.unitree.com/#/help/<path>

英文站的规则相同，域名换成 https://global-serviceconsole.unitree.com。

脚本只依赖 requests，支持重试，并可导出 JSON / CSV / URL 列表。

用法示例：
    python unitree_help_center_links.py                          # 终端表格
    python unitree_help_center_links.py --format urls            # 纯链接，每行一个
    python unitree_help_center_links.py --format json -o help.json
    python unitree_help_center_links.py --format csv  -o help.csv
    python unitree_help_center_links.py --format tsv             # 更新时间 + 链接
    python unitree_help_center_links.py --sort updated           # 按更新时间从新到旧
    python unitree_help_center_links.py --articles-only          # 只保留文章（叶子节点）
    python unitree_help_center_links.py --locale en              # 英文帮助中心

在自己的代码中调用：
    from unitree_help_center_links import get_document_links, get_document_urls

    links = get_document_links(locale="zh")
    for item in links:
        print(item["title"], item["page_url"])

    urls = get_document_urls(locale="zh")   # 只取链接字符串
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

API_BASE = "https://robot-api.unitree.com/doc"
SPACE = "help"
SUCCESS_CODE = 100

# locale -> (帮助中心站点, 页面语言)
SITES = {
    "zh": "https://serviceconsole.unitree.com",
    "en": "https://global-serviceconsole.unitree.com",
}
SUPPORTED_LOCALES = tuple(SITES)


class UnitreeHelpCenterError(RuntimeError):
    """接口返回异常或文档数据不完整。"""


def _normalize_time(value: Any) -> str:
    """把接口的 updateTime 统一成 ``YYYY-MM-DD HH:MM:SS``。

    接口通常返回 ``2026-04-09 21:53:07``；这里兼容 ISO 的 ``T`` 分隔、
    毫秒和时区后缀，保证按字符串排序时顺序正确。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.replace("T", " ", 1)
    return text[:19]


class UnitreeHelpCenterCrawler:
    """宇树帮助中心链接采集器。"""

    def __init__(
        self,
        locale: str = "zh",
        *,
        space: str = SPACE,
        timeout: float = 20.0,
        retries: int = 4,
    ) -> None:
        if locale not in SUPPORTED_LOCALES:
            raise ValueError(f"locale 必须是 {SUPPORTED_LOCALES} 之一，收到 {locale!r}")
        if not space:
            raise ValueError("space 不能为空")

        self.locale = locale
        self.space = space
        self.site_base = SITES[locale]
        self.timeout = timeout
        self.retries = retries
        self._session: requests.Session | None = None

    # ------------------------------------------------------------------ HTTP
    def _get_session(self) -> requests.Session:
        if self._session is None:
            retry = Retry(
                total=self.retries,
                connect=self.retries,
                read=self.retries,
                backoff_factor=0.6,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset({"GET"}),
                raise_on_status=False,
            )
            adapter = HTTPAdapter(max_retries=retry)
            session = requests.Session()
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            session.headers.update(
                {
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{self.site_base}/",
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
                    ),
                }
            )
            self._session = session
        return self._session

    def _get_json(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{API_BASE}{endpoint}"
        try:
            response = self._get_session().get(
                url,
                params=params,
                timeout=(10, self.timeout),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise UnitreeHelpCenterError(
                f"请求失败：{url}，参数={params!r}：{exc}"
            ) from exc

        if not isinstance(payload, dict):
            raise UnitreeHelpCenterError(f"接口返回格式异常：{url}")
        if payload.get("code") != SUCCESS_CODE:
            raise UnitreeHelpCenterError(
                f"接口返回错误：{url}，code={payload.get('code')!r}，"
                f"message={payload.get('errorMsg') or payload.get('message')!r}"
            )
        return payload.get("data")

    # --------------------------------------------------------------- 数据接口
    def get_tree(self) -> dict[str, Any]:
        """获取帮助中心文档目录树，返回接口 data 字段。"""
        data = self._get_json("", {"space": self.space, "locale": self.locale})
        if not isinstance(data, dict):
            raise UnitreeHelpCenterError(f"space={self.space!r} 返回格式异常")
        directory = data.get("directory")
        if not isinstance(directory, list) or not directory:
            raise UnitreeHelpCenterError(f"space={self.space!r} 没有返回任何文档目录")
        return data

    # ----------------------------------------------------------------- 遍历
    @staticmethod
    def _walk(
        nodes: Iterable[dict[str, Any]],
        breadcrumb: Sequence[str] = (),
    ) -> Iterator[tuple[dict[str, Any], list[str], int]]:
        """深度优先遍历目录树，产出 (节点, 祖先标题, 层级)。"""
        for node in nodes:
            if not isinstance(node, dict):
                continue
            yield node, list(breadcrumb), len(breadcrumb)
            children = node.get("children") or []
            if isinstance(children, list) and children:
                label = UnitreeHelpCenterCrawler._node_title(node)
                yield from UnitreeHelpCenterCrawler._walk(
                    children, [*breadcrumb, label]
                )

    @staticmethod
    def _node_title(node: dict[str, Any]) -> str:
        """节点标题；个别节点 name 为空，用 title / path 兜底。"""
        for key in ("name", "title", "description", "path"):
            value = str(node.get(key) or "").strip()
            if value:
                return value
        return "(无标题)"

    def _page_url(self, node_path: str) -> str:
        return f"{self.site_base}/#/help/{quote(node_path, safe='')}"

    def crawl(self, *, articles_only: bool = False) -> list[dict[str, Any]]:
        """抓取全部文档链接。

        articles_only=True 时只返回叶子节点（真正的文章），
        否则栏目节点也会一并返回（栏目页同样有内容，且可访问）。
        """
        tree = self.get_tree()
        documents: list[dict[str, Any]] = []
        seen: set[str] = set()

        for node, breadcrumb, level in self._walk(tree["directory"]):
            node_path = str(node.get("path") or "").strip()
            if not node_path or node_path in seen:
                continue
            children = node.get("children") or []
            is_article = not (isinstance(children, list) and children)
            if articles_only and not is_article:
                continue
            seen.add(node_path)

            title = self._node_title(node)
            top_section = breadcrumb[0] if breadcrumb else title
            documents.append(
                {
                    "locale": self.locale,
                    "section": top_section,
                    "title": title,
                    "path": node_path,
                    "breadcrumb": breadcrumb,
                    "directory": " / ".join([*breadcrumb, title]),
                    "level": level,
                    "type": "article" if is_article else "category",
                    "page_url": self._page_url(node_path),
                    "source_url": str(node.get("url") or ""),
                    "description": str(node.get("description") or ""),
                    "updated_at": _normalize_time(node.get("updateTime")),
                }
            )

        if not documents:
            raise UnitreeHelpCenterError("抓取完成，但没有得到任何文档链接")
        return documents


SORT_CHOICES = ("default", "updated")


def _sort_documents(
    documents: list[dict[str, Any]], sort_by: str
) -> list[dict[str, Any]]:
    """按更新时间排序；default 保持页面目录顺序。"""
    if sort_by == "default":
        return documents
    if sort_by == "updated":
        return sorted(documents, key=lambda item: item["updated_at"], reverse=True)
    raise ValueError(f"sort_by 必须是 {SORT_CHOICES} 之一，收到 {sort_by!r}")


def get_document_links(
    locale: str = "zh",
    *,
    articles_only: bool = False,
    sort_by: str = "default",
    space: str = SPACE,
    timeout: float = 20.0,
    retries: int = 4,
) -> list[dict[str, Any]]:
    """获取宇树帮助中心全部文档链接。

    返回列表，每一项包含：
        locale                  语言（zh / en）
        section                 一级栏目
        title                   文档标题
        path                    URL 中的文档标识
        breadcrumb              祖先栏目列表
        directory               完整目录路径
        level                   目录层级（0 表示一级栏目）
        type                    article（文章）/ category（栏目）
        page_url                帮助中心网页链接
        source_url              文档 Markdown 源文件链接
        description             文档摘要
        updated_at              更新时间（YYYY-MM-DD HH:MM:SS）

    sort_by="updated" 时按更新时间从新到旧排序，默认保持页面目录顺序。
    """
    documents = UnitreeHelpCenterCrawler(
        locale=locale,
        space=space,
        timeout=timeout,
        retries=retries,
    ).crawl(articles_only=articles_only)
    return _sort_documents(documents, sort_by)


def get_document_urls(locale: str = "zh", **kwargs: Any) -> list[str]:
    """只返回文档网页链接（字符串列表），参数同 get_document_links。"""
    return [item["page_url"] for item in get_document_links(locale, **kwargs)]


# --------------------------------------------------------------------- 输出
FIELDNAMES = [
    "locale",
    "section",
    "title",
    "path",
    "breadcrumb",
    "directory",
    "level",
    "type",
    "page_url",
    "source_url",
    "description",
    "updated_at",
]


def _write_json(documents: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8") as handle:
        json.dump(documents, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _write_csv(documents: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        for document in documents:
            row = dict(document)
            row["breadcrumb"] = " / ".join(document.get("breadcrumb") or [])
            writer.writerow(row)


def _write_urls(documents: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(f"{document['page_url']}\n")


def _write_tsv(documents: list[dict[str, Any]], output: Path) -> None:
    """每行 ``更新时间<TAB>链接``，便于直接复制到表格软件。"""
    with output.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(f"{document['updated_at'] or '-'}\t{document['page_url']}\n")


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _truncate(text: str, width: int) -> str:
    if _display_width(text) <= width:
        return text
    result: list[str] = []
    used = 0
    for char in text:
        char_width = 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if used + char_width > width - 1:
            break
        result.append(char)
        used += char_width
    return "".join(result) + "…"


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _print_table(documents: list[dict[str, Any]]) -> None:
    headers = ("#", "栏目", "标题", "类型", "更新时间", "链接")
    rows = [
        (
            str(index),
            document["section"],
            document["title"],
            document["type"],
            document["updated_at"] or "-",
            document["page_url"],
        )
        for index, document in enumerate(documents, start=1)
    ]

    limits = (5, 18, 36, 8, 19, 999)
    widths = [min(_display_width(header), limit) for header, limit in zip(headers, limits)]
    display_rows: list[tuple[str, ...]] = []
    for row in rows:
        display_rows.append(
            tuple(_truncate(cell, limit) for cell, limit in zip(row, limits))
        )
        for column, cell in enumerate(display_rows[-1]):
            widths[column] = max(widths[column], _display_width(cell))

    def render(row: Sequence[str]) -> str:
        return "  ".join(_pad(cell, width) for cell, width in zip(row, widths)).rstrip()

    print(render(headers))
    print("  ".join("-" * width for width in widths))
    for row in display_rows:
        print(render(row))


def _infer_format(output: Path | None, requested: str) -> str:
    if requested != "auto":
        return requested
    if output is None:
        return "table"
    return {
        ".json": "json",
        ".csv": "csv",
        ".tsv": "tsv",
        ".txt": "urls",
        ".urls": "urls",
    }.get(output.suffix.lower(), "table")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="获取宇树帮助中心（serviceconsole.unitree.com/#/help）全部文档链接",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python unitree_help_center_links.py\n"
            "  python unitree_help_center_links.py --format urls > links.txt\n"
            "  python unitree_help_center_links.py --format json -o help.json\n"
            "  python unitree_help_center_links.py --articles-only --format csv -o help.csv\n"
            "  python unitree_help_center_links.py --sort updated --articles-only\n"
            "  python unitree_help_center_links.py --locale en"
        ),
    )
    parser.add_argument("--locale", choices=SUPPORTED_LOCALES, default="zh", help="文档语言")
    parser.add_argument("--space", default=SPACE, help=f"文档空间名（默认 {SPACE}）")
    parser.add_argument(
        "--format",
        choices=("auto", "table", "urls", "json", "csv", "tsv"),
        default="auto",
        help="输出格式；auto 按输出文件后缀推断，未指定文件时输出表格",
    )
    parser.add_argument("-o", "--output", type=Path, help="输出文件；不指定则打印到终端")
    parser.add_argument(
        "--sort",
        choices=SORT_CHOICES,
        default="default",
        help="排序方式；updated 按更新时间从新到旧（默认保持页面目录顺序）",
    )
    parser.add_argument(
        "--articles-only",
        action="store_true",
        help="只输出文章（叶子节点），不包含可点击的栏目目录",
    )
    parser.add_argument("--timeout", type=float, default=20.0, help="单请求超时秒数（默认 20）")
    parser.add_argument("--retries", type=int, default=4, help="失败重试次数（默认 4）")
    parser.add_argument("-q", "--quiet", action="store_true", help="不向 stderr 打印统计信息")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    output_format = _infer_format(args.output, args.format)
    if args.output is not None and output_format == "table":
        parser.error("table 格式只用于终端输出；写文件请使用 json、csv、tsv 或 urls")

    try:
        documents = get_document_links(
            locale=args.locale,
            articles_only=args.articles_only,
            sort_by=args.sort,
            space=args.space,
            timeout=args.timeout,
            retries=args.retries,
        )
    except (UnitreeHelpCenterError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if args.output is None:
        if output_format == "json":
            print(json.dumps(documents, ensure_ascii=False, indent=2))
        elif output_format == "csv":
            writer = csv.DictWriter(sys.stdout, fieldnames=FIELDNAMES)
            writer.writeheader()
            for document in documents:
                row = dict(document)
                row["breadcrumb"] = " / ".join(document.get("breadcrumb") or [])
                writer.writerow(row)
        elif output_format == "urls":
            for document in documents:
                print(document["page_url"])
        elif output_format == "tsv":
            for document in documents:
                print(f"{document['updated_at'] or '-'}\t{document['page_url']}")
        else:
            _print_table(documents)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        if output_format == "json":
            _write_json(documents, args.output)
        elif output_format == "csv":
            _write_csv(documents, args.output)
        elif output_format == "urls":
            _write_urls(documents, args.output)
        elif output_format == "tsv":
            _write_tsv(documents, args.output)

    if not args.quiet:
        print(
            f"已获取 {len(documents)} 个文档链接（locale={args.locale}）",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        # 例如 `python unitree_help_center_links.py | head` 提前关闭管道，安静退出即可。
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        raise SystemExit(0) from None
