"""Mapping between NotionNext's blog fields and Notion data source columns.

NotionNext 4.11.0 reads its database through Notion's unofficial API and
expects these columns:

* ``title`` (title), ``slug`` / ``summary`` / ``password`` (text)
* ``type`` / ``status`` / ``category`` (**Select**; it takes the first select
  value, so Notion's native Status column type does not work on the site)
* ``tags`` (multi-select, split on commas), ``date`` (date, ``start_date`` only)

A row is shown as a post when ``type == "Post"`` and ``status == "Published"``.
``Invisible`` rows are not listed but can be opened by URL. Every other status
is ignored by the site.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from .errors import BlogError

FIELDS = (
    "title",
    "type",
    "status",
    "slug",
    "summary",
    "category",
    "date",
    "tags",
    "password",
)

LABELS = {
    "title": "标题",
    "type": "类型",
    "status": "状态",
    "slug": "slug",
    "summary": "摘要",
    "category": "分类",
    "date": "日期",
    "tags": "标签",
    "password": "密码",
}

# Column types NotionNext can read for each field.
EXPECTED_TYPES = {
    "title": ("title",),
    "type": ("select",),
    "status": ("select",),
    "slug": ("rich_text",),
    "summary": ("rich_text",),
    "category": ("select",),
    "date": ("date",),
    "tags": ("multi_select",),
    "password": ("rich_text",),
}

PUBLISHED = "Published"
INVISIBLE = "Invisible"
VISIBLE_STATUSES = (PUBLISHED, INVISIBLE)

# Notion limits: 2000 UTF-16 units per text item, 100 items per rich text.
_TEXT_ITEM_LIMIT = 2000
_TEXT_ITEMS_MAX = 100

_TEXT_FILTER_KEYS = {
    "title": "title",
    "rich_text": "rich_text",
    "url": "url",
    "email": "email",
    "phone_number": "phone_number",
}
OPTION_TYPES = ("select", "multi_select", "status")


def compact_id(value: Any) -> str:
    """Return an ID without dashes, lower-cased, for comparisons."""
    return str(value or "").replace("-", "").strip().lower()


def dashed_id(value: Any) -> str:
    """Return the canonical dashed UUID, or ``""`` if ``value`` is not an ID."""
    compact = compact_id(value)
    if not re.fullmatch(r"[0-9a-f]{32}", compact):
        return ""
    return (
        f"{compact[:8]}-{compact[8:12]}-{compact[12:16]}-"
        f"{compact[16:20]}-{compact[20:]}"
    )


def extract_id(text: Any) -> str:
    """Return the dashed ID in a Notion ID or Notion URL, else ``""``.

    For URLs the ID is the 32 hex characters ending the last path segment;
    the ``?v=`` query value is a view ID and is ignored.
    """
    value = str(text or "").strip()
    if not value:
        return ""
    if re.match(r"https?://", value, re.IGNORECASE):
        path = re.split(r"[?#]", value, maxsplit=1)[0]
        if not re.match(
            r"https?://([\w-]+\.)*notion\.(so|site|com)/", path, re.IGNORECASE
        ):
            return ""
        last = path.rstrip("/").rsplit("/", 1)[-1].replace("-", "")
        match = re.search(r"([0-9a-fA-F]{32})$", last)
        return dashed_id(match.group(1)) if match else ""
    return dashed_id(value)


def plain_text(items: Any) -> str:
    """Join the ``plain_text`` of a rich text array."""
    if not isinstance(items, list):
        return ""
    return "".join(
        str(item.get("plain_text", "")) for item in items if isinstance(item, dict)
    )


def rich_text(text: str) -> list[dict[str, Any]]:
    """Build a rich text array, splitting at Notion's per-item limit."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for char in text:
        # Notion counts UTF-16 code units; astral characters take two.
        units = 2 if ord(char) > 0xFFFF else 1
        if size + units > _TEXT_ITEM_LIMIT:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(char)
        size += units
    if current:
        chunks.append("".join(current))
    if len(chunks) > _TEXT_ITEMS_MAX:
        raise BlogError("文本太长，超过了 Notion 单个属性的容量（约 20 万字符）。")
    return [{"type": "text", "text": {"content": chunk}} for chunk in chunks]


