"""Manage a NotionNext blog from AstrBot through natural language.

The plugin registers LLM tools only; it adds no commands. The model decides
which tool to call from what the user says, and every tool returns text for
the model to work with.
"""

import asyncio
import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

from .notion_blog.client import DEFAULT_BASE_URL, NotionClient
from .notion_blog.errors import BlogError, NotionError
from .notion_blog.media import (
    SINGLE_PART_LIMIT,
    download_image,
    read_file_limited,
    sniff_image,
)
from .notion_blog.schema import (
    FIELDS,
    INVISIBLE,
    LABELS,
    OPTION_TYPES,
    PUBLISHED,
    BlogSchema,
    Post,
    compact_id,
    extract_id,
    plain_text,
    rich_text,
)
from .notion_blog.site import (
    LIST_PATHS,
    SiteConfig,
    affected_paths,
    post_path,
    post_url,
    revalidate,
)

# How long the column definitions of the database are reused.
SCHEMA_TTL = 300.0
# Notion caps a request at 500 KB; leave room for properties and JSON escapes.
MAX_MARKDOWN_BYTES = 400_000
# Event extra set on the message that registered a delete request.
DELETE_MARK = "notion_blog_delete_requested"
# Event extra set on the one message that is allowed to confirm the request.
OFFER_MARK = "notion_blog_delete_offered"
# Rows scanned for the statistics in the overview.
MAX_COUNT_PAGES = 20
MAX_IMAGES_PER_CALL = 5
# Shown when a change is visible on the site but no revalidation is set up.
NO_REFRESH_NOTE = (
    "站点没有配置刷新，改动会在站点下一次重新生成页面时生效"
    "（NotionNext 默认间隔 60 秒）。"
)

EDIT_MODES = (
    "append",
    "prepend",
    "insert_after",
    "insert_before",
    "replace_text",
    "rewrite",
)
CLEARABLE = ("summary", "category", "tags", "slug", "date", "password", "icon", "cover")
_CLEAR_ALIASES = {
    "摘要": "summary",
    "分类": "category",
    "标签": "tags",
    "日期": "date",
    "密码": "password",
    "图标": "icon",
    "封面": "cover",
}
_ACCESS_MODE_LABELS = {
    "admin": "仅 AstrBot 管理员",
    "allowlist": "仅白名单用户",
    "all": "所有用户",
}


def _to_int(value: Any, default: int) -> int:
    """Read an integer the model may have sent as a float or a string."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_bool(value: Any) -> bool:
    """Read a boolean the model may have sent as a string."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y", "是")
    return bool(value)


