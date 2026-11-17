#!/usr/bin/env python3
"""宇树（Unitree）文档自动爬取工具。

一次性抓取三类文档并保存为 Markdown：

1. 文档中心  https://support.unitree.com/main/zh/
2. 帮助中心  https://serviceconsole.unitree.com/#/
3. GitHub   https://github.com/unitreerobotics/

实现思路
--------
文档中心和帮助中心都是单页应用，但它们的每个目录节点都带有一个
``url`` 字段，指向 doc-cdn 上的 Markdown 源文件。因此本脚本复用
``unitree_doc_links/`` 与 ``unitree_help_center_links/`` 中的链接采集器
拿到目录树，再直接下载原始 Markdown，避免把 HTML 反向转换成 Markdown
造成的格式损失。

GitHub 部分先通过 GitHub REST API 获取仓库列表和仓库文件树，筛选出
``.md`` / ``.markdown`` 文件，再从 raw 地址下载。由于部分地区无法直连
``raw.githubusercontent.com``，下载器会按顺序尝试直连、配置的镜像
（默认 ``https://ghproxy.net/``）以及 GitHub contents API。

默认行为
--------
直接运行即可抓取配置文件中启用的全部数据源和语言：

    python unitree_crawler.py

常用示例：
    python unitree_crawler.py --sources docs --locale zh
    python unitree_crawler.py --sources help --locale zh --limit 20
    python unitree_crawler.py --sources github --github-repos unitree_sdk2_python
    python unitree_crawler.py --dry-run
    python unitree_crawler.py --force

输出目录结构（默认 ``./output``）::

    output/
    ├── docs/<locale>/<分组>/<文档>/<目录>/<标题>.md
    ├── help/<locale>/<栏目>/<标题>.md
    ├── github/<仓库>/<原仓库路径>.md
    ├── index.json          # 全部文档的元数据索引
    ├── index.csv           # 同上，表格形式
    └── .crawler_state.json # 增量抓取状态，删除后下次会全量重抓

每个 Markdown 文件都带 YAML front matter，记录标题、来源链接、更新时间、
所属目录等信息，便于后续检索和 RAG 使用。
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:  # PyYAML 只用于读取 config.yaml
    import yaml
except ImportError:  # pragma: no cover - 正常安装 requirements.txt 后不会走到这里
    yaml = None


BASE_DIR = Path(__file__).resolve().parent
LOG = logging.getLogger("unitree_crawler")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
GITHUB_WEB = "https://github.com"

SOURCES = ("docs", "help", "github")
LOCALES = ("zh", "en")
SOURCE_LABELS = {
    "docs": "文档中心",
    "help": "帮助中心",
    "github": "GitHub 仓库",
}
SOURCE_ALIASES = {
    "doc": "docs",
    "docs": "docs",
    "doc_center": "docs",
    "文档中心": "docs",
    "help": "help",
    "help_center": "help",
    "帮助中心": "help",
    "github": "github",
    "gh": "github",
    "repo": "github",
    "repos": "github",
}

DEFAULT_DOC_CENTER_URLS = {
    "zh": "https://support.unitree.com/main/zh/",
    "en": "https://support.unitree.com/main/en/",
}
DEFAULT_HELP_CENTER_URLS = {
    "zh": "https://serviceconsole.unitree.com/#/",
    "en": "https://global-serviceconsole.unitree.com/#/",
}
DEFAULT_GITHUB_URL = "https://github.com/unitreerobotics/"

# 仓库中这些目录/文件不是产品文档，默认跳过。
DEFAULT_GITHUB_EXCLUDES = (
    ".git/*",
    ".github/*",
    "node_modules/*",
    "*/node_modules/*",
    "__pycache__/*",
    "*/__pycache__/*",
)
MARKDOWN_SUFFIXES = (".md", ".markdown")

STATE_FILENAME = ".crawler_state.json"
STATE_VERSION = 1
INDEX_JSON = "index.json"
INDEX_CSV = "index.csv"

WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class CrawlerError(RuntimeError):
    """配置错误或无法继续执行的抓取错误。"""


class DocumentFetchError(CrawlerError):
    """下载单篇文档失败。"""


class DocumentMissing(DocumentFetchError):
    """文档源返回 404。"""


class EmptyDocument(CrawlerError):
    """文档源返回空内容。"""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Settings:
    output_dir: Path
    sources: tuple[str, ...]
    locales: tuple[str, ...]
    doc_center_urls: Mapping[str, str]
    help_center_urls: Mapping[str, str]
    github_account: str
    workers: int = 8
    timeout: float = 30.0
    retries: int = 4
    limit: int = 0
    force: bool = False
    dry_run: bool = False
    github_token: str | None = None
    github_include_forks: bool = False
    github_mirrors: tuple[str, ...] = ("https://ghproxy.net/",)
    github_excludes: tuple[str, ...] = DEFAULT_GITHUB_EXCLUDES
    github_repos: tuple[str, ...] = ()
    github_max_repos: int = 0
    github_traverse_tree: bool = False


@dataclass
class DocTask:
    """一篇待下载的文档。"""

    source: str
    locale: str
    title: str
    path: str
    page_url: str
    source_url: str
    updated_at: str = ""
    group: str = ""
    space: str = ""
    breadcrumb: list[str] = field(default_factory=list)
    repo: str = ""
    repo_url: str = ""
    branch: str = ""
    file_path: str = ""
    file: str = ""
    # fetch_mode == "html" 时，表示抓取仓库首页 HTML 并从中提取 README，
    # 而不是下载 raw Markdown（用于默认的“不遍历文件树”模式）。
    fetch_mode: str = ""
    html_source_url: str = ""

    @property
    def key(self) -> str:
        """增量状态键；source_url 能唯一标识文档源。"""
        return f"{self.source}|{self.locale}|{self.source_url}"


@dataclass
class TaskResult:
    status: str
    sha256: str = ""
    error: str = ""


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        LOG.warning("配置文件不存在：%s，使用内置默认值", path)
        return {}
    if yaml is None:
        raise CrawlerError(
            "读取 config.yaml 需要 PyYAML，请先执行：pip install -r requirements.txt"
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise CrawlerError(f"读取配置文件失败：{path}：{exc}") from exc
    if not isinstance(data, dict):
        raise CrawlerError(f"配置文件根节点必须是字典：{path}")
    return data


def _split_values(value: Any) -> tuple[str, ...]:
    """把 ``"a,b"`` / ``["a", "b"]`` 统一成字符串元组。"""
    if value is None:
        return ()
    if isinstance(value, str):
        items = re.split(r"[,;\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        raise CrawlerError(f"无法解析列表配置：{value!r}")
    return tuple(item.strip() for item in items if item and item.strip())


def _parse_sources(value: Any) -> tuple[str, ...]:
    raw = _split_values(value) or SOURCES
    sources: list[str] = []
    for item in raw:
        key = item.lower()
        if key not in SOURCE_ALIASES:
            raise CrawlerError(
                f"未知数据源 {item!r}，可选值：docs / help / github"
            )
        source = SOURCE_ALIASES[key]
        if source not in sources:
            sources.append(source)
    return tuple(sources)


def _parse_locales(value: Any) -> tuple[str, ...]:
    raw = _split_values(value) or LOCALES
    locales: list[str] = []
    for item in raw:
        key = item.lower()
        if key == "all":
            locales.extend(LOCALES)
            continue
        if key not in LOCALES:
            raise CrawlerError(f"未知语言 {item!r}，可选值：zh / en / all")
        if key not in locales:
            locales.append(key)
    return tuple(locales)


def _normalize_github_account(account: str) -> str:
    value = str(account or "").strip()
    if not value:
        raise CrawlerError("GitHub 账户不能为空")
    value = re.sub(
        r"^(?:https?://)?(?:www\.)?github\.com/",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = value.split("?", 1)[0].split("#", 1)[0].strip("/")
    value = value.split("/", 1)[0].lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", value):
        raise CrawlerError(f"不是有效的 GitHub 用户名或组织名：{account!r}")
    return value


def _site_map(cfg: Mapping[str, Any], prefix: str, defaults: Mapping[str, str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for locale in LOCALES:
        key = f"{prefix}_{locale}"
        value = cfg.get(key, defaults[locale])
        if value:
            result[locale] = str(value).strip()
    return result


def _int_value(value: Any, default: int, *, minimum: int = 0) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(parsed, minimum)


def _float_value(value: Any, default: float, *, minimum: float = 0.1) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(parsed, minimum)


def _bool_value(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


def load_settings(args: argparse.Namespace) -> Settings:
    config_path = Path(args.config).expanduser()
    if not config_path.is_absolute():
        config_path = (Path.cwd() / config_path).resolve()
    cfg = _read_yaml(config_path)

    configured_output = args.output_dir or cfg.get("output_dir") or "output"
    output_dir = Path(str(configured_output)).expanduser()
    if not output_dir.is_absolute():
        output_dir = (config_path.parent / output_dir).resolve()

    sources = _parse_sources(args.sources if args.sources is not None else cfg.get("sources"))
    locales = _parse_locales(args.locale if args.locale is not None else cfg.get("locales"))

    token = (
        args.github_token
        or cfg.get("github_token")
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
    )
    token = str(token).strip() if token else None

    mirrors = cfg.get("github_mirrors")
    if mirrors is None:
        mirror_list = ["https://ghproxy.net/"]
    elif isinstance(mirrors, str):
        mirror_list = [item.strip() for item in mirrors.split(",") if item.strip()]
    elif isinstance(mirrors, (list, tuple)):
        mirror_list = [str(item).strip() for item in mirrors if str(item).strip()]
    else:
        raise CrawlerError("github_mirrors 必须是列表或逗号分隔的字符串")
    if args.github_mirror:
        mirror_list.extend(args.github_mirror)
    mirror_list = [item if item.endswith("/") else f"{item}/" for item in mirror_list]

    excludes = list(DEFAULT_GITHUB_EXCLUDES)
    excludes.extend(_split_values(cfg.get("github_excludes")))
    if args.github_exclude:
        excludes.extend(args.github_exclude)

    repo_allowlist = _split_values(cfg.get("github_repos"))
    if args.github_repos:
        repo_allowlist = _split_values(args.github_repos)

    return Settings(
        output_dir=output_dir,
        sources=sources,
        locales=locales,
        doc_center_urls=_site_map(cfg, "doc_center", DEFAULT_DOC_CENTER_URLS),
        help_center_urls=_site_map(cfg, "help_center", DEFAULT_HELP_CENTER_URLS),
        github_account=_normalize_github_account(
            args.github_account
            or cfg.get("github_url")
            or DEFAULT_GITHUB_URL
        ),
        workers=_int_value(
            args.workers if args.workers is not None else cfg.get("workers"),
            8,
            minimum=1,
        ),
        timeout=_float_value(
            args.timeout if args.timeout is not None else cfg.get("timeout"), 30.0
        ),
        retries=_int_value(
            args.retries if args.retries is not None else cfg.get("retries"), 4
        ),
        limit=_int_value(args.limit if args.limit is not None else cfg.get("limit"), 0),
        force=bool(args.force),
        dry_run=bool(args.dry_run),
        github_token=token,
        github_include_forks=_bool_value(
            args.github_forks
            if args.github_forks is not None
            else cfg.get("github_include_forks"),
            False,
        ),
        github_mirrors=tuple(mirror_list),
        github_excludes=tuple(dict.fromkeys(excludes)),
        github_repos=repo_allowlist,
        github_max_repos=_int_value(
            args.github_max_repos
            if args.github_max_repos is not None
            else cfg.get("github_max_repos"),
            0,
        ),
        github_traverse_tree=_bool_value(
            args.github_tree
            if args.github_tree is not None
            else cfg.get("github_traverse_tree"),
            False,
        ),
    )


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
_MODULE_LOCK = threading.Lock()


def _load_module(name: str, path: Path) -> Any:
    """按文件路径加载同目录下的独立脚本（线程安全）。"""
    module = sys.modules.get(name)
    if module is not None:
        return module
    with _MODULE_LOCK:
        module = sys.modules.get(name)
        if module is not None:
            return module
        if not path.is_file():
            raise CrawlerError(f"找不到依赖脚本：{path}")
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise CrawlerError(f"无法加载模块：{path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module


def _origin(url: str) -> str:
    parts = urlsplit(str(url))
    if not parts.scheme or not parts.netloc:
        raise CrawlerError(f"不是有效的站点 URL：{url!r}")
    return f"{parts.scheme}://{parts.netloc}"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_component(text: Any, *, fallback: str = "untitled", max_bytes: int = 120) -> str:
    """把标题 / 路径片段转换成跨平台安全的文件名。"""
    value = str(text or "").strip()
    value = unicodedata.normalize("NFC", value)
    value = re.sub(r"[\x00-\x1f\x7f<>:\"/\\|?*]", "-", value)
    value = re.sub(r"\s+", " ", value)
    value = value.strip(" .")
    if not value:
        value = fallback
    if value.upper() in WINDOWS_RESERVED or value.split(".", 1)[0].upper() in WINDOWS_RESERVED:
        value = f"_{value}"
    encoded = value.encode("utf-8")
    if len(encoded) > max_bytes:
        value = encoded[:max_bytes].decode("utf-8", "ignore").rstrip(" .-")
    return value or fallback


def _dedupe_path(path: Path, used: set[str], disambiguator: str = "") -> Path:
    """为重复的输出路径追加后缀；大小写不敏感，避免 Windows/macOS 冲突。"""
    key = path.as_posix().casefold()
    if key not in used:
        used.add(key)
        return path

    stem, suffix, parent = path.stem, path.suffix, path.parent
    if disambiguator:
        hint = _safe_component(disambiguator, fallback="", max_bytes=40)
        if hint:
            candidate = parent / f"{stem} ({hint}){suffix}"
            if candidate.as_posix().casefold() not in used:
                used.add(candidate.as_posix().casefold())
                return candidate
    index = 2
    while True:
        candidate = parent / f"{stem} ({index}){suffix}"
        if candidate.as_posix().casefold() not in used:
            used.add(candidate.as_posix().casefold())
            return candidate
        index += 1


def _target_path(task: DocTask) -> Path:
    if task.source == "github":
        repo_name = task.repo.rsplit("/", 1)[-1] if task.repo else "unknown"
        parts = ["github", _safe_component(repo_name, max_bytes=100)]
        for part in PurePosixPath(task.file_path).parts:
            parts.append(_safe_component(part, fallback="_", max_bytes=180))
        path = Path(*parts)
        if path.suffix.lower() not in MARKDOWN_SUFFIXES:
            path = path.with_suffix(".md")
        return path

    root = "docs" if task.source == "docs" else "help"
    parts = [root, task.locale or "unknown"]
    if task.source == "docs":
        parts.append(_safe_component(task.group or "未分组", max_bytes=100))
        parts.append(_safe_component(task.space or "未分组", max_bytes=120))
    for crumb in task.breadcrumb:
        parts.append(_safe_component(crumb, max_bytes=120))
    filename = _safe_component(task.title or task.path, max_bytes=160)
    parts.append(f"{filename}.md")
    return Path(*parts)


def _plan_files(tasks: Sequence[DocTask]) -> None:
    used: set[str] = set()
    for task in tasks:
        disambiguator = task.file_path or task.path
        task.file = _dedupe_path(
            _target_path(task), used, disambiguator=disambiguator
        ).as_posix()


def _dedupe_tasks(tasks: Sequence[DocTask]) -> list[DocTask]:
    """去掉重复文档，避免同一来源被重复下载。"""
    seen: set[str] = set()
    unique: list[DocTask] = []
    for task in tasks:
        # 同一网页只抓一次；不同页面即使共用同一个 Markdown 源也保留。
        key = f"{task.source}|{task.locale}|{task.page_url or task.source_url}"
        if key in seen:
            continue
        seen.add(key)
        unique.append(task)
    return unique


def _apply_limit(tasks: Sequence[DocTask], limit: int) -> list[DocTask]:
    if limit <= 0:
        return list(tasks)
    counts: Counter[str] = Counter()
    kept: list[DocTask] = []
    for task in tasks:
        if counts[task.source] >= limit:
            continue
        counts[task.source] += 1
        kept.append(task)
    return kept


def _should_exclude_github_path(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".tmp-", suffix=path.suffix
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_json_atomic(path: Path, payload: Any) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _build_session(
    *,
    retries: int,
    timeout: float,
    headers: Mapping[str, str] | None = None,
    pool_size: int = 16,
) -> requests.Session:
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=pool_size)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            **dict(headers or {}),
        }
    )
    return session


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class HttpPool:
    """遍历 doc-cdn 时使用的线程安全 Session 池。"""

    def __init__(self, timeout: float, retries: int, workers: int) -> None:
        self.timeout = timeout
        self.retries = retries
        self.workers = workers
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = _build_session(
                retries=self.retries,
                timeout=self.timeout,
                headers={"Accept": "text/markdown, text/plain, */*"},
                pool_size=self.workers + 4,
            )
            self._local.session = session
        return session

    def get_text(self, url: str, *, referer: str | None = None) -> str:
        headers = {"Referer": referer} if referer else None
        try:
            response = self._session().get(
                url, timeout=(10, self.timeout), headers=headers
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            if getattr(exc.response, "status_code", None) == 404:
                raise DocumentMissing(f"HTTP 404：{url}") from exc
            raise DocumentFetchError(f"请求失败：{url}：{exc}") from exc
        return _decode_text(response.content)


# --------------------------------------------------------------------------- #
# 链接发现：文档中心 / 帮助中心
# --------------------------------------------------------------------------- #
def discover_doc_center(settings: Settings, locale: str) -> list[DocTask]:
    site_url = settings.doc_center_urls.get(locale)
    if not site_url:
        LOG.warning("配置中没有文档中心 %s 站点，跳过", locale)
        return []

    module = _load_module(
        "_unitree_doc_links",
        BASE_DIR / "unitree_doc_links" / "unitree_doc_links.py",
    )
    crawler = module.UnitreeDocsCrawler(
        site_base=_origin(site_url),
        locale=locale,
        timeout=settings.timeout,
        workers=settings.workers,
        retries=settings.retries,
    )
    tasks: list[DocTask] = []
    for item in crawler.crawl():
        source_url = str(item.get("source_url") or "").strip()
        if not source_url:
            LOG.debug("文档没有 Markdown 源：%s", item.get("page_url"))
            continue
        tasks.append(
            DocTask(
                source="docs",
                locale=locale,
                group=str(item.get("group") or ""),
                space=str(item.get("space") or ""),
                title=str(item.get("title") or item.get("path") or ""),
                path=str(item.get("path") or ""),
                breadcrumb=[str(value) for value in item.get("breadcrumb") or []],
                page_url=str(item.get("page_url") or ""),
                source_url=source_url,
                updated_at=str(
                    item.get("update_time") or item.get("updated_at") or ""
                ).strip(),
            )
        )
    LOG.info("%s（%s）：发现 %d 篇文档", SOURCE_LABELS["docs"], locale, len(tasks))
    return tasks


def discover_help_center(settings: Settings, locale: str) -> list[DocTask]:
    site_url = settings.help_center_urls.get(locale)
    if not site_url:
        LOG.warning("配置中没有帮助中心 %s 站点，跳过", locale)
        return []

    module = _load_module(
        "_unitree_help_center_links",
        BASE_DIR / "unitree_help_center_links" / "unitree_help_center_links.py",
    )
    crawler = module.UnitreeHelpCenterCrawler(
        locale=locale,
        timeout=settings.timeout,
        retries=settings.retries,
    )
    # 帮助中心的站点域名可通过配置覆盖（例如自定义镜像站点）
    crawler.site_base = _origin(site_url)

    tasks: list[DocTask] = []
    for item in crawler.crawl(articles_only=False):
        source_url = str(item.get("source_url") or "").strip()
        if not source_url:
            LOG.debug("帮助文档没有 Markdown 源：%s", item.get("page_url"))
            continue
        tasks.append(
            DocTask(
                source="help",
                locale=locale,
                title=str(item.get("title") or item.get("path") or ""),
                path=str(item.get("path") or ""),
                breadcrumb=[str(value) for value in item.get("breadcrumb") or []],
                page_url=str(item.get("page_url") or ""),
                source_url=source_url,
                updated_at=str(item.get("updated_at") or "").strip(),
            )
        )
    LOG.info("%s（%s）：发现 %d 篇文档", SOURCE_LABELS["help"], locale, len(tasks))
    return tasks


# --------------------------------------------------------------------------- #
# GitHub：仓库列表、文件树、raw 下载
# --------------------------------------------------------------------------- #
def _filter_github_repos(
    settings: Settings, repos: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """按配置过滤仓库：白名单、fork、数量上限。"""
    if settings.github_repos:
        allowed = {name.lower() for name in settings.github_repos}
        matched = [
            repo
            for repo in repos
            if str(repo.get("name", "")).lower() in allowed
            or str(repo.get("full_name", "")).lower() in allowed
        ]
        missing = allowed - {str(repo.get("name", "")).lower() for repo in matched}
        if missing:
            LOG.warning("以下仓库不存在或不是公开仓库：%s", ", ".join(sorted(missing)))
        repos = matched

    if not settings.github_include_forks:
        repos = [repo for repo in repos if not repo.get("fork")]

    if settings.github_max_repos > 0:
        repos = repos[: settings.github_max_repos]
    return [repo for repo in repos if isinstance(repo, dict)]


_EMBEDDED_DATA_RE = re.compile(
    r'<script type="application/json" data-target="react-app\.embeddedData">(.*?)</script>',
    re.DOTALL,
)
# 组织/用户仓库页里出现的非仓库子页面，链接抓取兜底时跳过。
_NON_REPO_PAGES = {
    "repositories",
    "packages",
    "people",
    "teams",
    "projects",
    "settings",
    "sponsoring",
    "followers",
    "following",
    "stars",
}


def _find_json_key(obj: Any, key: str) -> Iterator[Any]:
    """递归查找 JSON 中第一次出现的某个键（按深度优先顺序）。"""
    if isinstance(obj, dict):
        if key in obj:
            yield obj[key]
        for value in obj.values():
            yield from _find_json_key(value, key)
    elif isinstance(obj, list):
        for value in obj:
            yield from _find_json_key(value, key)


def _parse_github_repos_page(
    html: str, account: str
) -> tuple[list[dict[str, Any]], int]:
    """从组织仓库页 HTML 解析出仓库列表和总页数（解析失败返回空列表）。"""
    repos: list[dict[str, Any]] = []
    page_count = 0

    match = _EMBEDDED_DATA_RE.search(html)
    if match:
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            repo_nodes = next(_find_json_key(payload, "repositories"), None)
            if isinstance(repo_nodes, list):
                for node in repo_nodes:
                    if not isinstance(node, dict):
                        continue
                    name = str(node.get("name") or "").strip()
                    owner = str(node.get("owner") or account).strip()
                    if not name:
                        continue
                    full_name = f"{owner}/{name}"
                    updated_at = ""
                    last_updated = node.get("lastUpdated")
                    if isinstance(last_updated, dict):
                        updated_at = str(last_updated.get("timestamp") or "")
                    repos.append(
                        {
                            "name": name,
                            "full_name": full_name,
                            "html_url": f"{GITHUB_WEB}/{full_name}",
                            "description": str(node.get("description") or ""),
                            "fork": bool(node.get("isFork")),
                            "updated_at": updated_at,
                            "pushed_at": updated_at,
                            "default_branch": "",
                        }
                    )
            page_count_value = next(_find_json_key(payload, "pageCount"), None)
            if isinstance(page_count_value, int):
                page_count = page_count_value

    if not repos:
        # 兜底：直接抓取页面里的 /<account>/<name> 链接。
        pattern = re.compile(
            r'href="/%s/([A-Za-z0-9._-]+)"' % re.escape(account)
        )
        for name in dict.fromkeys(pattern.findall(html)):
            if name in _NON_REPO_PAGES:
                continue
            full_name = f"{account}/{name}"
            repos.append(
                {
                    "name": name,
                    "full_name": full_name,
                    "html_url": f"{GITHUB_WEB}/{full_name}",
                    "description": "",
                    "fork": False,
                    "updated_at": "",
                    "pushed_at": "",
                    "default_branch": "",
                }
            )

    return repos, page_count


def _github_repos_from_html(settings: Settings) -> list[dict[str, Any]]:
    """通过组织/用户仓库页 HTML 枚举仓库，完全不调用 GitHub API。"""
    session = _build_session(
        retries=settings.retries,
        timeout=settings.timeout,
        headers={"Accept": "text/html,application/xhtml+xml,*/*"},
        pool_size=2,
    )
    account = settings.github_account
    repos: list[dict[str, Any]] = []
    seen: set[str] = set()

    def collect(url: str, params: dict[str, Any]) -> None:
        for page in range(1, 100):
            try:
                response = session.get(
                    url,
                    params={**params, "page": page},
                    timeout=(10, settings.timeout),
                )
                response.raise_for_status()
                html = _decode_text(response.content)
            except requests.RequestException as exc:
                if page == 1:
                    LOG.debug("读取 GitHub 仓库页失败：%s：%s", url, exc)
                break

            page_repos, page_count = _parse_github_repos_page(html, account)
            for repo in page_repos:
                key = str(repo.get("full_name") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                repos.append(repo)

            if not page_repos:
                break
            if page_count and page >= page_count:
                break

    # 组织仓库页优先；个人账号则回退到主页的 Repositories 标签页。
    collect(f"{GITHUB_WEB}/orgs/{account}/repositories", {"type": "all"})
    if not repos:
        collect(f"{GITHUB_WEB}/{account}", {"tab": "repositories"})

    if not repos:
        LOG.warning(
            "无法从 GitHub 页面读取仓库列表（%s）。请检查网络，"
            "或改用 --github-tree 走官方 API。",
            account,
        )
    return _filter_github_repos(settings, repos)


class GitHubAPI:
    """GitHub REST API 客户端，带本地缓存以节省请求配额。"""

    def __init__(self, settings: Settings, cache_dir: Path) -> None:
        self.settings = settings
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.session = _build_session(
            retries=settings.retries,
            timeout=settings.timeout,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            pool_size=4,
        )
        if settings.github_token:
            self.session.headers["Authorization"] = f"Bearer {settings.github_token}"
        self.rate_limited = False
        self._warned_rate_limit = False

    # ---------------------------------------------------------------- 仓库列表
    def get_repos(self) -> list[dict[str, Any]]:
        module = _load_module(
            "_unitree_github_repos_links_module",
            BASE_DIR / "github_repos_links" / "github_repos_links.py",
        )
        cache_path = self.cache_dir / "repos.json"
        try:
            repos = module.get_all_repos(
                self.settings.github_account,
                token=self.settings.github_token,
                include_forks=self.settings.github_include_forks,
                sort="updated",
                timeout=self.settings.timeout,
                retries=self.settings.retries,
            )
        except Exception as exc:  # noqa: BLE001 - 缓存兜底后统一转成 CrawlerError
            cached = _read_json(cache_path)
            if isinstance(cached, dict) and isinstance(cached.get("repos"), list):
                LOG.warning("获取 GitHub 仓库列表失败，使用本地缓存：%s", exc)
                repos = cached["repos"]
            else:
                raise CrawlerError(f"获取 GitHub 仓库列表失败：{exc}") from exc
        else:
            _write_json_atomic(
                cache_path,
                {"fetched_at": _now_iso(), "repos": repos},
            )

        if not isinstance(repos, list):
            raise CrawlerError("GitHub 仓库列表格式异常")

        return _filter_github_repos(self.settings, repos)

    # ---------------------------------------------------------------- 文件树
    def _tree_cache_path(self, repo: dict[str, Any], branch: str) -> Path:
        full_name = str(repo.get("full_name") or repo.get("name") or "repo")
        key = f"{full_name}@{branch}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        safe = _safe_component(full_name.replace("/", "__"), max_bytes=80)
        return self.cache_dir / f"tree-{safe}-{digest}.json"

    def markdown_paths(self, repo: dict[str, Any]) -> list[str] | None:
        """返回仓库内全部 Markdown 路径；失败且无缓存时返回 None。"""
        full_name = str(repo.get("full_name") or "")
        branch = str(repo.get("default_branch") or "main")
        if not full_name:
            return None

        cache_path = self._tree_cache_path(repo, branch)
        cached = _read_json(cache_path)
        cached_paths: list[str] | None = None
        if isinstance(cached, dict) and isinstance(cached.get("paths"), list):
            cached_paths = [str(path) for path in cached["paths"]]

        # 仓库 pushed_at 没变时文件树一定没变，直接使用缓存，
        # 可避免每次运行都消耗 GitHub API 请求。
        if (
            isinstance(cached, dict)
            and cached_paths is not None
            and cached.get("repo_pushed_at")
            and cached.get("repo_pushed_at")
            == str(repo.get("pushed_at") or repo.get("updated_at") or "")
        ):
            return cached_paths

        if self.rate_limited:
            return cached_paths

        headers: dict[str, str] = {}
        if isinstance(cached, dict) and cached.get("etag"):
            headers["If-None-Match"] = str(cached["etag"])

        url = (
            f"{GITHUB_API}/repos/{full_name}/git/trees/"
            f"{quote(branch, safe='')}"
        )
        try:
            response = self.session.get(
                url,
                params={"recursive": "1"},
                headers=headers,
                timeout=(10, self.settings.timeout),
            )
        except requests.RequestException as exc:
            LOG.warning("获取 %s 文件树失败：%s", full_name, exc)
            return cached_paths

        if response.status_code == 304 and cached_paths is not None:
            return cached_paths
        if response.status_code in (403, 429):
            self.rate_limited = True
            if not self._warned_rate_limit:
                LOG.warning("GitHub API 配额已用尽，改用缓存或仅抓取 README。%s", _rate_limit_hint(response))
                self._warned_rate_limit = True
            return cached_paths
        if response.status_code == 404:
            LOG.warning("仓库不存在或为空：%s", full_name)
            return []
        if response.status_code >= 400:
            LOG.warning(
                "获取 %s 文件树失败（HTTP %s）", full_name, response.status_code
            )
            return cached_paths

        try:
            payload = response.json()
        except ValueError:
            LOG.warning("GitHub 返回的文件树不是合法 JSON：%s", full_name)
            return cached_paths

        tree = payload.get("tree") if isinstance(payload, dict) else None
        if not isinstance(tree, list):
            return cached_paths

        paths: list[str] = []
        for entry in tree:
            if not isinstance(entry, dict) or entry.get("type") != "blob":
                continue
            # 跳过符号链接，避免把链接目标路径当成 Markdown 正文
            if entry.get("mode") == "120000":
                continue
            path = str(entry.get("path") or "")
            if not path or not path.lower().endswith(MARKDOWN_SUFFIXES):
                continue
            if _should_exclude_github_path(path, self.settings.github_excludes):
                continue
            paths.append(path)

        if isinstance(payload, dict) and payload.get("truncated"):
            LOG.warning(
                "%s 的文件树被 GitHub 截断，可能遗漏部分文档（可设置 GITHUB_TOKEN 重试）",
                full_name,
            )

        _write_json_atomic(
            cache_path,
            {
                "repo": full_name,
                "branch": branch,
                "repo_pushed_at": str(
                    repo.get("pushed_at") or repo.get("updated_at") or ""
                ),
                "etag": response.headers.get("ETag", ""),
                "fetched_at": _now_iso(),
                "truncated": bool(payload.get("truncated")) if isinstance(payload, dict) else False,
                "paths": paths,
            },
        )

        remaining = response.headers.get("X-RateLimit-Remaining")
        if remaining == "0":
            self.rate_limited = True
        return paths


class GitHubRawFetcher:
    """按顺序尝试直连、镜像和 GitHub API 下载 raw 文件。"""

    def __init__(self, settings: Settings) -> None:
        self.timeout = settings.timeout
        self.mirrors = settings.github_mirrors
        # raw 下载不做 urllib3 层的重试，避免直连被阻断时长时间等待；
        # 多次尝试由镜像列表和 API 兜底完成。
        self.session = _build_session(
            retries=0,
            timeout=settings.timeout,
            headers={"Accept": "*/*"},
            pool_size=settings.workers + 4,
        )
        self.token = settings.github_token
        self._preferred = 0
        self._direct_ok: bool | None = None
        self._probe_lock = threading.Lock()
        self._lock = threading.Lock()

    @staticmethod
    def direct_url(full_name: str, branch: str, path: str) -> str:
        return (
            f"{GITHUB_RAW}/{full_name}/{quote(branch, safe='')}/"
            f"{quote(path, safe='/')}"
        )

    def _direct_request(
        self, url: str
    ) -> tuple[requests.Response | None, str | None]:
        """尝试直连 raw；同一进程内只探测一次是否可用。"""
        with self._lock:
            status = self._direct_ok

        if status is False:
            return None, None
        if status is True:
            try:
                return self.session.get(url, timeout=(10, self.timeout)), None
            except requests.RequestException as exc:
                return None, f"direct: {exc}"

        # 状态未知时只允许一个线程探测，其余线程等它的结论，
        # 避免每个并发任务都去撞一次被阻断的 raw.githubusercontent.com。
        if not self._probe_lock.acquire(blocking=False):
            self._probe_lock.acquire()
            self._probe_lock.release()
            with self._lock:
                if self._direct_ok is False:
                    return None, None
            try:
                return self.session.get(url, timeout=(10, self.timeout)), None
            except requests.RequestException as exc:
                return None, f"direct: {exc}"

        try:
            try:
                response = self.session.get(url, timeout=(5, 8))
            except requests.RequestException as exc:
                with self._lock:
                    self._direct_ok = False
                return None, f"direct: {exc}"
            with self._lock:
                self._direct_ok = True
            return response, None
        finally:
            self._probe_lock.release()

    def _candidates(
        self, full_name: str, branch: str, path: str
    ) -> list[tuple[str, str, dict[str, str]]]:
        direct = self.direct_url(full_name, branch, path)
        candidates: list[tuple[str, str, dict[str, str]]] = [("direct", direct, {})]
        for mirror in self.mirrors:
            candidates.append((f"mirror:{mirror}", mirror + direct, {}))
        api_url = (
            f"{GITHUB_API}/repos/{full_name}/contents/"
            f"{quote(path, safe='/')}"
        )
        api_headers = {
            "Accept": "application/vnd.github.raw",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            api_headers["Authorization"] = f"Bearer {self.token}"
        candidates.append(("api", api_url, api_headers))
        return candidates

    def fetch_bytes(self, full_name: str, branch: str, path: str) -> bytes:
        candidates = self._candidates(full_name, branch, path)
        with self._lock:
            preferred = min(self._preferred, len(candidates) - 1)

        order = [preferred] + [i for i in range(len(candidates)) if i != preferred]
        errors: list[str] = []
        for index in order:
            kind, url, headers = candidates[index]
            if kind == "direct":
                response, error = self._direct_request(url)
                if error:
                    errors.append(error)
                if response is None:
                    continue
            else:
                try:
                    response = self.session.get(
                        url,
                        params={"ref": branch} if kind == "api" else None,
                        headers=headers or None,
                        timeout=(10, self.timeout),
                    )
                except requests.RequestException as exc:
                    errors.append(f"{kind}: {exc}")
                    continue

            if response.status_code == 200:
                with self._lock:
                    self._preferred = index
                return response.content
            if response.status_code == 404:
                raise DocumentMissing(f"文件不存在：{full_name}/{path}")
            if response.status_code == 403 and kind == "api":
                errors.append(f"api: {_rate_limit_hint(response)}")
            else:
                errors.append(f"{kind}: HTTP {response.status_code}")

        raise DocumentFetchError(
            f"无法下载 {full_name}/{path}；尝试结果：{'；'.join(errors[-3:])}"
        )

    def fetch_text(self, full_name: str, branch: str, path: str) -> str:
        return _decode_text(self.fetch_bytes(full_name, branch, path))

    def image_prefix(self) -> str:
        """返回当前实际可用的 raw 镜像前缀；直连可用时返回空字符串。"""
        with self._lock:
            preferred = self._preferred
        if 0 < preferred <= len(self.mirrors):
            return self.mirrors[preferred - 1]
        return ""


def _rate_limit_hint(response: requests.Response) -> str:
    reset = response.headers.get("X-RateLimit-Reset", "")
    if reset.isdigit():
        reset_at = datetime.fromtimestamp(int(reset)).astimezone()
        return f"配额将于 {reset_at:%Y-%m-%d %H:%M:%S} 重置"
    return "请稍后重试或设置 GITHUB_TOKEN"


def discover_github(settings: Settings, cache_dir: Path) -> list[DocTask]:
    if settings.github_traverse_tree:
        # 遍历文件树需要调用 GitHub API 拿文件树，仓库列表也走 API。
        api = GitHubAPI(settings, cache_dir)
        repos = api.get_repos()
    else:
        # 默认模式：仓库列表也从组织页 HTML 读取，全程不调用 GitHub API。
        repos = _github_repos_from_html(settings)

    if not repos:
        LOG.warning("GitHub 账户下没有找到仓库：%s", settings.github_account)
        return []

    LOG.info("GitHub（%s）：发现 %d 个代码仓库", settings.github_account, len(repos))
    tasks: list[DocTask] = []
    for repo in repos:
        full_name = str(repo.get("full_name") or "")
        repo_name = str(repo.get("name") or full_name.split("/")[-1])
        repo_url = str(repo.get("html_url") or f"{GITHUB_WEB}/{full_name}")
        updated_at = str(repo.get("pushed_at") or repo.get("updated_at") or "")
        if not full_name:
            continue

        if not settings.github_traverse_tree:
            # 默认模式：不调用文件树接口，直接读取仓库首页 HTML，
            # 从中提取渲染好的最外层 README，再转成 Markdown。
            repo_root = f"{GITHUB_WEB}/{full_name}"
            tasks.append(
                DocTask(
                    source="github",
                    locale="",
                    title=f"{repo_name}/README.md",
                    path="README.md",
                    page_url=repo_root,
                    source_url=repo_root,
                    updated_at=updated_at,
                    repo=full_name,
                    repo_url=repo_url,
                    branch="",
                    file_path="README.md",
                    fetch_mode="html",
                    html_source_url=repo_root,
                )
            )
            continue

        branch = str(repo.get("default_branch") or "main")
        paths = api.markdown_paths(repo)
        if paths is None:
            LOG.warning("%s：无法读取文件树，仅抓取 README.md", full_name)
            paths = ["README.md"]

        for path in paths:
            tasks.append(
                DocTask(
                    source="github",
                    locale="",
                    title=f"{repo_name}/{path}",
                    path=path,
                    page_url=(
                        f"{GITHUB_WEB}/{full_name}/blob/"
                        f"{quote(branch, safe='')}/{quote(path, safe='/')}"
                    ),
                    source_url=GitHubRawFetcher.direct_url(full_name, branch, path),
                    updated_at=updated_at,
                    repo=full_name,
                    repo_url=repo_url,
                    branch=branch,
                    file_path=path,
                )
            )

    LOG.info(
        "%s：发现 %d 个 Markdown 文档（来自 %d 个仓库）",
        SOURCE_LABELS["github"],
        len(tasks),
        len(repos),
    )
    return tasks


# --------------------------------------------------------------------------- #
# Markdown 处理
# --------------------------------------------------------------------------- #
_HTML_DOC_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html\b)", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)\n]*)\)")
_HTML_IMG_RE = re.compile(
    r"(<img\b[^>]*?\bsrc\s*=\s*)([\"'])(.*?)\2", re.IGNORECASE | re.DOTALL
)
_HTML_A_RE = re.compile(
    r"(<a\b[^>]*?\bhref\s*=\s*)([\"'])(.*?)\2", re.IGNORECASE | re.DOTALL
)
_ABSOLUTE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _quote_url(url: str) -> str:
    parts = urlsplit(url)
    path = quote(parts.path, safe="/:@%+~!$&'()*+,;=-._")
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _resolve_github_url(dest: str, *, base: str) -> str | None:
    dest = dest.strip()
    if not dest or dest.startswith("#") or dest.startswith("//"):
        return None
    if dest.startswith("data:") or _ABSOLUTE_RE.match(dest):
        return None
    if dest.startswith("/"):
        dest = dest.lstrip("/")
    return _quote_url(urljoin(base, dest))


def _resolve_github_markdown(
    text: str,
    task: DocTask,
    image_prefix: str = "",
) -> str:
    """把 GitHub Markdown 中的相对图片/链接改成可访问的绝对地址。"""
    file_dir = PurePosixPath(task.file_path).parent
    dir_part = "" if str(file_dir) in (".", "") else f"{str(file_dir).strip('/')}/"
    raw_base = (
        f"{GITHUB_RAW}/{task.repo}/{quote(task.branch, safe='')}/"
        f"{quote(dir_part, safe='/')}"
    )
    blob_base = (
        f"{GITHUB_WEB}/{task.repo}/blob/{quote(task.branch, safe='')}/"
        f"{quote(dir_part, safe='/')}"
    )

    def replace_link(match: re.Match[str]) -> str:
        bang, alt, inner = match.group(1), match.group(2), match.group(3).strip()
        if not inner:
            return match.group(0)
        if inner.startswith("<"):
            end = inner.find(">")
            if end == -1:
                return match.group(0)
            dest, rest = inner[1:end], inner[end + 1 :].strip()
        else:
            pieces = inner.split(None, 1)
            dest = pieces[0]
            rest = pieces[1].strip() if len(pieces) > 1 else ""
        if bang:
            if dest.startswith(f"{GITHUB_RAW}/"):
                resolved = f"{image_prefix}{dest}" if image_prefix else dest
            else:
                resolved = _resolve_github_url(dest, base=raw_base)
                if resolved and image_prefix:
                    resolved = f"{image_prefix}{resolved}"
        else:
            resolved = _resolve_github_url(dest, base=blob_base)
        if not resolved:
            return match.group(0)
        target = f"<{resolved}>" if re.search(r"\s", resolved) else resolved
        suffix = f" {rest}" if rest else ""
        return f"{bang}[{alt}]({target}{suffix})"

    def replace_attr(match: re.Match[str], *, image: bool) -> str:
        prefix, quote_char, dest = match.group(1), match.group(2), match.group(3)
        if image and dest.startswith(f"{GITHUB_RAW}/"):
            resolved = f"{image_prefix}{dest}" if image_prefix else dest
        else:
            resolved = _resolve_github_url(dest, base=raw_base if image else blob_base)
            if resolved and image and image_prefix:
                resolved = f"{image_prefix}{resolved}"
        if not resolved:
            return match.group(0)
        return f"{prefix}{quote_char}{resolved}{quote_char}"

    text = _MD_LINK_RE.sub(replace_link, text)
    text = _HTML_IMG_RE.sub(lambda match: replace_attr(match, image=True), text)
    text = _HTML_A_RE.sub(lambda match: replace_attr(match, image=False), text)
    return text


def _prepare_markdown(
    text: str,
    task: DocTask,
    image_prefix: str = "",
) -> str:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if _HTML_DOC_RE.match(text):
        converted = None
        try:
            utils = _load_module(
                "_unitree_crawler_utils", BASE_DIR / "utils.py"
            )
            converted = utils.html_to_md(text)
        except Exception as exc:  # noqa: BLE001 - HTML 兜底失败时保留原文
            LOG.debug("HTML 转 Markdown 失败%s：%s", task.page_url, exc)
        if converted and converted.strip():
            text = converted
            LOG.debug("已把 HTML 文档转换为 Markdown：%s", task.page_url)
        elif task.fetch_mode == "html":
            # GitHub 首页 HTML 模式下，找不到 README 视为空文档，
            # 而不是把整页 HTML 当成正文保存。
            raise EmptyDocument("仓库首页未找到 README 内容")

    # 从仓库首页 HTML 提取的 README 已经渲染为绝对链接，
    # 无需再做相对路径改写；raw Markdown 才需要。
    if task.source == "github" and task.fetch_mode != "html":
        text = _resolve_github_markdown(
            text, task, image_prefix=image_prefix
        )

    text = text.strip("\n")
    if not text.strip():
        raise EmptyDocument("文档内容为空")
    return text + "\n"


def _yaml_string(value: Any) -> str:
    return json.dumps(str(value).replace("\n", " "), ensure_ascii=False)


def _frontmatter(task: DocTask) -> str:
    lines = ["---", f"title: {_yaml_string(task.title)}", f"source: {_yaml_string(task.source)}"]
    if task.locale:
        lines.append(f"locale: {_yaml_string(task.locale)}")
    if task.group:
        lines.append(f"group: {_yaml_string(task.group)}")
    if task.space:
        lines.append(f"space: {_yaml_string(task.space)}")
    if task.repo:
        lines.append(f"repo: {_yaml_string(task.repo)}")
    if task.repo_url:
        lines.append(f"repo_url: {_yaml_string(task.repo_url)}")
    if task.branch:
        lines.append(f"branch: {_yaml_string(task.branch)}")
    if task.file_path:
        lines.append(f"file_path: {_yaml_string(task.file_path)}")
    if task.path:
        lines.append(f"path: {_yaml_string(task.path)}")
    if task.breadcrumb:
        lines.append(
            "breadcrumb: "
            + json.dumps(task.breadcrumb, ensure_ascii=False)
        )
    if task.page_url:
        lines.append(f"page_url: {_yaml_string(task.page_url)}")
    if task.source_url:
        lines.append(f"source_url: {_yaml_string(task.source_url)}")
    if task.updated_at:
        lines.append(f"updated_at: {_yaml_string(task.updated_at)}")
    lines.extend(["---", "", ""])
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 下载与写盘
# --------------------------------------------------------------------------- #
def _load_state(path: Path) -> dict[str, dict[str, Any]]:
    payload = _read_json(path)
    if not isinstance(payload, dict):
        return {}
    if payload.get("version") != STATE_VERSION:
        LOG.warning("忽略不兼容的增量状态文件：%s", path)
        return {}
    documents = payload.get("documents")
    return documents if isinstance(documents, dict) else {}


def _save_state(path: Path, state: Mapping[str, Any]) -> None:
    _write_json_atomic(
        path,
        {
            "version": STATE_VERSION,
            "updated_at": _now_iso(),
            "documents": dict(sorted(state.items())),
        },
    )


def _fetch_task_text(
    task: DocTask,
    settings: Settings,
    http: HttpPool,
    raw: GitHubRawFetcher,
) -> str:
    if task.source == "github":
        if task.fetch_mode == "html":
            url = task.html_source_url or task.source_url
            if not url:
                raise DocumentFetchError("GitHub HTML 任务缺少页面地址")
            return http.get_text(url, referer=url)
        if not task.repo or not task.branch or not task.file_path:
            raise DocumentFetchError("GitHub 任务缺少仓库信息")
        return raw.fetch_text(task.repo, task.branch, task.file_path)

    if not task.source_url:
        raise DocumentFetchError("文档缺少 Markdown 源地址")
    return http.get_text(task.source_url, referer=task.page_url or None)


def _process_task(
    index: int,
    task: DocTask,
    settings: Settings,
    http: HttpPool,
    raw: GitHubRawFetcher,
    state: dict[str, dict[str, Any]],
    state_lock: threading.Lock,
) -> tuple[int, TaskResult]:
    target = settings.output_dir / task.file
    entry = state.get(task.key)

    # 上次已确认是空文档（帮助中心的栏目页常见）时，不再重复请求。
    if (
        not settings.force
        and isinstance(entry, dict)
        and entry.get("empty")
        and entry.get("updated_at") == task.updated_at
    ):
        return index, TaskResult("empty", error="文档内容为空")

    if (
        not settings.force
        and isinstance(entry, dict)
        and entry.get("file") == task.file
        and target.is_file()
        and (
            not task.updated_at
            or entry.get("updated_at") == task.updated_at
        )
    ):
        return index, TaskResult(
            "skipped",
            sha256=str(entry.get("sha256") or ""),
        )

    try:
        source_text = _fetch_task_text(task, settings, http, raw)
        image_prefix = raw.image_prefix() if task.source == "github" else ""
        body = _prepare_markdown(
            source_text, task, image_prefix=image_prefix
        )
    except DocumentMissing as exc:
        LOG.debug("文档不存在：%s（%s）", task.page_url or task.source_url, exc)
        return index, TaskResult("failed", error=str(exc))
    except EmptyDocument:
        with state_lock:
            state[task.key] = {
                "file": task.file,
                "title": task.title,
                "updated_at": task.updated_at,
                "sha256": "",
                "empty": True,
                "crawled_at": _now_iso(),
            }
        return index, TaskResult("empty", error="文档内容为空")
    except Exception as exc:  # noqa: BLE001 - 单篇失败不影响整体抓取
        LOG.warning("抓取失败：%s：%s", task.page_url or task.source_url, exc)
        return index, TaskResult("failed", error=str(exc))

    content = _frontmatter(task) + body
    sha256 = _sha256_text(content)

    try:
        old_content = target.read_text(encoding="utf-8") if target.is_file() else None
        if old_content == content:
            status = "unchanged"
        else:
            _write_text_atomic(target, content)
            status = "saved"
    except (OSError, UnicodeDecodeError) as exc:
        LOG.warning("写入失败：%s：%s", target, exc)
        return index, TaskResult("failed", error=f"写入失败：{exc}")

    with state_lock:
        state[task.key] = {
            "file": task.file,
            "title": task.title,
            "updated_at": task.updated_at,
            "sha256": sha256,
            "crawled_at": _now_iso(),
        }
    return index, TaskResult(status, sha256=sha256)


# --------------------------------------------------------------------------- #
# 索引与汇总
# --------------------------------------------------------------------------- #
INDEX_FIELDS = (
    "source",
    "locale",
    "group",
    "space",
    "repo",
    "title",
    "path",
    "updated_at",
    "page_url",
    "source_url",
    "file",
    "sha256",
    "status",
    "error",
)


def _index_entry(task: DocTask, result: TaskResult) -> dict[str, Any]:
    return {
        "source": task.source,
        "locale": task.locale,
        "group": task.group,
        "space": task.space,
        "repo": task.repo,
        "title": task.title,
        "path": task.path,
        "updated_at": task.updated_at,
        "page_url": task.page_url,
        "source_url": task.source_url,
        "file": task.file,
        "sha256": result.sha256,
        "status": result.status,
        "error": result.error,
    }


def _write_index(
    settings: Settings,
    tasks: Sequence[DocTask],
    results: Sequence[TaskResult],
) -> dict[str, dict[str, int]]:
    entries = [
        _index_entry(task, result) for task, result in zip(tasks, results)
    ]
    summary: dict[str, Counter[str]] = defaultdict(Counter)
    for entry in entries:
        summary[entry["source"]][entry["status"]] += 1
    summary_payload = {
        source: {**dict(counter), "total": sum(counter.values())}
        for source, counter in summary.items()
    }

    # 只抓部分数据源/仓库时，保留索引中仍然存在的历史条目，
    # 避免一次子集运行把整份 index.json 覆盖成只包含本次抓取的内容。
    index_path = settings.output_dir / INDEX_JSON
    existing = _read_json(index_path)
    current_files = {entry["file"] for entry in entries}
    merged = list(entries)
    if isinstance(existing, dict) and isinstance(existing.get("documents"), list):
        for old in existing["documents"]:
            if not isinstance(old, dict):
                continue
            old_file = str(old.get("file") or "")
            if not old_file or old_file in current_files:
                continue
            exists = (settings.output_dir / old_file).is_file()
            if exists or old.get("status") == "empty":
                merged.append(old)

    merged_summary: dict[str, Counter[str]] = defaultdict(Counter)
    for entry in merged:
        merged_summary[str(entry.get("source") or "")][str(entry.get("status") or "")] += 1
    merged_summary_payload = {
        source: {**dict(counter), "total": sum(counter.values())}
        for source, counter in merged_summary.items()
    }

    _write_json_atomic(
        index_path,
        {
            "generated_at": _now_iso(),
            "github_account": settings.github_account,
            "summary": merged_summary_payload,
            "documents": merged,
        },
    )

    settings.output_dir.mkdir(parents=True, exist_ok=True)
    with (settings.output_dir / INDEX_CSV).open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        writer = csv.DictWriter(
            handle, fieldnames=INDEX_FIELDS, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(merged)

    return summary_payload


def _print_summary(
    settings: Settings,
    summary: Mapping[str, Mapping[str, int]],
    elapsed: float,
) -> None:
    print("")
    print("抓取完成" + ("（dry-run，未写入文件）" if settings.dry_run else ""))
    print("-" * 72)
    for source in settings.sources:
        counts = summary.get(source, {})
        print(
            f"{SOURCE_LABELS[source]:<12} 共 {counts.get('total', 0):>5} | "
            f"新保存 {counts.get('saved', 0):>4} | "
            f"未变化 {counts.get('unchanged', 0):>4} | "
            f"跳过 {counts.get('skipped', 0):>4} | "
            f"空文档 {counts.get('empty', 0):>3} | "
            f"失败 {counts.get('failed', 0):>3}"
        )
    print("-" * 72)
    print(f"输出目录：{settings.output_dir}")
    if not settings.dry_run:
        print(f"索引文件：{settings.output_dir / INDEX_JSON}")
        print(f"表格索引：{settings.output_dir / INDEX_CSV}")
    print(f"耗时：{elapsed:.1f} 秒")


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def _discover_with_retry(label: str, func: Any, *, attempts: int = 2) -> Any:
    """目录树接口偶发超时时，整体重试一次。"""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - 由调用方记录并决定是否继续
            last_error = exc
            if attempt < attempts:
                LOG.warning("%s 失败，3 秒后重试：%s", label, exc)
                time.sleep(3)
    assert last_error is not None
    raise last_error


def discover_all(settings: Settings) -> tuple[list[DocTask], int]:
    tasks: list[DocTask] = []
    fatal_errors = 0

    if "docs" in settings.sources:
        for locale in settings.locales:
            try:
                tasks.extend(
                    _discover_with_retry(
                        f"文档中心（{locale}）",
                        lambda locale=locale: discover_doc_center(settings, locale),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 一个站点失败不影响其他来源
                LOG.error("文档中心（%s）链接采集失败：%s", locale, exc)
                fatal_errors += 1

    if "help" in settings.sources:
        for locale in settings.locales:
            try:
                tasks.extend(
                    _discover_with_retry(
                        f"帮助中心（{locale}）",
                        lambda locale=locale: discover_help_center(settings, locale),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                LOG.error("帮助中心（%s）链接采集失败：%s", locale, exc)
                fatal_errors += 1

    if "github" in settings.sources:
        try:
            tasks.extend(
                _discover_with_retry(
                    "GitHub 文档发现",
                    lambda: discover_github(
                        settings, settings.output_dir / ".cache" / "github"
                    ),
                )
            )
        except Exception as exc:  # noqa: BLE001
            LOG.error("GitHub 文档发现失败：%s", exc)
            fatal_errors += 1

    return tasks, fatal_errors


def run(settings: Settings) -> int:
    started = time.monotonic()
    settings.output_dir.mkdir(parents=True, exist_ok=True)

    tasks, fatal_errors = discover_all(settings)
    tasks = _apply_limit(_dedupe_tasks(tasks), settings.limit)
    if not tasks:
        LOG.error("没有发现任何可抓取的文档")
        return 1

    _plan_files(tasks)

    if settings.dry_run:
        summary: dict[str, Counter[str]] = defaultdict(Counter)
        for task in tasks:
            summary[task.source]["planned"] += 1
        for source, counter in summary.items():
            counter["total"] = counter["planned"]
        sample = tasks[: min(10, len(tasks))]
        print(f"将抓取 {len(tasks)} 篇文档（dry-run）")
        for task in sample:
            print(f"  {task.file}")
        if len(tasks) > len(sample):
            print(f"  ... 其余 {len(tasks) - len(sample)} 篇")
        _print_summary(settings, summary, time.monotonic() - started)
        return 0 if fatal_errors == 0 else 1

    http = HttpPool(settings.timeout, settings.retries, settings.workers)
    raw = GitHubRawFetcher(settings)
    state_path = settings.output_dir / STATE_FILENAME
    state = _load_state(state_path)
    state_lock = threading.Lock()
    results: list[TaskResult | None] = [None] * len(tasks)

    LOG.info(
        "开始下载 %d 篇文档（并发 %d，超时 %.0f 秒）",
        len(tasks),
        settings.workers,
        settings.timeout,
    )
    completed = 0
    with ThreadPoolExecutor(max_workers=settings.workers) as executor:
        futures = {
            executor.submit(
                _process_task,
                index,
                task,
                settings,
                http,
                raw,
                state,
                state_lock,
            ): index
            for index, task in enumerate(tasks)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                result_index, result = future.result()
            except Exception as exc:  # noqa: BLE001 - 线程池兜底
                LOG.warning("任务异常：%s", exc)
                result_index, result = index, TaskResult("failed", error=str(exc))
            results[result_index] = result
            completed += 1
            if completed % 25 == 0 or completed == len(tasks):
                LOG.info("进度：%d/%d", completed, len(tasks))

    final_results = [
        result if result is not None else TaskResult("failed", error="任务未完成")
        for result in results
    ]
    try:
        _save_state(state_path, state)
    except OSError as exc:
        LOG.warning("保存增量状态失败：%s：%s", state_path, exc)
    summary = _write_index(settings, tasks, final_results)
    _print_summary(settings, summary, time.monotonic() - started)

    failed = sum(counts.get("failed", 0) for counts in summary.values())
    if failed and failed == len(final_results):
        LOG.error("所有文档都抓取失败，请检查网络或配置")
        return 1
    return 0 if fatal_errors == 0 else 1


# --------------------------------------------------------------------------- #
# 面向代码调用的入口
# --------------------------------------------------------------------------- #
class UnitreeCrawler:
    """宇树文档爬取器。

    命令行会读取 ``config.yaml``；在代码中也可以直接构造：

        from unitree_crawler import UnitreeCrawler

        crawler = UnitreeCrawler(sources=("docs",), locales=("zh",), limit=5)
        crawler.run()

    所有参数都是可选的，未指定的参数回退到 ``config.yaml`` 或内置默认值。
    """

    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        sources: Sequence[str] | str | None = None,
        locales: Sequence[str] | str | None = None,
        output_dir: str | Path | None = None,
        workers: int | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        limit: int | None = None,
        force: bool = False,
        dry_run: bool = False,
        github_account: str | None = None,
        github_token: str | None = None,
        github_repos: Sequence[str] | str | None = None,
        github_max_repos: int | None = None,
        github_forks: bool | None = None,
        github_mirrors: Sequence[str] | None = None,
        github_excludes: Sequence[str] | None = None,
        github_tree: bool | None = None,
    ) -> None:
        args = argparse.Namespace(
            config=Path(config_path) if config_path else BASE_DIR / "config.yaml",
            sources=sources,
            locale=locales,
            output_dir=Path(output_dir) if output_dir else None,
            workers=workers,
            timeout=timeout,
            retries=retries,
            limit=limit,
            force=force,
            dry_run=dry_run,
            github_account=github_account,
            github_token=github_token,
            github_repos=github_repos,
            github_max_repos=github_max_repos,
            github_forks=github_forks,
            github_mirror=(
                list(github_mirrors) if github_mirrors is not None else None
            ),
            github_exclude=(
                list(github_excludes) if github_excludes is not None else None
            ),
            github_tree=github_tree,
            verbose=False,
            quiet=False,
        )
        self.settings = load_settings(args)

    def discover(self) -> list[DocTask]:
        """只发现文档，不下载。"""
        tasks, _ = discover_all(self.settings)
        tasks = _apply_limit(_dedupe_tasks(tasks), self.settings.limit)
        _plan_files(tasks)
        return tasks

    def run(self) -> int:
        """执行抓取；返回进程退出码（0 表示成功）。"""
        return run(self.settings)

    def crawl(self) -> int:
        """``run`` 的别名。"""
        return self.run()


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="自动抓取宇树文档中心、帮助中心和 GitHub 仓库文档并保存为 Markdown",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python unitree_crawler.py\n"
            "  python unitree_crawler.py --sources docs --locale zh\n"
            "  python unitree_crawler.py --sources help --locale zh --limit 20\n"
            "  python unitree_crawler.py --sources github --github-repos unitree_sdk2_python\n"
            "  python unitree_crawler.py --dry-run\n"
            "  python unitree_crawler.py --force\n"
            "  GITHUB_TOKEN=ghp_xxx python unitree_crawler.py --sources github"
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=BASE_DIR / "config.yaml",
        help="配置文件路径（默认：脚本同目录下 config.yaml）",
    )
    parser.add_argument(
        "--sources",
        help="抓取的数据源，逗号分隔：docs,help,github（默认读取配置或全部）",
    )
    parser.add_argument(
        "--locale",
        help="抓取语言，逗号分隔：zh,en，或 all（默认读取配置或全部）",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        help="输出目录（默认读取配置中的 output_dir）",
    )
    parser.add_argument("--workers", type=int, help="并发下载数（默认 8）")
    parser.add_argument("--timeout", type=float, help="单请求超时秒数（默认 30）")
    parser.add_argument("--retries", type=int, help="失败重试次数（默认 4）")
    parser.add_argument(
        "--limit",
        type=int,
        help="每个数据源最多抓取多少篇（用于测试，默认不限制）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略增量状态，强制重新下载全部文档",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只发现文档并显示计划，不下载、不写文件",
    )
    parser.add_argument(
        "--github-account",
        help="GitHub 用户名/组织名；默认读取配置中的 github_url",
    )
    parser.add_argument(
        "--github-token",
        help="GitHub token；建议改用环境变量 GITHUB_TOKEN，避免出现在命令历史中",
    )
    parser.add_argument(
        "--github-repos",
        help="只抓取指定仓库，逗号分隔（例如 unitree_sdk2_python,unitree_ros2）",
    )
    parser.add_argument(
        "--github-max-repos",
        type=int,
        help="最多抓取多少个仓库（默认不限制）",
    )
    parser.add_argument(
        "--github-forks",
        action="store_true",
        default=None,
        help="包含 fork 仓库（默认不包含）",
    )
    parser.add_argument(
        "--github-mirror",
        action="append",
        help="GitHub raw 镜像前缀，可重复指定；直连失败时按顺序尝试",
    )
    parser.add_argument(
        "--github-exclude",
        action="append",
        help="排除的仓库内路径 glob（可重复，例如 'third_party/*'）",
    )
    parser.add_argument(
        "--github-tree",
        action="store_true",
        default=None,
        help="遍历 GitHub 仓库文件树抓取全部 Markdown；默认关闭，仅读取仓库首页 HTML 提取最外层 README",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    parser.add_argument("-q", "--quiet", action="store_true", help="不输出进度日志")
    return parser


def _setup_logging(args: argparse.Namespace) -> None:
    level = logging.WARNING if args.quiet else (logging.DEBUG if args.verbose else logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(message)s",
        stream=sys.stderr,
    )
    # requests/urllib3 的调试日志过于嘈杂，保留警告即可
    for name in ("urllib3", "requests"):
        logging.getLogger(name).setLevel(logging.WARNING)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args)

    try:
        settings = load_settings(args)
    except CrawlerError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    try:
        return run(settings)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    except CrawlerError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        raise SystemExit(0) from None