@dataclass
class Column:
    """A data source column mapped to a blog field."""

    field: str
    name: str
    type: str
    options: list[str] = field(default_factory=list)


@dataclass
class Post:
    """A database row as the plugin sees it. The password text is never kept."""

    id: str = ""
    title: str = ""
    type: str = ""
    status: str = ""
    slug: str = ""
    summary: str = ""
    category: str = ""
    tags: list[str] = field(default_factory=list)
    date: str = ""
    date_end: str = ""
    has_password: bool = False
    icon: str = ""
    cover: str = ""
    url: str = ""
    created_time: str = ""
    last_edited_time: str = ""
    in_trash: bool = False
    data_source_id: str = ""

    @property
    def visible(self) -> bool:
        """Whether the site renders this row at all."""
        return self.status in VISIBLE_STATUSES


def _read_value(prop: Any) -> Any:
    """Convert a page property value to text, a list of names or a date dict."""
    if not isinstance(prop, dict):
        return None
    kind = prop.get("type")
    value = prop.get(kind) if kind else None
    if kind in ("title", "rich_text"):
        return plain_text(value)
    if kind in ("select", "status"):
        return str(value.get("name", "")) if isinstance(value, dict) else ""
    if kind == "multi_select":
        if not isinstance(value, list):
            return []
        return [str(item.get("name", "")) for item in value if isinstance(item, dict)]
    if kind == "date":
        return value if isinstance(value, dict) else None
    if kind in ("url", "email", "phone_number"):
        return str(value or "")
    if kind == "number":
        return "" if value is None else str(value)
    if kind == "checkbox":
        return "true" if value else ""
    return ""


def _read_icon(icon: Any) -> str:
    """Describe a page icon without exposing expiring Notion file URLs."""
    if not isinstance(icon, dict):
        return ""
    kind = icon.get("type")
    if kind == "emoji":
        return str(icon.get("emoji", ""))
    if kind == "external":
        return str((icon.get("external") or {}).get("url", ""))
    if kind == "file":
        return "（Notion 托管的图片）"
    if kind in ("custom_emoji", "icon"):
        return str((icon.get(kind) or {}).get("name", "")) or "（自定义图标）"
    return ""


def _read_cover(cover: Any) -> str:
    """Describe a page cover without exposing expiring Notion file URLs."""
    if not isinstance(cover, dict):
        return ""
    if cover.get("type") == "external":
        return str((cover.get("external") or {}).get("url", ""))
    if cover.get("type") == "file":
        return "（Notion 托管的图片）"
    return ""