def _to_strings(value: Any) -> list[str]:
    """Read a string list from config or tool arguments."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return _to_strings(parsed)
        value = [text]
    if not isinstance(value, (list, tuple, set)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _split_names(value: Any) -> list[str]:
    """Split tag-like input into unique names.

    Models send tags as an array, a JSON string or one delimited string, with
    ASCII or Chinese punctuation. NotionNext splits tags on ASCII commas, so a
    comma cannot be part of a tag name.
    """
    names: list[str] = []
    for item in _to_strings(value):
        for part in re.split(r"[,，、;；\n]", item):
            name = part.strip().lstrip("#").strip()
            if name and name.casefold() not in {n.casefold() for n in names}:
                names.append(name)
    return names


def _status_note(status: str) -> str:
    """Explain what a status means on the site."""
    if status == PUBLISHED:
        return "已发布，出现在站点列表里"
    if status == INVISIBLE:
        return "不在列表显示，知道链接的人可以访问"
    return "站点不显示"


def _strip_title_heading(content: str, title: str) -> str:
    """Drop a leading ``# Title`` line that repeats the post title.

    The site renders the title property above the body, so a duplicate H1
    would show the title twice.
    """
    text = content.lstrip("\ufeff\r\n")
    first, _, rest = text.partition("\n")
    match = re.match(r"^#\s+(.+?)\s*#*\s*$", first)
    if match and match.group(1).strip().casefold() == title.strip().casefold():
        return rest.lstrip("\r\n")
    return content


class NotionBlogPlugin(Star):
    """Natural-language management of a NotionNext blog stored in Notion."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config

        def text(key: str, default: str = "") -> str:
            value = config.get(key, default)
            return str(value).strip() if value is not None else default

        def number(key: str, default: int, low: int, high: int) -> int:
            return max(low, min(high, _to_int(config.get(key, default), default)))

        self.notion_token = text("notion_token")
        self.database_id = extract_id(text("database_id"))
        self.data_source_id = extract_id(text("data_source_id"))
        self.api_base_url = text("api_base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL

        self.write_access_mode = text("write_access_mode", "admin") or "admin"
        self.allowed_sender_ids = _to_strings(config.get("allowed_sender_ids", []))
        self.restrict_read = _to_bool(config.get("restrict_read", True))
        self.manageable_types = _to_strings(
            config.get("manageable_types", ["Post", "Page"])
        ) or ["Post", "Page"]

        self.default_status = text("default_status", INVISIBLE) or INVISIBLE
        self.default_type = text("default_type", "Post") or "Post"
        self.default_category = text("default_category")
        self.timezone = text("timezone", "Asia/Shanghai") or "Asia/Shanghai"

        self.site = SiteConfig(
            base_url=text("blog_base_url").rstrip("/"),
            url_prefix=text("post_url_prefix", "article").strip("/"),
            revalidate_url=text("revalidate_url"),
            revalidate_token=text("revalidate_token"),
        )

        names = config.get("property_names", {})
        if not isinstance(names, dict):
            names = {}
        self.property_names = {
            key: str(names.get(key) or "").strip() or key for key in FIELDS
        }

        self.max_results = number("max_results", 10, 1, 50)
        self.max_content_chars = number("max_content_chars", 8000, 1000, 50000)
        self.confirm_timeout = number("confirm_timeout_minutes", 10, 1, 60) * 60
        self.request_timeout = number("request_timeout", 60, 15, 180)

        self._http: httpx.AsyncClient | None = None
        self.notion = NotionClient(
            self.notion_token, base_url=self.api_base_url, logger=logger
        )
        self._blog: BlogSchema | None = None
        self._blog_loaded_at = 0.0
        self._schema_lock = asyncio.Lock()
        self._upload_limit: int | None = None
        self._pending_deletes: dict[str, dict[str, Any]] = {}
        self._recent_trash: dict[str, dict[str, str]] = {}

    async def initialize(self) -> None:
        """Open the HTTP client. No request is made until a tool is called."""
        self._http = httpx.AsyncClient(timeout=float(self.request_timeout))
        self.notion = NotionClient(
            self.notion_token,
            base_url=self.api_base_url,
            http=self._http,
            logger=logger,
        )
        if not self.notion_token or not (self.database_id or self.data_source_id):
            logger.warning(
                "notion_blog: notion_token or database_id is not configured yet"
            )

    async def terminate(self) -> None:
        """Close the HTTP client and drop in-memory state."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._pending_deletes.clear()
        self._recent_trash.clear()

    # ------------------------------------------------------------------
    # Access control
    # ------------------------------------------------------------------
    @staticmethod
    def _sender_id(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_id() or "")
        except Exception:
            return ""

    def _access_error(self, event: AstrMessageEvent, write: bool) -> str | None:
        """Return a refusal for the model, or None when the call is allowed."""
        if not write and not self.restrict_read:
            return None
        mode = self.write_access_mode
        if mode == "all":
            return None
        if mode == "allowlist":
            sender = self._sender_id(event)
            allowed = bool(sender) and sender in self.allowed_sender_ids
        else:
            # "admin", and any unknown value is treated as the strictest mode.
            mode = "admin"
            try:
                allowed = bool(event.is_admin())
            except Exception:
                allowed = False
        if allowed:
            return None
        return (
            f"当前用户没有管理博客的权限（权限模式：{_ACCESS_MODE_LABELS[mode]}）。"
            "请直接告诉用户无权操作，不要重试。"
        )

    async def _guard(
        self,
        event: AstrMessageEvent,
        write: bool,
        action: Callable[[], Awaitable[str]],
    ) -> str:
        """Run a tool body and turn every failure into text for the model."""
        denied = self._access_error(event, write)
        if denied:
            return denied
        try:
            return await action()
        except BlogError as exc:
            return str(exc)
        except NotionError as exc:
            return exc.describe()
        except Exception:
            logger.error("notion_blog: tool failed", exc_info=True)
            return "插件内部出错，这次操作没有完成，详情已写入 AstrBot 日志。"

    # ------------------------------------------------------------------
    # Data source and queries
    # ------------------------------------------------------------------
    async def _load_data_source(self) -> dict[str, Any]:
        """Fetch the blog data source, discovering its ID when needed."""
        if self.data_source_id:
            return await self.notion.request(
                "GET", f"/data_sources/{self.data_source_id}"
            )
        if not self.database_id:
            raise BlogError(
                "插件配置里的 database_id 是空的，或者其中找不到 32 位的数据库 ID。"
                "请填写 NotionNext 的 NOTION_PAGE_ID，也可以直接粘贴数据库页面的链接。"
            )
        try:
            database = await self.notion.request(
                "GET", f"/databases/{self.database_id}"
            )
        except NotionError as exc:
            if exc.status not in (400, 404):
                raise
            # The configured ID may already be a data source ID.
            try:
                data = await self.notion.request(
                    "GET", f"/data_sources/{self.database_id}"
                )
            except NotionError:
                raise exc from None
            self.data_source_id = self.database_id
            return data
        sources = [
            item
            for item in database.get("data_sources") or []
            if isinstance(item, dict) and item.get("id")
        ]
        if not sources:
            raise BlogError(
                "这个数据库里没有集成可以访问的数据源，请确认集成已连接到博客数据库。"
            )
        if len(sources) > 1:
            listing = "；".join(
                f"{item.get('name') or '未命名'}（{item['id']}）" for item in sources
            )
            raise BlogError(
                "这个数据库包含多个数据源，请把存放文章的那个的 ID 填到插件配置的 "
                f"data_source_id：{listing}"
            )
        self.data_source_id = str(sources[0]["id"])
        return await self.notion.request("GET", f"/data_sources/{self.data_source_id}")

    async def _schema(self, refresh: bool = False) -> BlogSchema:
        """Return the column mapping, reloading it when stale."""
        async with self._schema_lock:
            fresh = time.monotonic() - self._blog_loaded_at < SCHEMA_TTL
            if self._blog is not None and fresh and not refresh:
                return self._blog
            data = await self._load_data_source()
            self._blog = BlogSchema(data, self.property_names)
            self._blog_loaded_at = time.monotonic()
            return self._blog

    async def _with_options(
        self, blog: BlogSchema, wanted: dict[str, list[str]]
    ) -> BlogSchema:
        """Reload the schema once if a wanted option is missing from the cache.

        An option the user has just added in Notion must not be refused (or
        reported as newly created) only because the cached schema is older.
        """
        for key, names in wanted.items():
            column = blog.column(key)
            if column is None or column.type not in OPTION_TYPES:
                continue
            known = {option.casefold() for option in column.options}
            if any(n.strip() and n.strip().casefold() not in known for n in names):
                if time.monotonic() - self._blog_loaded_at > 5:
                    return await self._schema(refresh=True)
                break
        return blog

    async def _query(
        self,
        blog: BlogSchema,
        *,
        flt: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
        page_size: int = 100,
        cursor: str = "",
        keys: tuple[str, ...] = FIELDS,
    ) -> tuple[list[Post], str, bool]:
        """Query rows. Returns the posts, the next cursor and ``has_more``."""
        body: dict[str, Any] = {
            "page_size": max(1, min(100, page_size)),
            # Wikis can also return child data sources; only rows are wanted.
            "result_type": "page",
        }
        if flt:
            body["filter"] = flt
        if sorts:
            body["sorts"] = sorts
        if cursor:
            body["start_cursor"] = cursor
        # From API version 2026-12-01 a query returns only the title unless
        # the wanted properties are listed here.
        params = {"filter_properties": blog.property_names(keys)}
        data = await self.notion.request(
            "POST",
            f"/data_sources/{blog.id}/query",
            body=body,
            params=params,
            idempotent=True,
        )
        posts = [
            blog.parse_page(page)
            for page in data.get("results") or []
            if isinstance(page, dict) and page.get("object") == "page"
        ]
        return posts, str(data.get("next_cursor") or ""), bool(data.get("has_more"))

    def _own_post(
        self, blog: BlogSchema, page: dict[str, Any], allow_trashed: bool = False
    ) -> Post:
        """Parse a page, refusing anything outside the blog database."""
        post = blog.parse_page(page)
        if page.get("object") != "page" or compact_id(
            post.data_source_id
        ) != compact_id(blog.id):
            raise BlogError("这个页面不属于博客数据库，插件不会读取或修改它。")
        if post.in_trash and not allow_trashed:
            raise BlogError(
                f"《{post.title}》在 Notion 回收站里。需要的话可以用 "
                f"notion_blog_restore 恢复（page_id: {post.id}）。"
            )
        return post

    async def _post_from(self, blog: BlogSchema, page: dict[str, Any]) -> Post:
        """Parse a write response, re-reading the page if it is incomplete."""
        properties = page.get("properties")
        complete = isinstance(properties, dict) and all(
            column.name in properties for column in blog.columns.values()
        )
        if not complete:
            page = await self.notion.request("GET", f"/pages/{page.get('id')}")
        return blog.parse_page(page)

    async def _resolve(
        self, blog: BlogSchema, ref: str, *, allow_trashed: bool = False
    ) -> Post:
        """Find the one post a reference points at.

        ``ref`` may be a page ID, a Notion URL, a site URL, a slug or (part
        of) a title. Ambiguous references raise with the candidates listed.
        """
        ref = str(ref or "").strip()
        if not ref:
            raise BlogError("请指明要操作哪篇文章（page_id、slug 或标题都可以）。")
        page_id = extract_id(ref)
        slug = ref
        if not page_id and re.match(r"https?://", ref, re.IGNORECASE):
            # A link to the site: the slug is its last path segment. Posts
            # without a slug have their page ID there instead.
            path = urlsplit(ref).path.rstrip("/")
            slug = path.rsplit("/", 1)[-1].removesuffix(".html")
            page_id = extract_id(slug)
        if page_id:
            page = await self.notion.request("GET", f"/pages/{page_id}")
            return self._own_post(blog, page, allow_trashed)

        # Exact matches are queried first: a partial-title query can return
        # more rows than one page and would then miss them.
        slug = slug.strip("/")
        exact = [
            item
            for item in (
                blog.text_filter("slug", "equals", slug) if slug else None,
                blog.text_filter("title", "equals", ref),
            )
            if item
        ]
        if exact:
            flt = exact[0] if len(exact) == 1 else {"or": exact}
            posts, _, _ = await self._query(blog, flt=flt, page_size=20)
            folded = ref.casefold()
            folded_slug = slug.casefold()
            same_slug = [
                p for p in posts if slug and p.slug.strip("/").casefold() == folded_slug
            ]
            same_title = [p for p in posts if p.title.strip().casefold() == folded]
            for tier in (same_slug, same_title):
                if len(tier) == 1:
                    return tier[0]
                if tier:
                    raise self._ambiguous(ref, tier, False)

        partial = blog.text_filter("title", "contains", ref)
        if partial:
            posts, _, has_more = await self._query(blog, flt=partial, page_size=20)
            if len(posts) == 1 and not has_more:
                return posts[0]
            if posts:
                raise self._ambiguous(ref, posts, has_more)
        raise BlogError(
            f"没有找到匹配「{ref}」的文章。可以用 notion_blog_list 换个关键词查找。"
        )

    def _ambiguous(self, ref: str, posts: list[Post], more: bool) -> BlogError:
        """Build the error that lists the candidates of an ambiguous reference."""
        amount = f"至少有 {len(posts)}" if more else f"有 {len(posts)}"
        listing = "\n".join(self._line(post) for post in posts[:10])
        return BlogError(
            f"{amount} 篇文章匹配「{ref}」，请和用户确认是哪一篇，"
            f"然后用 page_id 指定：\n{listing}"
        )

    def _ensure_writable(self, post: Post) -> None:
        """Refuse rows whose type the plugin is not configured to manage.

        Menu, notice and config rows live in the same database as the posts
        and change the whole site, so they are read-only unless enabled.
        """
        allowed = {name.casefold() for name in self.manageable_types}
        if post.type and post.type.casefold() not in allowed:
            raise BlogError(
                f"《{post.title}》的类型是 {post.type}，不在插件可管理的类型"
                f"（{'、'.join(self.manageable_types)}）之内，插件不会改动它。"
                "需要管理这类行时，请在插件配置的 manageable_types 里加入这个类型。"
            )

    async def _ensure_path_free(self, blog: BlogSchema, candidate: Post) -> None:
        """Raise if another row would be served at the candidate's URL.

        NotionNext does not enforce unique URLs: the first matching row in
        view order is served and the others become unreachable. Rows of
        different types can share a slug as long as their URLs differ.
        """
        wanted = post_path(candidate, self.site.url_prefix)
        flt = blog.text_filter("slug", "equals", candidate.slug)
        if not candidate.slug or not wanted or flt is None:
            return
        posts, _, _ = await self._query(blog, flt=flt, page_size=20)
        for other in posts:
            if compact_id(other.id) == compact_id(candidate.id):
                continue
            if post_path(other, self.site.url_prefix) == wanted:
                raise BlogError(
                    f"slug「{candidate.slug}」已经被《{other.title}》使用"
                    f"（{other.type or '无类型'}，{other.status or '无状态'}，"
                    f"page_id: {other.id}），两者的网址会相同，请换一个。"
                )

    # ------------------------------------------------------------------
    # Formatting
    # ------------------------------------------------------------------
    def _line(self, post: Post, index: int | None = None) -> str:
        """One-line summary of a post for lists."""
        parts = [f"《{post.title or '（无标题）'}》"]
        parts.append(post.type or "无类型")
        parts.append(post.status or "无状态")
        if post.date:
            parts.append(post.date[:10])
        if post.category:
            parts.append(f"分类 {post.category}")
        if post.tags:
            parts.append(f"标签 {'、'.join(post.tags)}")
        if post.slug:
            parts.append(f"slug {post.slug}")
        link = post_url(self.site, post) if post.visible else ""
        if link:
            parts.append(link)
        parts.append(f"page_id {post.id}")
        prefix = f"{index}. " if index is not None else "- "
        return prefix + " | ".join(parts)

    def _describe(self, post: Post) -> str:
        """Multi-line description of a post."""
        lines = [
            f"《{post.title or '（无标题）'}》",
            f"- page_id: {post.id}",
            f"- 类型: {post.type or '（未设置）'} | 状态: "
            f"{post.status or '（未设置）'}（{_status_note(post.status)}）",
        ]
        if post.date:
            span = f" 至 {post.date_end}" if post.date_end else ""
            lines.append(f"- 日期: {post.date}{span}")
        if post.category or post.tags:
            lines.append(
                f"- 分类: {post.category or '（无）'} | 标签: "
                f"{'、'.join(post.tags) or '（无）'}"
            )
        lines.append(f"- slug: {post.slug or '（未设置）'}")
        if post.summary:
            lines.append(f"- 摘要: {post.summary}")
        if post.icon or post.cover:
            lines.append(
                f"- 图标: {post.icon or '（无）'} | 封面: {post.cover or '（无）'}"
            )
        if post.has_password:
            lines.append("- 密码保护: 是")
        link = post_url(self.site, post)
        if link:
            suffix = "" if post.visible else "（当前状态下站点不显示）"
            lines.append(f"- 站点链接: {link}{suffix}")
        if post.url:
            lines.append(f"- Notion: {post.url}")
        if post.last_edited_time:
            lines.append(f"- 最后编辑: {post.last_edited_time}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Input helpers
    # ------------------------------------------------------------------
    def _today(self) -> date:
        """Today's date in the configured time zone."""
        try:
            return datetime.now(ZoneInfo(self.timezone)).date()
        except Exception:
            # Unknown zone name, or no time zone database on this system.
            return datetime.now().astimezone().date()

    def _parse_date(self, value: str) -> str:
        """Normalise a date to ``YYYY-MM-DD``.

        NotionNext only reads the date part, so times are dropped.
        """
        text = value.strip()
        if text.lower() in ("today", "今天"):
            return self._today().isoformat()
        match = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
        try:
            if match is None:
                raise ValueError(text)
            year, month, day = (int(part) for part in match.groups())
            return date(year, month, day).isoformat()
        except ValueError:
            raise BlogError(
                f"日期「{value}」无法识别，请使用 YYYY-MM-DD 格式。"
            ) from None

    def _date_note(self, day: str, status: str) -> str:
        """Explain NotionNext's scheduled publishing for a future date."""
        if status == PUBLISHED and day and day[:10] > self._today().isoformat():
            return (
                f"日期 {day[:10]} 在未来：NotionNext 默认开启定时发布，"
                "这篇文章要到那一天才会出现在站点列表里。"
            )
        return ""

    @staticmethod
    def _clean_slug(value: str, kind: str = "Post") -> str:
        """Validate a slug the way NotionNext will use it.

        The site compares post and page slugs literally, so a leading slash
        or stray whitespace makes the post unreachable. Other row types
        (menus use paths and external links as slugs) are left as given.
        """
        if kind not in ("Post", "Page"):
            return value.strip()
        slug = value.strip().strip("/")
        if not slug:
            return ""
        if re.match(r"^[a-z][a-z0-9+.-]*:", slug, re.IGNORECASE):
            raise BlogError("slug 不能是链接，只填路径片段，例如 my-first-post。")
        if re.search(r"[\s?#\\]", slug) or "//" in slug:
            raise BlogError(
                "slug 不能包含空格、?、#、反斜杠或连续的斜杠，请用小写英文单词和连字符。"
            )
        return slug

    @staticmethod
    def _icon_payload(value: str) -> dict[str, Any]:
        text = value.strip()
        if re.match(r"https?://", text, re.IGNORECASE):
            return {"type": "external", "external": {"url": text}}
        return {"type": "emoji", "emoji": text}

    @staticmethod
    def _cover_payload(value: str) -> dict[str, Any]:
        text = value.strip()
        if not re.match(r"https?://", text, re.IGNORECASE):
            raise BlogError(
                "封面必须是 http(s) 图片链接。聊天里发的图片请用 notion_blog_add_image "
                "并把 usage 设为 cover。"
            )
        return {"type": "external", "external": {"url": text}}

    def _set(
        self,
        blog: BlogSchema,
        properties: dict[str, Any],
        notes: list[str],
        key: str,
        value: Any,
        *,
        optional: bool = False,
    ) -> Any:
        """Encode one field into ``properties``; return the value written.

        Option names are matched against existing options first, so "python"
        reuses an existing "Python" instead of creating a near-duplicate.
        """
        if blog.column(key) is None and optional:
            notes.append(f"数据库里没有{LABELS[key]}列，已跳过{LABELS[key]}。")
            return None
        if isinstance(value, list):
            resolved: list[str] = []
            for item in value:
                name, created = blog.match_option(key, item)
                if created:
                    notes.append(f"新建了{LABELS[key]}选项「{name}」。")
                    self._blog_loaded_at = 0.0
                if name not in resolved:
                    resolved.append(name)
            value = resolved
        elif isinstance(value, str) and key in ("type", "status", "category"):
            value, created = blog.match_option(key, value)
            if created:
                notes.append(f"新建了{LABELS[key]}选项「{value}」。")
                self._blog_loaded_at = 0.0
        name, payload = blog.encode(key, value)
        properties[name] = payload
        return value

    async def _auto_refresh(self, before: Post | None, after: Post | None) -> str:
        """Regenerate the site pages a change touched; return a status line."""
        states = [state for state in (before, after) if state is not None]
        if not any(state.visible for state in states):
            return ""
        if not self.site.can_revalidate:
            return NO_REFRESH_NOTE
        paths = affected_paths(before, after, self.site.url_prefix)
        if not paths:
            return ""
        result = await revalidate(
            self._http, self.site, paths, budget=30.0, logger=logger
        )
        return f"站点刷新：{result.message}"

    # ------------------------------------------------------------------
    # Tool: overview
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_overview")
    async def notion_blog_overview(self, event: AstrMessageEvent) -> str:
        """查看博客数据库的整体情况：现有的分类、标签、状态选项，各状态文章数量，以及配置是否正常。写文章前想知道有哪些分类/标签可用，或者用户问博客概况、怀疑配置有问题时使用。"""
        return await self._guard(event, False, self._overview)

    async def _overview(self) -> str:
        blog = await self._schema(refresh=True)
        lines = [
            f"博客数据库：{blog.title or '（未命名）'}（data_source_id: {blog.id}）",
            "",
            "字段与列：",
        ]
        for key in FIELDS:
            column = blog.column(key)
            if column is None:
                lines.append(f"- {LABELS[key]}: 没有对应的列")
            else:
                lines.append(f"- {LABELS[key]}: 列「{column.name}」（{column.type}）")
        lines.append("")
        for key in ("type", "status", "category", "tags"):
            column = blog.column(key)
            if column is None:
                continue
            options = column.options
            shown = "、".join(options[:80]) or "（暂无）"
            more = f" 等共 {len(options)} 个" if len(options) > 80 else ""
            lines.append(f"现有{LABELS[key]}：{shown}{more}")

        counts: Counter[tuple[str, str]] = Counter()
        cursor = ""
        complete = False
        for _ in range(MAX_COUNT_PAGES):
            posts, cursor, has_more = await self._query(
                blog, page_size=100, cursor=cursor, keys=("title", "type", "status")
            )
            for post in posts:
                counts[(post.type or "无类型", post.status or "无状态")] += 1
            if not has_more or not cursor:
                complete = True
                break
        total = sum(counts.values())
        lines.append("")
        if complete:
            lines.append(f"行数统计（共 {total} 行）：")
        else:
            lines.append(f"行数统计（只统计了前 {total} 行，数据库里还有更多）：")
        by_type: dict[str, list[str]] = {}
        for (kind, status), count in sorted(counts.items()):
            by_type.setdefault(kind, []).append(f"{status} {count}")
        for kind, items in by_type.items():
            lines.append(f"- {kind}: {'，'.join(items)}")

        lines.append("")
        lines.append(f"可管理的类型：{'、'.join(self.manageable_types)}")
        lines.append(f"站点地址：{self.site.base_url or '未配置（无法给出文章链接）'}")
        lines.append(
            "站点刷新："
            + ("已配置" if self.site.can_revalidate else "未配置。" + NO_REFRESH_NOTE)
        )
        issues = blog.issues()
        if issues:
            lines.append("")
            lines.append("需要注意的问题：")
            lines.extend(f"- {issue}" for issue in issues)
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: list
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_list")
    async def notion_blog_list(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        status: str = "",
        post_type: str = "",
        category: str = "",
        tag: str = "",
        date_from: str = "",
        date_to: str = "",
        sort_by: str = "date",
        ascending: bool = False,
        limit: int = 0,
        cursor: str = "",
    ) -> str:
        """列出或搜索博客文章。返回每篇的标题、类型、状态、日期、分类、标签、slug 和 page_id，站点显示的文章还带站点链接；不含正文。所有参数都可留空。

        Args:
            keyword(string): 关键词，匹配标题、slug 或摘要中包含它的文章
            status(string): 按状态筛选，必须是已有的状态选项，如 Published（已发布）、Invisible（不在列表显示但可凭链接访问）
            post_type(string): 按类型筛选，如 Post、Page；留空只列出插件可管理的类型（默认是 Post 和 Page），填 all 则列出所有类型的行，包括菜单、公告、配置
            category(string): 按分类筛选，必须是已有的分类名
            tag(string): 按标签筛选，必须是已有的标签名
            date_from(string): 只要文章日期在这一天及之后的，格式 YYYY-MM-DD
            date_to(string): 只要文章日期在这一天及之前的，格式 YYYY-MM-DD
            sort_by(string): 排序依据：date（文章日期，默认）、last_edited_time（最后修改时间）、created_time（创建时间）、title（标题）
            ascending(boolean): true 为升序，默认 false 为降序
            limit(number): 返回几篇，留空用插件配置的数量，最多 50
            cursor(string): 翻页游标，填上一次结果末尾给出的值来取下一页；其他筛选和排序参数要与上一次相同
        """
        return await self._guard(
            event,
            False,
            lambda: self._list(
                keyword=str(keyword or "").strip(),
                status=str(status or "").strip(),
                post_type=str(post_type or "").strip(),
                category=str(category or "").strip(),
                tag=str(tag or "").strip(),
                date_from=str(date_from or "").strip(),
                date_to=str(date_to or "").strip(),
                sort_by=str(sort_by or "").strip(),
                ascending=_to_bool(ascending),
                limit=_to_int(limit, 0),
                cursor=str(cursor or "").strip(),
            ),
        )

    async def _list(
        self,
        *,
        keyword: str,
        status: str,
        post_type: str,
        category: str,
        tag: str,
        date_from: str,
        date_to: str,
        sort_by: str,
        ascending: bool,
        limit: int,
        cursor: str,
    ) -> str:
        blog = await self._schema()
        blog = await self._with_options(
            blog,
            {
                "type": [post_type],
                "status": [status],
                "category": [category],
                "tags": [tag],
            },
        )
        conditions: list[dict[str, Any]] = []
        if post_type.casefold() != "all":
            if post_type:
                conditions.append(blog.option_filter("type", post_type))
            else:
                column = blog.column("type")
                known = {o.casefold() for o in column.options} if column else set()
                kinds = [
                    blog.option_filter("type", name)
                    for name in self.manageable_types
                    if name.casefold() in known
                ]
                if len(kinds) == 1:
                    conditions.append(kinds[0])
                elif kinds:
                    conditions.append({"or": kinds})
        if status:
            conditions.append(blog.option_filter("status", status))
        if category:
            conditions.append(blog.option_filter("category", category))
        if tag:
            conditions.append(blog.option_filter("tags", tag))
        # A date condition takes exactly one operator, so a range is two.
        if date_from:
            conditions.append(
                blog.date_filter("on_or_after", self._parse_date(date_from))
            )
        if date_to:
            conditions.append(
                blog.date_filter("on_or_before", self._parse_date(date_to))
            )
        if keyword:
            matches = [
                item
                for item in (
                    blog.text_filter(key, "contains", keyword)
                    for key in ("title", "slug", "summary")
                )
                if item
            ]
            if len(matches) == 1:
                conditions.append(matches[0])
            elif matches:
                conditions.append({"or": matches})
        # Compound filters may nest two levels: one "and" holding "or" groups.
        flt = None
        if len(conditions) == 1:
            flt = conditions[0]
        elif conditions:
            flt = {"and": conditions}

        direction = "ascending" if ascending else "descending"
        tie_break = {"timestamp": "created_time", "direction": direction}
        date_column = blog.column("date")
        title_column = blog.column("title")
        if sort_by in ("last_edited_time", "created_time"):
            sorts = [{"timestamp": sort_by, "direction": direction}]
        elif sort_by == "title" and title_column is not None:
            sorts = [{"property": title_column.name, "direction": direction}]
        elif date_column is not None and date_column.type == "date":
            sorts = [{"property": date_column.name, "direction": direction}, tie_break]
        else:
            sorts = [tie_break]

        size = max(1, min(50, limit if limit > 0 else self.max_results))
        posts, next_cursor, has_more = await self._query(
            blog, flt=flt, sorts=sorts, page_size=size, cursor=cursor
        )
        if not posts:
            return "没有符合条件的文章。"
        lines = [f"找到 {len(posts)} 篇："]
        lines.extend(self._line(post, index) for index, post in enumerate(posts, 1))
        if has_more and next_cursor:
            lines.append(f"还有更多结果，取下一页请传 cursor={next_cursor}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: read
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_read")
    async def notion_blog_read(
        self,
        event: AstrMessageEvent,
        post: str = "",
        offset: int = 0,
        max_chars: int = 0,
    ) -> str:
        """读取一篇文章的属性和 Markdown 正文。修改正文中已有的内容之前先读，以便原样复制要定位或替换的文字。

        Args:
            post(string): 要读的文章：page_id、Notion 链接、站点链接、slug 或标题（可以只给一部分）
            offset(number): 从正文第几个字符开始读，默认 0；长文分段读取时按上一次结果的提示填写
            max_chars(number): 本次最多返回多少字符的正文，留空用插件配置的数量
        """
        return await self._guard(
            event,
            False,
            lambda: self._read(
                post=str(post or ""),
                offset=_to_int(offset, 0),
                max_chars=_to_int(max_chars, 0),
            ),
        )

    async def _read(self, *, post: str, offset: int, max_chars: int) -> str:
        blog = await self._schema()
        item = await self._resolve(blog, post)
        data = await self.notion.request(
            "GET", f"/pages/{item.id}/markdown", params={"markdown_version": "v2"}
        )
        markdown = str(data.get("markdown") or "")
        total = len(markdown)
        lines = [self._describe(item), ""]
        if total == 0:
            lines.append("正文为空。")
            return "\n".join(lines)
        start = max(0, offset)
        if start >= total:
            lines.append(f"正文共 {total} 字符，offset={offset} 已经超出正文末尾。")
            return "\n".join(lines)

        wanted = max_chars if max_chars > 0 else self.max_content_chars
        size = max(500, min(50000, wanted))
        end = min(total, start + size)
        if end < total:
            # Prefer to stop at a line break so no block is cut in half.
            line_break = markdown.rfind("\n", start + size // 2, end)
            if line_break > start:
                end = line_break + 1
        lines.append(
            f"正文（Notion Markdown，共 {total} 字符，"
            f"本次返回从第 {start} 个字符起的 {end - start} 个字符）："
        )
        lines.append(markdown[start:end])
        if end < total:
            lines.append(f"……正文还没有结束，继续读取请传 offset={end}。")
        unknown = data.get("unknown_block_ids") or []
        if data.get("truncated"):
            lines.append(
                "注意：Notion 没有返回全部内容，原因是页面太大，或其中有集成无权访问的块"
                "（<unknown> 标签处是缺失的块）。不要对这篇文章使用 rewrite 整篇重写。"
            )
        elif unknown:
            lines.append(
                f"注意：正文里有 {len(unknown)} 个 Markdown 无法表示的块"
                "（显示为 <unknown>），整篇重写会丢掉它们。"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: create
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_create")
    async def notion_blog_create(
        self,
        event: AstrMessageEvent,
        title: str = "",
        content: str = "",
        summary: str = "",
        slug: str = "",
        category: str = "",
        tags: list[str] | None = None,
        status: str = "",
        post_type: str = "",
        date: str = "",
        icon: str = "",
        cover: str = "",
        password: str = "",
    ) -> str:
        """新建一篇博客文章或独立页面。status 留空时使用插件配置的默认状态；只有用户明确要求发布时才把 status 设为 Published。正文用 Markdown：块与块之间空一行；小节标题用 ## 和 ###，不要用一级标题重复文章标题；图片单独成段写成 ![说明](https://图片地址)；代码用 ``` 围栏并注明语言；不要写 HTML 标签，代码块以外的字面量 < 写成 \\<。

        Args:
            title(string): 标题，必填
            content(string): Markdown 正文，可以留空
            summary(string): 摘要，显示在站点的文章列表里
            slug(string): 网址的最后一段，用小写英文单词加连字符，如 notion-api-guide；用户没有给出时根据标题拟一个；Page 类型必填
            category(string): 分类，只能有一个；已有的分类里有合适的就用已有的
            tags(array[string]): 标签列表；已有的标签里有合适的就用已有的
            status(string): 状态，必须是数据库里已有的状态选项：Published 表示发布，Invisible 表示不在列表显示但可凭链接访问，其他状态站点不显示；留空用插件配置的默认状态
            post_type(string): 类型：Post（文章）或 Page（独立页面）；留空用插件配置的默认类型
            date(string): 文章日期，格式 YYYY-MM-DD，留空为今天；已发布的文章如果日期在未来，要到那一天才会出现在站点列表里
            icon(string): 页面图标，一个 emoji 或图片的 http(s) 链接
            cover(string): 封面图片的 http(s) 链接
            password(string): 访问密码，留空表示不设密码
        """
        return await self._guard(
            event,
            True,
            lambda: self._create(
                title=str(title or ""),
                content=str(content or ""),
                summary=str(summary or ""),
                slug=str(slug or ""),
                category=str(category or ""),
                tags=_split_names(tags),
                status=str(status or ""),
                post_type=str(post_type or ""),
                day=str(date or ""),
                icon=str(icon or ""),
                cover=str(cover or ""),
                password=str(password or ""),
            ),
        )

    async def _create(
        self,
        *,
        title: str,
        content: str,
        summary: str,
        slug: str,
        category: str,
        tags: list[str],
        status: str,
        post_type: str,
        day: str,
        icon: str,
        cover: str,
        password: str,
    ) -> str:
        blog = await self._schema()
        title = title.strip()
        if not title:
            raise BlogError("需要标题才能创建。")
        category_given = bool(category.strip())
        category = category.strip() or self.default_category
        blog = await self._with_options(
            blog,
            {
                "type": [post_type or self.default_type],
                "status": [status or self.default_status],
                "category": [category],
                "tags": tags,
            },
        )
        notes: list[str] = []
        properties: dict[str, Any] = {}

        self._set(blog, properties, notes, "title", title)
        kind = self._set(
            blog, properties, notes, "type", post_type.strip() or self.default_type
        )
        if kind.casefold() not in {name.casefold() for name in self.manageable_types}:
            raise BlogError(
                f"插件不创建 {kind} 类型的行（可管理的类型："
                f"{'、'.join(self.manageable_types)}）。"
            )
        state = self._set(
            blog, properties, notes, "status", status.strip() or self.default_status
        )
        day = self._parse_date(day) if day.strip() else self._today().isoformat()
        self._set(blog, properties, notes, "date", day, optional=True)
        future = self._date_note(day, state)
        if future:
            notes.append(future)
        if category:
            # A default from the plugin config must not block creation when
            # the database has no category column.
            category = self._set(
                blog,
                properties,
                notes,
                "category",
                category,
                optional=not category_given,
            ) or ""

        slug = self._clean_slug(slug, kind)
        if slug:
            candidate = Post(
                type=kind, slug=slug, date=day, category=category, created_time=day
            )
            await self._ensure_path_free(blog, candidate)
            self._set(blog, properties, notes, "slug", slug)
        elif kind == "Page":
            raise BlogError("Page 类型的页面必须有 slug，否则站点不会显示它。")
        else:
            notes.append("没有设置 slug，文章网址的最后一段会是页面 ID。")

        if summary.strip():
            self._set(blog, properties, notes, "summary", summary.strip())
        if tags:
            self._set(blog, properties, notes, "tags", tags)
        if password.strip():
            self._set(blog, properties, notes, "password", password.strip())

        # "position" is not sent: Notion does not accept it for pages whose
        # parent is a data source. Rows are ordered by the database views.
        body: dict[str, Any] = {
            "parent": {"data_source_id": blog.id},
            "properties": properties,
        }
        if icon.strip():
            body["icon"] = self._icon_payload(icon)
        if cover.strip():
            body["cover"] = self._cover_payload(cover)
        content = _strip_title_heading(content, title).strip()
        if content:
            if len(content.encode("utf-8")) > MAX_MARKDOWN_BYTES:
                raise BlogError(
                    "正文太长，一次请求放不下。请先用前半部分创建文章，"
                    "再用 notion_blog_edit_content 的 append 模式分段追加。"
                )
            # "markdown" must not be combined with "children", and
            # "markdown_version" is only accepted together with "markdown".
            body["markdown"] = content
            body["markdown_version"] = "v2"

        try:
            page = await self.notion.request("POST", "/pages", body=body)
        except NotionError as exc:
            committed = exc.additional_data.get("committed_resource_id")
            if not committed:
                raise
            # Notion saved the page but could not build the response in time.
            page = {"id": committed}
        post = await self._post_from(blog, page)

        lines = [f"已创建{'页面' if kind == 'Page' else '文章'}：", self._describe(post)]
        if content:
            lines.append(f"- 正文: {len(content)} 字符")
        lines.extend(f"- {note}" for note in notes)
        refresh = await self._auto_refresh(None, post)
        if refresh:
            lines.append(f"- {refresh}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: update properties
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_update")
    async def notion_blog_update(
        self,
        event: AstrMessageEvent,
        post: str = "",
        title: str = "",
        summary: str = "",
        slug: str = "",
        category: str = "",
        tags: list[str] | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        status: str = "",
        post_type: str = "",
        date: str = "",
        icon: str = "",
        cover: str = "",
        password: str = "",
        clear: list[str] | None = None,
    ) -> str:
        """修改文章的属性，不改正文。发布和下线也用它：发布把 status 设为 Published；下线把 status 改成别的状态，Invisible 仍可凭链接访问，其他状态站点完全不显示。只填要改的参数，留空的保持不变；要清空某一项用 clear。

        Args:
            post(string): 要修改的文章：page_id、Notion 链接、站点链接、slug 或标题（可以只给一部分）
            title(string): 新标题
            summary(string): 新摘要
            slug(string): 新 slug；站点上显示的文章改 slug 后，原来的链接失效
            category(string): 新分类
            tags(array[string]): 用这组标签替换原有的全部标签
            add_tags(array[string]): 在原有标签上增加这些标签
            remove_tags(array[string]): 从原有标签里去掉这些标签
            status(string): 新状态，必须是数据库里已有的状态选项
            post_type(string): 新类型：Post 或 Page
            date(string): 新日期，格式 YYYY-MM-DD
            icon(string): 新图标，一个 emoji 或图片的 http(s) 链接
            cover(string): 新封面图片的 http(s) 链接
            password(string): 新的访问密码
            clear(array[string]): 要清空的项目，可选 summary、category、tags、slug、date、password、icon、cover
        """
        return await self._guard(
            event,
            True,
            lambda: self._update(
                ref=str(post or ""),
                title=str(title or ""),
                summary=str(summary or ""),
                slug=str(slug or ""),
                category=str(category or ""),
                tags=_split_names(tags),
                add_tags=_split_names(add_tags),
                remove_tags=_split_names(remove_tags),
                status=str(status or ""),
                post_type=str(post_type or ""),
                day=str(date or ""),
                icon=str(icon or ""),
                cover=str(cover or ""),
                password=str(password or ""),
                clear=_split_names(clear),
            ),
        )

    async def _update(
        self,
        *,
        ref: str,
        title: str,
        summary: str,
        slug: str,
        category: str,
        tags: list[str],
        add_tags: list[str],
        remove_tags: list[str],
        status: str,
        post_type: str,
        day: str,
        icon: str,
        cover: str,
        password: str,
        clear: list[str],
    ) -> str:
        blog = await self._schema()
        before = await self._resolve(blog, ref)
        self._ensure_writable(before)
        blog = await self._with_options(
            blog,
            {
                "type": [post_type],
                "status": [status],
                "category": [category],
                "tags": [*tags, *add_tags],
            },
        )

        clearing: list[str] = []
        for name in clear:
            key = _CLEAR_ALIASES.get(name, name.lower())
            if key not in CLEARABLE:
                raise BlogError(
                    f"不能清空「{name}」。可以清空的项目：{'、'.join(CLEARABLE)}。"
                )
            if key not in clearing:
                clearing.append(key)
        given = {
            "summary": summary,
            "slug": slug,
            "category": category,
            "date": day,
            "password": password,
            "icon": icon,
            "cover": cover,
        }
        for key in clearing:
            if given.get(key, "").strip() or (key == "tags" and (tags or add_tags)):
                raise BlogError(f"{key} 不能同时设置新值和清空，请只做其中一种。")

        notes: list[str] = []
        properties: dict[str, Any] = {}
        body: dict[str, Any] = {}

        if title.strip():
            self._set(blog, properties, notes, "title", title.strip())
        new_type = before.type
        if post_type.strip():
            new_type = self._set(blog, properties, notes, "type", post_type.strip())
            allowed = {name.casefold() for name in self.manageable_types}
            if new_type.casefold() not in allowed:
                raise BlogError(
                    f"插件不把文章改成 {new_type} 类型（可管理的类型："
                    f"{'、'.join(self.manageable_types)}）。"
                )
        new_status = before.status
        if status.strip():
            new_status = self._set(blog, properties, notes, "status", status.strip())
        new_slug = before.slug
        if slug.strip():
            new_slug = self._clean_slug(slug, new_type)
            if new_slug != before.slug:
                self._set(blog, properties, notes, "slug", new_slug)
        if summary.strip():
            self._set(blog, properties, notes, "summary", summary.strip())
        new_category = before.category
        if category.strip():
            new_category = self._set(
                blog, properties, notes, "category", category.strip()
            )
        new_date = before.date
        if day.strip():
            new_date = self._parse_date(day)
            self._set(blog, properties, notes, "date", new_date)
        if password.strip():
            self._set(blog, properties, notes, "password", password.strip())

        if tags or add_tags or remove_tags:
            current = list(tags) if tags else list(before.tags)
            for name in add_tags:
                if name.casefold() not in {item.casefold() for item in current}:
                    current.append(name)
            dropped = {name.casefold() for name in remove_tags}
            current = [name for name in current if name.casefold() not in dropped]
            if current:
                self._set(blog, properties, notes, "tags", current)
            else:
                self._set(blog, properties, notes, "tags", None)

        for key in clearing:
            if key in ("icon", "cover"):
                body[key] = None
                continue
            if key == "slug":
                new_slug = ""
            elif key == "category":
                new_category = ""
            elif key == "date":
                new_date = ""
            self._set(blog, properties, notes, key, None)
        if icon.strip():
            body["icon"] = self._icon_payload(icon)
        if cover.strip():
            body["cover"] = self._cover_payload(cover)

        if not properties and not body:
            raise BlogError(
                "没有要修改的内容。这个工具只改属性；改正文请用 notion_blog_edit_content。"
            )
        candidate = Post(
            id=before.id,
            type=new_type,
            status=new_status,
            slug=new_slug,
            date=new_date,
            category=new_category,
            created_time=before.created_time,
        )
        # Only check when this call changes what the site shows, so that an
        # unrelated edit to an already inconsistent row is not blocked.
        changes_visibility = bool(
            status.strip() or post_type.strip() or "slug" in clearing
        )
        if changes_visibility and candidate.visible and not new_slug:
            if new_type == "Page":
                raise BlogError("Page 类型的页面必须有 slug，否则站点不会显示它。")
            if new_status == PUBLISHED:
                notes.append("这篇文章没有 slug，网址的最后一段是页面 ID。")
        prefix = self.site.url_prefix
        if post_path(candidate, prefix) != post_path(before, prefix):
            await self._ensure_path_free(blog, candidate)
            if before.visible and before.slug:
                notes.append("这篇文章的网址变了，原来的链接不再有效。")
        if status.strip() or day.strip():
            future = self._date_note(new_date, new_status)
            if future:
                notes.append(future)
        if properties:
            body["properties"] = properties

        page = await self.notion.request("PATCH", f"/pages/{before.id}", body=body)
        after = await self._post_from(blog, page)

        changes: list[str] = []
        for key, label in (
            ("title", "标题"),
            ("type", "类型"),
            ("status", "状态"),
            ("slug", "slug"),
            ("date", "日期"),
            ("category", "分类"),
            ("summary", "摘要"),
            ("icon", "图标"),
            ("cover", "封面"),
        ):
            old, new = getattr(before, key), getattr(after, key)
            if old != new:
                changes.append(f"- {label}: {old or '（空）'} → {new or '（空）'}")
        if before.tags != after.tags:
            changes.append(
                f"- 标签: {'、'.join(before.tags) or '（空）'} → "
                f"{'、'.join(after.tags) or '（空）'}"
            )
        if before.has_password != after.has_password:
            changes.append(f"- 密码保护: {'已设置' if after.has_password else '已取消'}")
        elif password.strip():
            changes.append("- 密码: 已更新")

        lines = [f"已更新《{after.title}》（page_id: {after.id}）："]
        lines.extend(changes or ["- 属性值没有变化。"])
        if before.status != after.status:
            lines.append(f"- 现在的状态：{after.status}（{_status_note(after.status)}）")
        link = post_url(self.site, after)
        if link and after.visible:
            lines.append(f"- 站点链接: {link}")
        lines.extend(f"- {note}" for note in notes)
        refresh = await self._auto_refresh(before, after)
        if refresh:
            lines.append(f"- {refresh}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: edit content
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_edit_content")
    async def notion_blog_edit_content(
        self,
        event: AstrMessageEvent,
        post: str = "",
        mode: str = "",
        content: str = "",
        target: str = "",
        replace_all_matches: bool = False,
    ) -> str:
        """修改文章正文。append、prepend、rewrite 不需要 target；其余方式的 target 必须从 notion_blog_read 读到的正文里原样复制。Markdown 写法同 notion_blog_create：块之间空一行，图片单独成段，不写 HTML 标签。

        Args:
            post(string): 要修改的文章：page_id、Notion 链接、站点链接、slug 或标题（可以只给一部分）
            mode(string): 操作方式：append 加到文末；prepend 加到开头；insert_after 插到 target 所在块之后；insert_before 插到 target 所在块之前；replace_text 把 target 这段文字换成 content，content 留空即删除这段文字；rewrite 用 content 替换整篇正文
            content(string): 要写入的 Markdown；只有 replace_text 可以留空
            target(string): insert_after 和 insert_before 时是定位用的锚点：从某个块的行首开始原样复制，带上 ## 或 - 之类的开头符号，并且在全文只出现一次；replace_text 时是要被替换的原文
            replace_all_matches(boolean): 仅用于 replace_text：true 表示 target 出现多处时全部替换；默认 false，此时 target 出现多处会报错
        """
        return await self._guard(
            event,
            True,
            lambda: self._edit_content(
                ref=str(post or ""),
                mode=str(mode or "").strip().lower(),
                content=str(content or ""),
                target=str(target or ""),
                replace_all=_to_bool(replace_all_matches),
            ),
        )

    async def _edit_content(
        self, *, ref: str, mode: str, content: str, target: str, replace_all: bool
    ) -> str:
        if mode not in EDIT_MODES:
            raise BlogError(f"mode 必须是这些值之一：{'、'.join(EDIT_MODES)}。")
        if mode != "replace_text" and not content.strip():
            raise BlogError(f"{mode} 需要 content，不能为空。")
        needs_target = mode in ("insert_after", "insert_before", "replace_text")
        if needs_target and not target.strip():
            raise BlogError(
                f"{mode} 需要 target：请从 notion_blog_read 读到的正文里原样复制。"
            )
        if len(content.encode("utf-8")) > MAX_MARKDOWN_BYTES:
            raise BlogError("这段内容太长，一次请求放不下，请分成几段用 append 追加。")

        blog = await self._schema()
        post = await self._resolve(blog, ref)
        self._ensure_writable(post)
        path = f"/pages/{post.id}/markdown"

        operation: dict[str, Any]
        if mode == "rewrite":
            # A full rewrite drops every block Markdown cannot represent, so
            # check what is there first.
            current = await self.notion.request(
                "GET", path, params={"markdown_version": "v2"}
            )
            if current.get("truncated") or current.get("unknown_block_ids"):
                raise BlogError(
                    "这篇文章里有 Markdown 无法表示的块，或 Notion 没有返回全部内容，"
                    "整篇重写会丢掉这些部分。请改用 replace_text 只替换需要改的段落。"
                )
            operation = {
                "type": "replace_content",
                "replace_content": {"new_str": content.strip()},
            }
        elif mode == "replace_text":
            update: dict[str, Any] = {"old_str": target, "new_str": content}
            if replace_all:
                update["replace_all_matches"] = True
            operation = {
                "type": "update_content",
                "update_content": {"content_updates": [update]},
            }
        else:
            # Anchored positions exist only in Markdown v2. The deprecated
            # "after" string and "replace_content_range" are never used.
            position: dict[str, Any] = {
                "append": {"type": "end"},
                "prepend": {"type": "start"},
                "insert_after": {"type": "after_content", "anchor": target.strip()},
                "insert_before": {"type": "before_content", "anchor": target.strip()},
            }[mode]
            operation = {
                "type": "insert_content",
                "insert_content": {"content": content.strip(), "position": position},
            }
        operation["markdown_version"] = "v2"
        data = await self.notion.request("PATCH", path, body=operation)

        actions = {
            "append": "已在文末追加内容",
            "prepend": "已在开头插入内容",
            "insert_after": "已在指定位置之后插入内容",
            "insert_before": "已在指定位置之前插入内容",
            "replace_text": "已替换指定文字",
            "rewrite": "已重写整篇正文",
        }
        lines = [
            f"{actions[mode]}：《{post.title}》（page_id: {post.id}）",
            f"- 正文现在共 {len(str(data.get('markdown') or ''))} 字符",
        ]
        for warning in data.get("warnings") or []:
            if isinstance(warning, dict):
                lines.append(
                    f"- Notion 提示（{warning.get('code', '')}）："
                    f"{str(warning.get('message', ''))[:300]}"
                )
        refresh = await self._auto_refresh(post, post)
        if refresh:
            lines.append(f"- {refresh}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: add image
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_add_image")
    async def notion_blog_add_image(
        self,
        event: AstrMessageEvent,
        post: str = "",
        image_url: str = "",
        usage: str = "content",
        caption: str = "",
        after_text: str = "",
    ) -> str:
        """把图片上传到 Notion 并用在文章里：插入正文，或设为封面、图标。用于用户在聊天里发来的图片（包括被引用消息里的图片），或需要转存到 Notion 的图片链接。可以长期访问的外链图片不需要这个工具，直接在正文 Markdown 里写 ![说明](https://图片地址) 即可。

        Args:
            post(string): 目标文章：page_id、Notion 链接、站点链接、slug 或标题（可以只给一部分）
            image_url(string): 图片的 http(s) 链接；留空则使用用户这条消息里附带的图片或被引用消息里的图片，插入正文时最多取前 5 张，设为封面或图标时只取第一张
            usage(string): 用途：content 插入正文（默认）、cover 设为封面、icon 设为图标
            caption(string): 图片说明，仅插入正文时使用
            after_text(string): 仅插入正文时使用：把图片放在包含这段文字的那个顶层段落或标题之后，这段文字必须只出现在一个顶层块里；留空则放在文末
        """
        return await self._guard(
            event,
            True,
            lambda: self._add_image(
                event,
                ref=str(post or ""),
                image_url=str(image_url or "").strip(),
                usage=str(usage or "content").strip().lower(),
                caption=str(caption or "").strip(),
                after_text=str(after_text or "").strip(),
            ),
        )

    async def _max_upload_bytes(self) -> int:
        """The largest file the plugin uploads, in bytes.

        The workspace limit is read from the bot user and capped at the
        single-part ceiling. When it cannot be read, only the ceiling applies
        and Notion enforces the workspace limit itself.
        """
        if self._upload_limit is None:
            try:
                me = await self.notion.request("GET", "/users/me")
                limits = (me.get("bot") or {}).get("workspace_limits") or {}
                limit = int(limits.get("max_file_upload_size_in_bytes") or 0)
            except (NotionError, TypeError, ValueError):
                limit = 0
            if limit <= 0:
                return SINGLE_PART_LIMIT
            self._upload_limit = min(limit, SINGLE_PART_LIMIT)
        return self._upload_limit

    async def _collect_images(
        self, event: AstrMessageEvent, image_url: str, limit: int
    ) -> list[bytes]:
        """Load the image bytes named by the URL or attached to the message."""
        if image_url:
            return [await download_image(self._http, image_url, limit)]
        try:
            chain = list(event.get_messages() or [])
        except Exception:
            chain = []
        components: list[Any] = []
        for component in chain:
            if isinstance(component, Comp.Image):
                components.append(component)
            elif isinstance(component, Comp.Reply):
                components.extend(
                    inner
                    for inner in (component.chain or [])
                    if isinstance(inner, Comp.Image)
                )
        if not components:
            raise BlogError(
                "这条消息里没有图片。请让用户把图片和指令放在同一条消息里发送"
                "（或引用带图片的消息），或者提供图片链接。"
            )
        images: list[bytes] = []
        for component in components[:MAX_IMAGES_PER_CALL]:
            try:
                local_path = await component.convert_to_file_path()
            except Exception as exc:
                logger.error("notion_blog: cannot fetch chat image", exc_info=True)
                raise BlogError("无法获取聊天消息里的图片，请让用户重新发送。") from exc
            images.append(await asyncio.to_thread(read_file_limited, local_path, limit))
        return images

    async def _upload_image(self, data: bytes) -> str:
        """Upload image bytes to Notion and return the file upload ID."""
        sniffed = sniff_image(data)
        if sniffed is None:
            raise BlogError(
                "这个文件不是支持的图片格式（支持 PNG、JPEG、GIF、WebP、AVIF、BMP、ICO、SVG）。"
            )
        content_type, extension = sniffed
        filename = f"blog-{int(time.time())}-{uuid.uuid4().hex[:6]}{extension}"
        created = await self.notion.request(
            "POST",
            "/file_uploads",
            body={
                "mode": "single_part",
                "filename": filename,
                "content_type": content_type,
            },
        )
        upload_id = str(created.get("id") or "")
        if not upload_id:
            raise BlogError("Notion 没有返回文件上传 ID，上传失败。")
        # The send endpoint takes multipart/form-data with a "file" field.
        sent = await self.notion.request(
            "POST",
            f"/file_uploads/{upload_id}/send",
            files={"file": (filename, data, content_type)},
        )
        if sent.get("status") != "uploaded":
            raise BlogError(
                f"图片上传后的状态是 {sent.get('status') or '未知'}，没有成功。"
            )
        return upload_id

    async def _find_block(self, page_id: str, needle: str) -> str:
        """Return the ID of the single top-level block containing ``needle``."""
        matches: list[str] = []
        cursor = ""
        complete = False
        folded = needle.casefold()
        for _ in range(10):
            params: dict[str, Any] = {"page_size": 100}
            if cursor:
                params["start_cursor"] = cursor
            data = await self.notion.request(
                "GET", f"/blocks/{page_id}/children", params=params
            )
            for block in data.get("results") or []:
                if not isinstance(block, dict):
                    continue
                payload = block.get(str(block.get("type"))) or {}
                text = plain_text(payload.get("rich_text"))
                if folded in text.casefold():
                    matches.append(str(block.get("id")))
            cursor = str(data.get("next_cursor") or "")
            if not data.get("has_more") or not cursor:
                complete = True
                break
        if not complete:
            raise BlogError(
                "正文的顶层块超过 1000 个，无法确定「" + needle + "」的唯一位置。"
                "请留空 after_text 把图片放在文末。"
            )
        if not matches:
            raise BlogError(
                f"正文的顶层段落和标题里没有找到「{needle}」。请换一段正文里存在的文字，"
                "或者留空 after_text 把图片放在文末。"
            )
        if len(matches) > 1:
            raise BlogError(
                f"有 {len(matches)} 个顶层块包含「{needle}」，请给一段只出现一次的文字。"
            )
        return matches[0]

    async def _add_image(
        self,
        event: AstrMessageEvent,
        *,
        ref: str,
        image_url: str,
        usage: str,
        caption: str,
        after_text: str,
    ) -> str:
        if usage not in ("content", "cover", "icon"):
            raise BlogError("usage 必须是 content、cover 或 icon。")
        blog = await self._schema()
        post = await self._resolve(blog, ref)
        self._ensure_writable(post)
        # Resolve the position before uploading so a bad anchor wastes nothing.
        position: dict[str, Any] | None = None
        if usage == "content" and after_text:
            block_id = await self._find_block(post.id, after_text)
            position = {"type": "after_block", "after_block": {"id": block_id}}

        limit = await self._max_upload_bytes()
        images = await self._collect_images(event, image_url, limit)
        if usage != "content":
            images = images[:1]
        upload_ids = [await self._upload_image(data) for data in images]

        if usage == "content":
            children = []
            for upload_id in upload_ids:
                image: dict[str, Any] = {
                    "type": "file_upload",
                    "file_upload": {"id": upload_id},
                }
                if caption:
                    image["caption"] = rich_text(caption)
                children.append({"type": "image", "image": image})
            body: dict[str, Any] = {"children": children}
            if position is not None:
                body["position"] = position
            await self.notion.request(
                "PATCH", f"/blocks/{post.id}/children", body=body
            )
            where = f"「{after_text}」之后" if position else "文末"
            result = f"已把 {len(children)} 张图片插入《{post.title}》的{where}。"
        else:
            await self.notion.request(
                "PATCH",
                f"/pages/{post.id}",
                body={
                    usage: {"type": "file_upload", "file_upload": {"id": upload_ids[0]}}
                },
            )
            label = "封面" if usage == "cover" else "图标"
            result = f"已把图片设为《{post.title}》的{label}。"
        refresh = await self._auto_refresh(post, post)
        return f"{result}\n- {refresh}" if refresh else result

    # ------------------------------------------------------------------
    # Tools: delete, confirm, restore
    # ------------------------------------------------------------------
    def _session_key(self, event: AstrMessageEvent) -> str:
        """Key for per-conversation, per-user state kept in memory."""
        return f"{event.unified_msg_origin}|{self._sender_id(event)}"

    def _pending_delete(self, event: AstrMessageEvent) -> dict[str, Any] | None:
        """The unexpired delete request of this user in this conversation."""
        key = self._session_key(event)
        pending = self._pending_deletes.get(key)
        if pending is not None and pending["expires"] < time.monotonic():
            del self._pending_deletes[key]
            return None
        return pending

    @filter.llm_tool(name="notion_blog_delete")
    async def notion_blog_delete(self, event: AstrMessageEvent, post: str = "") -> str:
        """登记一条删除文章的请求。这一步不删除任何内容；调用后要告诉用户是哪一篇并询问是否确认，用户在下一条消息里同意后再调用 notion_blog_confirm_delete。如果用户只是不想让文章在站点上显示，用 notion_blog_update 修改状态即可，不需要删除。

        Args:
            post(string): 要删除的文章：page_id、Notion 链接、站点链接、slug 或标题（可以只给一部分）
        """
        return await self._guard(
            event, True, lambda: self._request_delete(event, str(post or ""))
        )

    async def _request_delete(self, event: AstrMessageEvent, ref: str) -> str:
        blog = await self._schema()
        post = await self._resolve(blog, ref)
        self._ensure_writable(post)
        self._pending_deletes[self._session_key(event)] = {
            "page_id": post.id,
            "title": post.title,
            "post": post,
            "expires": time.monotonic() + self.confirm_timeout,
            "offered": False,
        }
        # A confirmation must come from a later message, never from the one
        # that asked for the deletion.
        event.set_extra(DELETE_MARK, True)
        return (
            "已登记删除请求，尚未删除：\n"
            f"{self._describe(post)}\n"
            "请把标题告诉用户并询问是否确认删除（文章会进入 Notion 回收站，可以恢复）。"
            "用户在下一条消息里明确同意后，再调用 notion_blog_confirm_delete；"
            "用户没有同意，这条请求就作废。请求最长保留 "
            f"{self.confirm_timeout // 60} 分钟。现在不要调用确认工具。"
        )

    @filter.llm_tool(name="notion_blog_confirm_delete")
    async def notion_blog_confirm_delete(
        self, event: AstrMessageEvent, page_id: str = ""
    ) -> str:
        """执行之前用 notion_blog_delete 登记的删除，把文章移入 Notion 回收站。只有用户在登记之后的新消息里明确同意了才可以调用。

        Args:
            page_id(string): 待删除文章的 page_id，用于核对，可留空
        """
        return await self._guard(
            event, True, lambda: self._confirm_delete(event, str(page_id or ""))
        )

    async def _confirm_delete(self, event: AstrMessageEvent, page_id: str) -> str:
        if event.get_extra(DELETE_MARK, False):
            return (
                "删除请求是在这同一条消息里刚登记的，还没有得到用户确认。"
                "请先询问用户，等用户在新的消息里同意后再调用。"
            )
        pending = self._pending_delete(event)
        if pending is None:
            return (
                "当前没有待确认的删除请求（没有登记过、已经作废或已经超时）。"
                "需要删除请重新调用 notion_blog_delete。"
            )
        wanted = extract_id(page_id)
        if page_id.strip() and compact_id(wanted) != compact_id(pending["page_id"]):
            return (
                f"待确认删除的是《{pending['title']}》（page_id: {pending['page_id']}），"
                "与传入的 page_id 不一致，没有删除。请和用户核对。"
            )
        # Trashing is an Update page request with "in_trash"; the API has no
        # separate trash endpoint and no longer accepts "archived".
        await self.notion.request(
            "PATCH", f"/pages/{pending['page_id']}", body={"in_trash": True}
        )
        key = self._session_key(event)
        self._pending_deletes.pop(key, None)
        self._recent_trash[key] = {
            "page_id": pending["page_id"],
            "title": pending["title"],
        }
        lines = [
            f"已把《{pending['title']}》移入 Notion 回收站（page_id: {pending['page_id']}）。"
            "如需撤销，可以用 notion_blog_restore 恢复。"
        ]
        refresh = await self._auto_refresh(pending["post"], None)
        if refresh:
            lines.append(f"- {refresh}")
        return "\n".join(lines)

    @filter.llm_tool(name="notion_blog_restore")
    async def notion_blog_restore(
        self, event: AstrMessageEvent, page_id: str = ""
    ) -> str:
        """把文章从 Notion 回收站恢复。

        Args:
            page_id(string): 要恢复的文章的 page_id 或 Notion 链接；留空则恢复当前用户在当前会话里最近一次通过本插件删除的那一篇
        """
        return await self._guard(
            event, True, lambda: self._restore(event, str(page_id or ""))
        )

    async def _restore(self, event: AstrMessageEvent, ref: str) -> str:
        key = self._session_key(event)
        target = extract_id(ref)
        if not target:
            if ref.strip():
                raise BlogError(
                    "回收站里的文章无法按标题或 slug 查找，请提供 page_id 或 Notion 链接。"
                )
            recent = self._recent_trash.get(key)
            if recent is None:
                raise BlogError(
                    "没有记录到当前会话里通过本插件删除的文章，请提供要恢复文章的 page_id。"
                )
            target = recent["page_id"]
        blog = await self._schema()
        page = await self.notion.request("GET", f"/pages/{target}")
        post = self._own_post(blog, page, allow_trashed=True)
        self._ensure_writable(post)
        if not post.in_trash:
            return f"《{post.title}》不在回收站里，无需恢复。"
        restored = await self.notion.request(
            "PATCH", f"/pages/{post.id}", body={"in_trash": False}
        )
        post = await self._post_from(blog, restored)
        self._recent_trash.pop(key, None)
        lines = ["已从回收站恢复：", self._describe(post)]
        refresh = await self._auto_refresh(None, post)
        if refresh:
            lines.append(f"- {refresh}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tool: refresh site
    # ------------------------------------------------------------------
    @filter.llm_tool(name="notion_blog_refresh_site")
    async def notion_blog_refresh_site(
        self, event: AstrMessageEvent, post: str = "", full: bool = False
    ) -> str:
        """让博客站点立即重新生成页面，使 Notion 里的改动在站点上显示。配置了站点刷新时，通过本插件做的修改已经自动刷新了受影响的页面，不需要再调用；用户直接在 Notion 里改了内容，或者反映站点没有更新时使用。

        Args:
            post(string): 只刷新这篇文章相关的页面：page_id、Notion 链接、站点链接、slug 或标题（可以只给一部分）；留空则刷新首页、归档页、分类索引页和标签索引页
            full(boolean): true 表示清空站点的数据缓存并重新生成全站页面，耗时较长，只在用户明确要求全站刷新时使用
        """
        return await self._guard(
            event, True, lambda: self._refresh(str(post or ""), _to_bool(full))
        )

    async def _refresh(self, ref: str, full: bool) -> str:
        if not self.site.can_revalidate:
            raise BlogError(
                "还没有配置站点刷新。需要在插件配置里填写 blog_base_url 和 revalidate_token，"
                "并在 NotionNext 的部署环境里把 REVALIDATION_TOKEN 设为相同的值。"
                + NO_REFRESH_NOTE
            )
        if full:
            result = await revalidate(
                self._http, self.site, [], full=True, budget=50.0, logger=logger
            )
            return f"全站刷新：{result.message}"
        if ref.strip():
            blog = await self._schema()
            post = await self._resolve(blog, ref)
            paths = affected_paths(post, post, self.site.url_prefix)
            if not paths:
                return (
                    f"《{post.title}》当前状态是 {post.status or '未设置'}，"
                    "站点不显示它，没有需要刷新的页面。"
                )
        else:
            paths = list(LIST_PATHS)
        result = await revalidate(
            self._http, self.site, paths, budget=50.0, logger=logger
        )
        return f"站点刷新：{result.message}"

    # ------------------------------------------------------------------
    # Hook
    # ------------------------------------------------------------------
    @filter.on_llm_request()
    async def notion_blog_pending_hint(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Offer a pending delete to the model for exactly one user message.

        The message that follows a delete request may confirm it. If it does
        not, the request is dropped when the next message arrives, so a later
        unrelated message can never confirm a stale request. The reminder is
        a temporary user content part: it is not written to the conversation
        history and does not touch the system prompt.
        """
        try:
            # Scheduled tasks and background results also pass through here.
            if getattr(event, "event_kind", "message") != "message":
                return
            if event.get_extra(DELETE_MARK, False):
                return
            pending = self._pending_delete(event)
            if pending is None:
                return
            if pending["offered"] and not event.get_extra(OFFER_MARK, False):
                self._pending_deletes.pop(self._session_key(event), None)
                return
            pending["offered"] = True
            event.set_extra(OFFER_MARK, True)
            req.extra_user_content_parts.append(
                TextPart(
                    text=(
                        "<notion_blog_pending_delete>"
                        f"这位用户之前请求删除博客文章《{pending['title']}》"
                        f"（page_id: {pending['page_id']}），正在等待确认。"
                        "只有当用户这条消息明确同意删除时，才调用 "
                        "notion_blog_confirm_delete；否则不要调用，这条删除请求随即作废。"
                        "</notion_blog_pending_delete>"
                    )
                ).mark_as_temp()
            )
        except Exception:
            logger.error("notion_blog: cannot add pending delete hint", exc_info=True)
