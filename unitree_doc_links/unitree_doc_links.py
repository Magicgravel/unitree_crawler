#!/usr/bin/env python3
"""获取宇树文档中心（https://support.unitree.com/main/zh）的全部文档链接。

页面本身是单页应用（SPA），直接请求 HTML 无法得到文档链接。这里调用页面
使用的同一个公开 JSON 接口：

    GET https://robot-api.unitree.com/doc/spaces2?locale=zh
    GET https://robot-api.unitree.com/doc?space=<space>&locale=zh

第二条接口返回某本“文档”（space）的完整目录树，叶子/父级节点都对应一个
可访问的文档页面：

    https://support.unitree.com/home/zh/<space>/<path>

脚本只依赖 requests，支持并发、失败重试，并可导出 JSON / CSV / URL 列表。

用法示例：
    python unitree_doc_links.py                       # 终端表格
    python unitree_doc_links.py --format urls         # 纯链接，每行一个
    python unitree_doc_links.py --format json -o docs.json
    python unitree_doc_links.py --format csv  -o docs.csv
    python unitree_doc_links.py --locale en           # 英文文档

在自己的代码中调用：
    from unitree_doc_links import (
        get_document_links,
        get_document_urls,
        get_document_update_times,
    )

    links = get_document_links(locale="zh")
    for item in links:
        print(item["title"], item["update_time"], item["page_url"])

    urls = get_document_urls(locale="zh")                    # 只取链接字符串
    times = get_document_update_times(locale="zh")           # {链接: 更新时间}
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SITE_BASE = "https://support.unitree.com"
API_BASE = "https://robot-api.unitree.com/doc"
SUPPORTED_LOCALES = ("zh", "en")
SUCCESS_CODE = 100

# 不同接口版本可能使用的更新时间字段名，按优先级尝试
UPDATE_TIME_KEYS = (
    "updateTime",
    "updatedTime",
    "update_time",
    "updatedAt",
    "updated_at",
    "lastModified",
    "last_modified",
)

CSV_FIELDNAMES = (
    "group",
    "group_id",
    "space",
    "space_path",
    "title",
    "path",
    "breadcrumb",
    "directory",
    "level",
    "page_url",
    "source_url",
    "update_time",
    "update_date",
    "updated_at",
)


def _extract_update_time(node: dict[str, Any]) -> str:
    """从目录节点中提取更新时间，兼容多种可能的字段名。"""
    for key in UPDATE_TIME_KEYS:
        value = node.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


class UnitreeDocsError(RuntimeError):
    """接口返回异常或文档数据不完整。"""


class UnitreeDocsCrawler:
    """宇树文档中心链接采集器。"""

    def __init__(
        self,
        site_base: str = "https://support.unitree.com",
        locale: str = "zh",
        *,
        timeout: float = 20.0,
        workers: int = 6,
        retries: int = 4,
    ) -> None:
        if locale not in SUPPORTED_LOCALES:
            raise ValueError(f"locale 必须是 {SUPPORTED_LOCALES} 之一，收到 {locale!r}")
        if workers < 1:
            raise ValueError("workers 必须大于 0")

        global SITE_BASE
        SITE_BASE = site_base
        
        self.locale = locale
        self.timeout = timeout
        self.workers = workers
        self.retries = retries
        self._local = threading.local()

    # ------------------------------------------------------------------ HTTP
    def _session(self) -> requests.Session:
        """每个线程使用独立 Session，避免 Session 并发不安全。"""
        session = getattr(self._local, "session", None)
        if session is None:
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
                    "Referer": f"{SITE_BASE}/main/{self.locale}",
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
                    ),
                }
            )
            self._local.session = session
        return session

    def _get_json(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{API_BASE}{endpoint}"
        try:
            response = self._session().get(
                url,
                params=params,
                timeout=(10, self.timeout),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise UnitreeDocsError(f"请求失败：{url}，参数={params!r}：{exc}") from exc

        if not isinstance(payload, dict):
            raise UnitreeDocsError(f"接口返回格式异常：{url}")
        if payload.get("code") != SUCCESS_CODE:
            raise UnitreeDocsError(
                f"接口返回错误：{url}，code={payload.get('code')!r}，"
                f"message={payload.get('errorMsg') or payload.get('message')!r}"
            )
        return payload.get("data")

    # --------------------------------------------------------------- 数据接口
    def get_spaces(self) -> list[dict[str, Any]]:
        """返回分组列表：[{groupId, groupName, spaces: [...]}, ...]。"""
        data = self._get_json("/spaces2", {"locale": self.locale})
        if not isinstance(data, list) or not data:
            raise UnitreeDocsError("spaces2 接口没有返回任何文档分组")
        return data

    def get_space_tree(self, space_path: str) -> list[dict[str, Any]]:
        """返回某本 space 的目录树（顶层 directory 列表）。"""
        data = self._get_json("", {"space": space_path, "locale": self.locale})
        if not isinstance(data, dict):
            raise UnitreeDocsError(f"space={space_path!r} 返回格式异常")
        directory = data.get("directory")
        if not isinstance(directory, list):
            raise UnitreeDocsError(f"space={space_path!r} 缺少 directory 字段")
        return directory

    # ----------------------------------------------------------------- 遍历
    @staticmethod
    def _walk(
        nodes: Iterable[dict[str, Any]],
        breadcrumb: Sequence[str] = (),
        path_trail: Sequence[str] = (),
    ) -> Iterator[tuple[dict[str, Any], list[str], list[str]]]:
        """深度优先遍历目录树，产出 (节点, 祖先标题, 祖先 path)。"""
        for node in nodes:
            if not isinstance(node, dict):
                continue
            yield node, list(breadcrumb), list(path_trail)
            children = node.get("children") or []
            if isinstance(children, list) and children:
                yield from UnitreeDocsCrawler._walk(
                    children,
                    [*breadcrumb, str(node.get("name", ""))],
                    [*path_trail, str(node.get("path", ""))],
                )

    def _fetch_space(
        self, group: dict[str, Any], space: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        try:
            tree = self.get_space_tree(str(space["path"]))
        except Exception as exc:  # noqa: BLE001 - 补充上下文后继续向上抛
            raise UnitreeDocsError(
                f"抓取文档失败：{space.get('name')!r} ({space.get('path')!r})：{exc}"
            ) from exc
        return group, space, tree

    def crawl(self) -> list[dict[str, Any]]:
        """抓取全部文档，按站点分组 / 目录顺序返回链接信息列表。"""
        groups = self.get_spaces()
        tasks: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for group in groups:
            for space in group.get("spaces") or []:
                if isinstance(space, dict) and space.get("path"):
                    tasks.append((group, space))

        if not tasks:
            raise UnitreeDocsError("没有找到任何 space")

        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            # map 保持输入顺序，结果顺序与页面上的分组顺序一致
            results = list(executor.map(lambda pair: self._fetch_space(*pair), tasks))

        documents: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for group, space, tree in results:
            space_path = str(space["path"])
            for node, breadcrumb, path_trail in self._walk(tree):
                node_path = node.get("path")
                if not node_path:
                    continue
                node_path = str(node_path)
                key = (space_path, node_path)
                if key in seen:
                    continue
                seen.add(key)

                page_url = (
                    f"{SITE_BASE}/home/{quote(self.locale, safe='')}/"
                    f"{quote(space_path, safe='')}/{quote(node_path, safe='')}"
                )
                source_url = node.get("url") or ""
                update_time = _extract_update_time(node)
                update_date = update_time[:10] if len(update_time) >= 10 else ""
                documents.append(
                    {
                        "group": str(group.get("groupName") or group.get("groupId") or ""),
                        "group_id": str(group.get("groupId") or ""),
                        "space": str(space.get("name") or ""),
                        "space_path": space_path,
                        "title": str(node.get("name") or ""),
                        "path": node_path,
                        "breadcrumb": breadcrumb,
                        "directory": " / ".join([*breadcrumb, str(node.get("name") or "")]),
                        "level": len(path_trail),
                        "page_url": page_url,
                        "source_url": str(source_url),
                        "update_time": update_time,
                        "update_date": update_date,
                        # 兼容旧版字段名
                        "updated_at": update_time,
                    }
                )

        if not documents:
            raise UnitreeDocsError("抓取完成，但没有得到任何文档链接")
        return documents


def get_document_links(
    locale: str = "zh",
    *,
    timeout: float = 20.0,
    workers: int = 6,
    retries: int = 4,
) -> list[dict[str, Any]]:
    """获取宇树文档中心全部文档链接。

    返回列表，每一项包含：
        group / group_id        文档分组
        space / space_path      文档名称与 URL 中的 space 标识
        title / path            文档标题与 URL 中的文档标识
        breadcrumb / directory  所在目录（面包屑）
        level                   目录层级（0 表示顶层）
        page_url                文档网页链接
        source_url              文档 Markdown 源文件链接
        update_time             文档更新时间（完整时间，如 2025-04-18 20:51:41）
        update_date             文档更新日期（如 2025-04-18）
        updated_at              兼容旧版字段，值与 update_time 相同
    """
    return UnitreeDocsCrawler(
        locale=locale,
        timeout=timeout,
        workers=workers,
        retries=retries,
    ).crawl()


def get_document_urls(locale: str = "zh", **kwargs: Any) -> list[str]:
    """只返回文档网页链接（字符串列表），参数同 get_document_links。"""
    return [item["page_url"] for item in get_document_links(locale, **kwargs)]


def get_document_update_times(locale: str = "zh", **kwargs: Any) -> dict[str, str]:
    """返回 {文档网页链接: 更新时间} 映射，参数同 get_document_links。"""
    return {
        item["page_url"]: item["update_time"]
        for item in get_document_links(locale, **kwargs)
    }


# --------------------------------------------------------------------- 输出
def _write_json(documents: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8") as handle:
        json.dump(documents, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _write_csv(documents: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for document in documents:
            row = dict(document)
            row["breadcrumb"] = " / ".join(document.get("breadcrumb") or [])
            writer.writerow(row)


def _write_urls(documents: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(f"{document['page_url']}\n")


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
    headers = ("#", "分组", "文档", "标题", "更新时间", "链接")
    rows = [
        (
            str(index),
            document["group"],
            document["space"],
            document["title"],
            document["update_time"],
            document["page_url"],
        )
        for index, document in enumerate(documents, start=1)
    ]

    limits = (5, 14, 24, 34, 19, 999)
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
        ".txt": "urls",
        ".urls": "urls",
    }.get(output.suffix.lower(), "table")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="获取宇树文档中心（support.unitree.com）全部文档链接",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python unitree_doc_links.py\n"
            "  python unitree_doc_links.py --format urls > links.txt\n"
            "  python unitree_doc_links.py --format json -o docs.json\n"
            "  python unitree_doc_links.py --locale en --format csv -o docs_en.csv"
        ),
    )
    parser.add_argument("--locale", choices=SUPPORTED_LOCALES, default="zh", help="文档语言")
    parser.add_argument(
        "--format",
        choices=("auto", "table", "urls", "json", "csv"),
        default="auto",
        help="输出格式；auto 按输出文件后缀推断，未指定文件时输出表格",
    )
    parser.add_argument("-o", "--output", type=Path, help="输出文件；不指定则打印到终端")
    parser.add_argument("--workers", type=int, default=6, help="并发请求数（默认 6）")
    parser.add_argument("--timeout", type=float, default=20.0, help="单请求超时秒数（默认 20）")
    parser.add_argument("--retries", type=int, default=4, help="失败重试次数（默认 4）")
    parser.add_argument("-q", "--quiet", action="store_true", help="不向 stderr 打印统计信息")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    output_format = _infer_format(args.output, args.format)
    if args.output is not None and output_format == "table":
        parser.error("table 格式只用于终端输出；写文件请使用 json、csv 或 urls")

    try:
        documents = get_document_links(
            locale=args.locale,
            timeout=args.timeout,
            workers=args.workers,
            retries=args.retries,
        )
    except (UnitreeDocsError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if args.output is None:
        if output_format == "json":
            print(json.dumps(documents, ensure_ascii=False, indent=2))
        elif output_format == "csv":
            writer = csv.DictWriter(
                sys.stdout,
                fieldnames=CSV_FIELDNAMES,
            )
            writer.writeheader()
            for document in documents:
                row = dict(document)
                row["breadcrumb"] = " / ".join(document.get("breadcrumb") or [])
                writer.writerow(row)
        elif output_format == "urls":
            for document in documents:
                print(document["page_url"])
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
        # 例如 `python unitree_doc_links.py | head` 提前关闭管道，安静退出即可。
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        raise SystemExit(0) from None