class BlogSchema:
    """The blog data source: column mapping, value encoding and filters."""

    def __init__(self, data_source: dict[str, Any], names: dict[str, str]) -> None:
        self.id = dashed_id(data_source.get("id")) or str(data_source.get("id", ""))
        self.title = plain_text(data_source.get("title"))
        self.names = {key: (names.get(key) or key) for key in FIELDS}
        self.columns: dict[str, Column] = {}
        self.notes: list[str] = []

        properties = data_source.get("properties")
        if not isinstance(properties, dict):
            properties = {}
        by_casefold = {str(name).casefold(): str(name) for name in properties}
        for key in FIELDS:
            wanted = self.names[key]
            actual = wanted if wanted in properties else None
            if actual is None:
                actual = by_casefold.get(wanted.casefold())
                if actual is not None:
                    self.notes.append(
                        f"{LABELS[key]}列在 Notion 里的名称是「{actual}」，与插件配置的"
                        f"「{wanted}」大小写不同。NotionNext 按列名精确匹配，"
                        "请确认站点使用的列名与 Notion 一致。"
                    )
            if actual is None and key == "title":
                # Every data source has exactly one title column.
                actual = next(
                    (
                        str(name)
                        for name, definition in properties.items()
                        if isinstance(definition, dict)
                        and definition.get("type") == "title"
                    ),
                    None,
                )
                if actual is not None:
                    self.notes.append(
                        f"数据库里没有名为「{wanted}」的列，插件改用标题列"
                        f"「{actual}」。NotionNext 默认读取名为「title」的列，"
                        "可以用环境变量 NEXT_PUBLIC_NOTION_PROPERTY_TITLE 修改。"
                    )
            if actual is None:
                continue
            definition = properties.get(actual)
            if not isinstance(definition, dict):
                continue
            kind = str(definition.get("type", ""))
            options: list[str] = []
            if kind in OPTION_TYPES:
                raw = (definition.get(kind) or {}).get("options")
                if isinstance(raw, list):
                    options = [
                        str(item.get("name", ""))
                        for item in raw
                        if isinstance(item, dict) and item.get("name")
                    ]
            self.columns[key] = Column(key, actual, kind, options)

    # ------------------------------------------------------------------
    # Columns
    # ------------------------------------------------------------------
    def column(self, key: str) -> Column | None:
        """Return the column mapped to ``key``, if the database has one."""
        return self.columns.get(key)

    def require(self, key: str) -> Column:
        """Return the column mapped to ``key`` or explain that it is missing."""
        column = self.columns.get(key)
        if column is None:
            raise BlogError(
                f"博客数据库里没有「{self.names[key]}」列，无法读写{LABELS[key]}。"
                "请在 Notion 里添加这一列，或在插件配置的 property_names 里"
                "填写实际的列名。"
            )
        return column

    def property_names(self, keys: tuple[str, ...] = FIELDS) -> list[str]:
        """Column names to request through ``filter_properties``."""
        names: list[str] = []
        for key in keys:
            column = self.columns.get(key)
            if column is not None and column.name not in names:
                names.append(column.name)
        return names

    def issues(self) -> list[str]:
        """Problems that stop NotionNext from reading rows correctly."""
        found = list(self.notes)
        for key in FIELDS:
            column = self.columns.get(key)
            if column is None:
                found.append(
                    f"数据库里没有「{self.names[key]}」列（{LABELS[key]}），"
                    "相关功能不可用。"
                )
                continue
            if column.type in EXPECTED_TYPES[key]:
                continue
            if column.type == "status":
                consequence = (
                    "站点会把所有行都当作未发布，一篇文章也不显示"
                    if key == "status"
                    else f"站点读不出{LABELS[key]}"
                )
                found.append(
                    f"「{column.name}」列是 Notion 原生的 Status 类型。NotionNext "
                    f"只识别 Select 类型，{consequence}。"
                )
            else:
                expected = "、".join(EXPECTED_TYPES[key])
                found.append(
                    f"「{column.name}」列是 {column.type} 类型，而 NotionNext 按 "
                    f"{expected} 类型读取{LABELS[key]}。"
                )
        for key, needed in (("status", VISIBLE_STATUSES), ("type", ("Post",))):
            column = self.columns.get(key)
            if column is None or column.type not in OPTION_TYPES:
                continue
            missing = [name for name in needed if name not in column.options]
            if missing:
                found.append(
                    f"「{column.name}」列缺少选项 {'、'.join(missing)}。"
                    "NotionNext 默认用这些值识别文章和发布状态。"
                )
        return found

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    def parse_page(self, page: dict[str, Any]) -> Post:
        """Convert a Notion page object into a ``Post``."""
        properties = page.get("properties")
        if not isinstance(properties, dict):
            properties = {}

        def value(key: str) -> Any:
            column = self.columns.get(key)
            return _read_value(properties.get(column.name)) if column else None

        def text(key: str) -> str:
            raw = value(key)
            if isinstance(raw, list):
                return raw[0] if raw else ""
            return raw if isinstance(raw, str) else ""

        tags = value("tags")
        if isinstance(tags, str):
            tags = [tags] if tags else []
        date_value = value("date")
        if not isinstance(date_value, dict):
            date_value = {}
        parent = page.get("parent")
        if not isinstance(parent, dict):
            parent = {}
        return Post(
            id=dashed_id(page.get("id")) or str(page.get("id", "")),
            title=text("title"),
            type=text("type"),
            status=text("status"),
            slug=text("slug"),
            summary=text("summary"),
            category=text("category"),
            tags=[tag for tag in (tags or []) if tag],
            date=str(date_value.get("start") or ""),
            date_end=str(date_value.get("end") or ""),
            has_password=bool(text("password")),
            icon=_read_icon(page.get("icon")),
            cover=_read_cover(page.get("cover")),
            url=str(page.get("url") or ""),
            created_time=str(page.get("created_time") or ""),
            last_edited_time=str(page.get("last_edited_time") or ""),
            in_trash=bool(page.get("in_trash")),
            data_source_id=dashed_id(parent.get("data_source_id")),
        )

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------
    def match_option(self, key: str, value: str) -> tuple[str, bool]:
        """Resolve an option name against the column's existing options.

        Returns:
            The name to write and whether writing it creates a new option.

        Raises:
            BlogError: The name is invalid, or ``type`` / ``status`` would get
                a value the site does not know. Those two decide whether a row
                is shown, so a typo must not silently create a new option.
        """
        column = self.require(key)
        name = value.strip()
        if column.type not in OPTION_TYPES:
            return name, False
        for option in column.options:
            if option == name:
                return option, False
        for option in column.options:
            if option.casefold() == name.casefold():
                return option, False
        if "," in name:
            raise BlogError(
                f"{LABELS[key]}「{name}」里有英文逗号，Notion 的选项名不允许逗号。"
            )
        if key in ("type", "status") or column.type == "status":
            choices = "、".join(column.options) or "（暂无选项）"
            raise BlogError(
                f"{LABELS[key]}不能设为「{name}」，数据库里现有的选项是：{choices}。"
                "如果确实需要新选项，请先在 Notion 里添加。"
            )
        return name, True

    def encode(self, key: str, value: Any) -> tuple[str, Any]:
        """Build the page property entry for ``key``.

        Args:
            key: Blog field name.
            value: Text, a list of names for multi-select, or None to clear.

        Returns:
            The column name and its property value object.
        """
        column = self.require(key)
        kind = column.type
        if value is None:
            if kind in ("title", "rich_text", "multi_select"):
                return column.name, {kind: []}
            if kind in ("select", "status", "date", "url", "number"):
                return column.name, {kind: None}
            raise BlogError(
                f"「{column.name}」列是 {kind} 类型，插件不支持清空它。"
            )
        if kind in ("title", "rich_text"):
            return column.name, {kind: rich_text(str(value))}
        if kind in ("select", "status"):
            name = value[0] if isinstance(value, list) and value else value
            return column.name, {kind: {"name": str(name)}}
        if kind == "multi_select":
            names = value if isinstance(value, list) else [value]
            return column.name, {kind: [{"name": str(name)} for name in names]}
        if kind == "date":
            return column.name, {kind: {"start": str(value)}}
        if kind == "url":
            return column.name, {kind: str(value)}
        raise BlogError(
            f"「{column.name}」列是 {kind} 类型，插件不支持写入这种类型。"
        )

    # ------------------------------------------------------------------
    # Query filters
    # ------------------------------------------------------------------
    def text_filter(self, key: str, operator: str, value: str) -> dict | None:
        """Filter on a text-like column; None if the column cannot be filtered.

        The filter key follows the column's real type (``title`` for the title
        column, ``rich_text`` for text), as the query schema requires.
        """
        column = self.columns.get(key)
        filter_key = _TEXT_FILTER_KEYS.get(column.type) if column else None
        if column is None or filter_key is None:
            return None
        return {"property": column.name, filter_key: {operator: value}}

    def option_filter(self, key: str, value: str) -> dict:
        """Filter rows whose ``key`` column has (or contains) an option.

        Raises:
            BlogError: The option does not exist. Notion rejects unknown names
                for status columns, and for the others the result would just
                be empty, so listing the real options is more useful.
        """
        column = self.require(key)
        if column.type in OPTION_TYPES:
            name = value.strip()
            match = next(
                (o for o in column.options if o.casefold() == name.casefold()), None
            )
            if match is None:
                choices = "、".join(column.options) or "（暂无选项）"
                raise BlogError(
                    f"没有名为「{name}」的{LABELS[key]}。现有的{LABELS[key]}："
                    f"{choices}。"
                )
            operator = "contains" if column.type == "multi_select" else "equals"
            return {"property": column.name, column.type: {operator: match}}
        text = self.text_filter(key, "equals", value.strip())
        if text is None:
            raise BlogError(f"「{column.name}」列的类型不支持筛选。")
        return text

    def date_filter(self, operator: str, value: str) -> dict:
        """Filter on the date column with a single operator."""
        column = self.require("date")
        if column.type != "date":
            raise BlogError(f"「{column.name}」列不是日期类型，不能按日期筛选。")
        return {"property": column.name, "date": {operator: value}}
