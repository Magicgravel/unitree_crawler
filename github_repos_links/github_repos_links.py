#!/usr/bin/env python3
"""获取某个 GitHub 用户或组织下的全部公开代码仓库。

数据来自 GitHub REST API 的公开接口：

    GET https://api.github.com/users/<account>/repos

接口默认每页返回 30 条，脚本按每页 100 条自动翻页，直到取完为止。
每个仓库会保留名称、创建时间、更新时间、最后推送时间、网页链接等字段。

脚本只依赖 requests，并支持：
    * 用户名 / 组织名 / GitHub 主页 URL 三种输入形式
    * 自动处理 API 分页
    * 超时与失败重试，以及 GitHub 限流错误提示
    * 通过 GITHUB_TOKEN / GH_TOKEN 提高请求配额
    * 导出 JSON / CSV / TSV / 纯链接列表

用法示例：
    python github_repos_links.py unitreerobotics                # 终端表格
    python github_repos_links.py unitreerobotics --format urls  # 每行一个链接
    python github_repos_links.py unitreerobotics --format json -o repos.json
    python github_repos_links.py https://github.com/unitreerobotics --format csv -o repos.csv
    python github_repos_links.py unitreerobotics --sort name
    python github_repos_links.py unitreerobotics --exclude-forks

在自己的代码中调用：
    from github_repos_links import (
        get_all_repos,
        get_repo_names,
        get_repo_urls,
        get_repo_update_times,
    )

    repos = get_all_repos("unitreerobotics")
    for repo in repos:
        print(repo["name"], repo["updated_at"], repo["html_url"])

    names = get_repo_names("unitreerobotics")          # ["unitree_ros", ...]
    urls = get_repo_urls("unitreerobotics")            # ["https://github.com/...", ...]
    times = get_repo_update_times("unitreerobotics")   # {链接: 更新时间}

注意：未登录时 GitHub 官方 API 每小时只能请求 60 次；一次翻页只消耗 1 次
配额。需要抓取大量账户时，建议设置环境变量 GITHUB_TOKEN 以提高配额。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
PER_PAGE = 100
MAX_PAGES = 1000

# 参数名 -> GitHub API 的 sort 值
SORT_FIELDS = {
    "updated": "updated",
    "created": "created",
    "pushed": "pushed",
    "name": "full_name",
}
DEFAULT_DIRECTIONS = {
    "updated": "desc",
    "created": "desc",
    "pushed": "desc",
    "name": "asc",
}

# 本地排序使用的字段
LOCAL_SORT_KEYS = {
    "updated": "updated_at",
    "created": "created_at",
    "pushed": "pushed_at",
    "name": "full_name",
}

CSV_FIELDNAMES = (
    "name",
    "full_name",
    "html_url",
    "description",
    "created_at",
    "updated_at",
    "pushed_at",
    "language",
    "stars",
    "forks",
    "fork",
    "archived",
    "default_branch",
    "visibility",
    "license",
    "id",
)


class GitHubReposError(RuntimeError):
    """GitHub API 请求失败、账户不存在或请求配额耗尽。"""


def _normalize_account(account: str) -> str:
    """把 ``@name``、主页 URL 等输入统一成 GitHub 账户名。"""
    value = str(account or "").strip()
    if not value:
        raise ValueError("GitHub 账户名不能为空")

    # 支持 https://github.com/name、github.com/name 以及 @name
    value = re.sub(
        r"^(?:https?://)?(?:www\.)?github\.com/",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = value.split("?", 1)[0].split("#", 1)[0].strip("/")
    if "/" in value:
        # 即使误传了某个仓库链接，也只取账户名
        value = value.split("/", 1)[0]
    value = value.lstrip("@")

    # GitHub 用户名/组织名只允许字母、数字和短横线，最长 39 个字符
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", value):
        raise ValueError(f"不是有效的 GitHub 用户名或组织名：{account!r}")
    return value


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _integer(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _api_error_message(response: requests.Response) -> str:
    """从 GitHub 的错误响应中提取 message 字段。"""
    try:
        payload = response.json()
    except ValueError:
        return response.text.strip()[:300]
    if isinstance(payload, dict):
        return _text(payload.get("message"))[:300]
    return ""


def _rate_limit_hint(response: requests.Response) -> str:
    """生成限流提示，包含配额重置的本地时间。"""
    reset = response.headers.get("X-RateLimit-Reset", "")
    remaining = response.headers.get("X-RateLimit-Remaining", "")
    parts = []
    if remaining:
        parts.append(f"剩余配额={remaining}")
    if reset.isdigit():
        reset_time = datetime.fromtimestamp(
            int(reset), tz=timezone.utc
        ).astimezone()
        parts.append(f"重置时间={reset_time:%Y-%m-%d %H:%M:%S %Z}")
    hint = f"（{', '.join(parts)}）" if parts else ""
    return f"GitHub API 请求配额已用尽{hint}。请稍后重试，或设置 GITHUB_TOKEN / GH_TOKEN 提高配额。"


class GitHubReposFetcher:
    """某个 GitHub 用户/组织的公开仓库采集器。"""

    def __init__(
        self,
        account: str,
        *,
        token: str | None = None,
        timeout: float = 20.0,
        retries: int = 4,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        if retries < 0:
            raise ValueError("retries 不能小于 0")

        self.account = _normalize_account(account)
        self.timeout = timeout
        self.retries = retries
        self.token = (
            token
            if token is not None
            else os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        )
        self._session = self._build_session()

    # ------------------------------------------------------------------ HTTP
    def _build_session(self) -> requests.Session:
        retry = Retry(
            total=self.retries,
            connect=self.retries,
            read=self.retries,
            backoff_factor=0.6,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            raise_on_status=False,
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session = requests.Session()
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "github-repos-fetcher/1.0",
            }
        )
        if self.token:
            # 不把 token 写进日志或异常信息
            session.headers["Authorization"] = f"Bearer {self.token.strip()}"
        return session

    def _request_json(
        self, url: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        try:
            response = self._session.get(
                url,
                params=params,
                timeout=(10, self.timeout),
            )
        except requests.RequestException as exc:
            raise GitHubReposError(f"请求失败：{url}：{exc}") from exc

        if response.status_code == 404:
            raise GitHubReposError(
                f"GitHub 账户不存在或没有公开仓库：{self.account}"
            )
        if response.status_code == 401:
            raise GitHubReposError("GitHub token 无效或已过期，请检查 GITHUB_TOKEN。")
        if response.status_code in (403, 429):
            remaining = response.headers.get("X-RateLimit-Remaining")
            if response.status_code == 429 or remaining == "0":
                raise GitHubReposError(_rate_limit_hint(response))
            detail = _api_error_message(response)
            raise GitHubReposError(
                f"GitHub API 拒绝请求（HTTP {response.status_code}）"
                + (f"：{detail}" if detail else "")
            )
        if response.status_code >= 400:
            detail = _api_error_message(response)
            raise GitHubReposError(
                f"GitHub API 返回错误（HTTP {response.status_code}）"
                + (f"：{detail}" if detail else "")
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubReposError(f"GitHub API 返回的不是合法 JSON：{url}") from exc
        if not isinstance(payload, list):
            raise GitHubReposError(f"GitHub API 返回格式异常：{url}")
        return payload

    # --------------------------------------------------------------- 数据接口
    @staticmethod
    def _to_repo(raw: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        name = _text(raw.get("name"))
        full_name = _text(raw.get("full_name"))
        html_url = _text(raw.get("html_url"))
        if not name or not html_url:
            return None

        license_info = raw.get("license")
        license_name = ""
        if isinstance(license_info, dict):
            license_name = _text(
                license_info.get("spdx_id") or license_info.get("name")
            )

        return {
            "id": _integer(raw.get("id")),
            "name": name,
            "full_name": full_name,
            "html_url": html_url,
            "description": _text(raw.get("description")),
            "created_at": _text(raw.get("created_at")),
            "updated_at": _text(raw.get("updated_at")),
            "pushed_at": _text(raw.get("pushed_at")),
            "language": _text(raw.get("language")),
            "stars": _integer(raw.get("stargazers_count")),
            "forks": _integer(raw.get("forks_count")),
            "fork": bool(raw.get("fork", False)),
            "archived": bool(raw.get("archived", False)),
            "default_branch": _text(raw.get("default_branch")),
            "visibility": _text(raw.get("visibility"))
            or ("private" if raw.get("private") else "public"),
            "license": license_name,
        }

    def _fetch_page(
        self, page: int, *, sort: str, direction: str
    ) -> list[dict[str, Any]]:
        return self._request_json(
            f"{API_BASE}/users/{self.account}/repos",
            params={
                "per_page": PER_PAGE,
                "page": page,
                "type": "owner",
                "sort": SORT_FIELDS[sort],
                "direction": direction,
            },
        )

    def fetch(
        self,
        *,
        include_forks: bool = True,
        sort: str = "updated",
        direction: str | None = None,
    ) -> list[dict[str, Any]]:
        """抓取全部公开仓库，按指定字段排序后返回。"""
        if sort not in SORT_FIELDS:
            raise ValueError(f"sort 必须是 {tuple(SORT_FIELDS)} 之一，收到 {sort!r}")
        if direction is None:
            direction = DEFAULT_DIRECTIONS[sort]
        if direction not in ("asc", "desc"):
            raise ValueError(f"direction 必须是 'asc' 或 'desc'，收到 {direction!r}")

        repos: list[dict[str, Any]] = []
        seen: set[str] = set()

        for page in range(1, MAX_PAGES + 1):
            raw_repos = self._fetch_page(page, sort=sort, direction=direction)
            if not raw_repos:
                break

            for raw in raw_repos:
                repo = self._to_repo(raw)
                if repo is None:
                    continue
                if not include_forks and repo["fork"]:
                    continue
                key = repo["full_name"] or repo["html_url"]
                if key in seen:
                    continue
                seen.add(key)
                repos.append(repo)

            # 不足一页说明已经到最后一页
            if len(raw_repos) < PER_PAGE:
                break
        else:
            raise GitHubReposError(
                f"仓库数量超过 {MAX_PAGES * PER_PAGE} 个，已停止抓取，"
                "请联系维护者调整 MAX_PAGES。"
            )

        sort_key = LOCAL_SORT_KEYS[sort]
        if sort == "name":
            repos.sort(
                key=lambda repo: repo[sort_key].lower(),
                reverse=(direction == "desc"),
            )
        else:
            repos.sort(key=lambda repo: repo[sort_key], reverse=(direction == "desc"))
        return repos


def get_all_repos(
    account: str,
    *,
    token: str | None = None,
    include_forks: bool = True,
    sort: str = "updated",
    direction: str | None = None,
    timeout: float = 20.0,
    retries: int = 4,
) -> list[dict[str, Any]]:
    """获取某个 GitHub 用户或组织的全部公开仓库。

    参数：
        account        用户名、组织名、``@name`` 或 GitHub 主页 URL
        token          GitHub token；默认读取 GITHUB_TOKEN / GH_TOKEN
        include_forks  是否包含 fork 仓库，默认 True
        sort           updated / created / pushed / name，默认 updated
        direction      asc / desc；默认按 sort 决定（name 为 asc，其余为 desc）
        timeout        单请求超时秒数
        retries        失败重试次数

    返回列表，每一项包含：
        id / name / full_name        仓库标识与名称
        html_url                     仓库网页链接
        description                  仓库简介
        created_at                   创建时间（ISO 8601，UTC）
        updated_at                   最近更新时间（ISO 8601，UTC）
        pushed_at                    最近推送时间，空仓库可能为空字符串
        language                     主要语言
        stars / forks                Star 数与 Fork 数
        fork / archived              是否为 fork、是否已归档
        default_branch / visibility  默认分支、可见性
        license                      开源许可证标识或名称
    """
    return GitHubReposFetcher(
        account,
        token=token,
        timeout=timeout,
        retries=retries,
    ).fetch(
        include_forks=include_forks,
        sort=sort,
        direction=direction,
    )


def get_repo_names(account: str, **kwargs: Any) -> list[str]:
    """只返回仓库名称列表，参数同 get_all_repos。"""
    return [repo["name"] for repo in get_all_repos(account, **kwargs)]


def get_repo_urls(account: str, **kwargs: Any) -> list[str]:
    """只返回仓库网页链接列表，参数同 get_all_repos。"""
    return [repo["html_url"] for repo in get_all_repos(account, **kwargs)]


def get_repo_update_times(account: str, **kwargs: Any) -> dict[str, str]:
    """返回 {仓库网页链接: 更新时间}，参数同 get_all_repos。"""
    return {
        repo["html_url"]: repo["updated_at"]
        for repo in get_all_repos(account, **kwargs)
    }


# --------------------------------------------------------------------- 输出
def _write_json(repos: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8") as handle:
        json.dump(repos, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _write_csv(repos: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        writer.writerows(repos)


def _write_urls(repos: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", encoding="utf-8") as handle:
        for repo in repos:
            handle.write(f"{repo['html_url']}\n")


def _write_tsv(repos: list[dict[str, Any]], output: Path) -> None:
    """每行 ``更新时间<TAB>名称<TAB>链接``。"""
    with output.open("w", encoding="utf-8") as handle:
        for repo in repos:
            handle.write(
                f"{repo['updated_at'] or '-'}\t{repo['name']}\t{repo['html_url']}\n"
            )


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


def _display_time(value: str) -> str:
    """把 ISO 时间显示成 ``YYYY-MM-DD HH:MM:SS``（UTC）。"""
    text = value.replace("T", " ")
    return text[:19] if text else "-"


def _print_table(repos: list[dict[str, Any]]) -> None:
    headers = ("#", "名称", "创建时间(UTC)", "更新时间(UTC)", "链接")
    rows = [
        (
            str(index),
            repo["name"],
            _display_time(repo["created_at"]),
            _display_time(repo["updated_at"]),
            repo["html_url"],
        )
        for index, repo in enumerate(repos, start=1)
    ]

    limits = (5, 34, 19, 19, 999)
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
        description="获取某个 GitHub 用户/组织下的全部公开代码仓库",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python github_repos_links.py unitreerobotics\n"
            "  python github_repos_links.py unitreerobotics --format urls > repos.txt\n"
            "  python github_repos_links.py unitreerobotics --format json -o repos.json\n"
            "  python github_repos_links.py unitreerobotics --format csv -o repos.csv\n"
            "  python github_repos_links.py unitreerobotics --sort name --exclude-forks\n"
            "  GITHUB_TOKEN=ghp_xxx python github_repos_links.py unitreerobotics"
        ),
    )
    parser.add_argument(
        "account",
        help="GitHub 用户名/组织名，也支持 @name 或 https://github.com/name",
    )
    parser.add_argument(
        "--token",
        help="GitHub token；建议改用环境变量 GITHUB_TOKEN，避免出现在命令历史中",
    )
    parser.add_argument(
        "--format",
        choices=("auto", "table", "urls", "json", "csv", "tsv"),
        default="auto",
        help="输出格式；auto 按输出文件后缀推断，未指定文件时输出表格",
    )
    parser.add_argument("-o", "--output", type=Path, help="输出文件；不指定则打印到终端")
    parser.add_argument(
        "--sort",
        choices=tuple(SORT_FIELDS),
        default="updated",
        help="排序字段（默认 updated）",
    )
    parser.add_argument(
        "--direction",
        choices=("asc", "desc"),
        help="排序方向；默认 name 为 asc，其余为 desc",
    )
    parser.add_argument(
        "--exclude-forks",
        action="store_true",
        help="不包含 fork 仓库（默认包含）",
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
        repos = get_all_repos(
            args.account,
            token=args.token,
            include_forks=not args.exclude_forks,
            sort=args.sort,
            direction=args.direction,
            timeout=args.timeout,
            retries=args.retries,
        )
    except (GitHubReposError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if args.output is None:
        if output_format == "json":
            print(json.dumps(repos, ensure_ascii=False, indent=2))
        elif output_format == "csv":
            writer = csv.DictWriter(sys.stdout, fieldnames=CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(repos)
        elif output_format == "urls":
            for repo in repos:
                print(repo["html_url"])
        elif output_format == "tsv":
            for repo in repos:
                print(f"{repo['updated_at'] or '-'}\t{repo['name']}\t{repo['html_url']}")
        else:
            _print_table(repos)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        if output_format == "json":
            _write_json(repos, args.output)
        elif output_format == "csv":
            _write_csv(repos, args.output)
        elif output_format == "urls":
            _write_urls(repos, args.output)
        elif output_format == "tsv":
            _write_tsv(repos, args.output)

    if not args.quiet:
        print(
            f"已获取 {len(repos)} 个代码仓库（account={_normalize_account(args.account)}）",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        # 例如 `python github_repos_links.py ... | head` 提前关闭管道，安静退出即可。
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        raise SystemExit(0) from None
