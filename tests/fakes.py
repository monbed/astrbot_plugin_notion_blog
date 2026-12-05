"""Test doubles: stand-ins for ``httpx`` and the AstrBot API, and a fake Notion.

``FakeNotion`` keeps pages in memory and validates requests against the
constraints of the Notion API reference for version 2026-12-01. Unknown body
fields, filter keys that do not match the column type, removed parameters and
exceeded limits are answered with an error response.
"""

import copy
import importlib
import logging
import re
import sys
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "blogplugin"

DB_ID = "11111111-1111-4111-8111-111111111111"
DS_ID = "22222222-2222-4222-8222-222222222222"
OTHER_DS_ID = "33333333-3333-4333-8333-333333333333"
TOKEN = "secret_test_token"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# ----------------------------------------------------------------------
# Module stand-ins
# ----------------------------------------------------------------------
def _install_httpx() -> None:
    if "httpx" in sys.modules:
        return
    module = types.ModuleType("httpx")

    class HTTPError(Exception):
        pass

    class TransportError(HTTPError):
        pass

    class TimeoutException(TransportError):
        pass

    class ConnectError(TransportError):
        pass

    class ConnectTimeout(TimeoutException):
        pass

    class ReadTimeout(TimeoutException):
        pass

    class AsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    for item in (
        HTTPError,
        TransportError,
        TimeoutException,
        ConnectError,
        ConnectTimeout,
        ReadTimeout,
        AsyncClient,
    ):
        setattr(module, item.__name__, item)
    sys.modules["httpx"] = module


class FakeImage:
    """Stand-in for ``astrbot.api.message_components.Image``."""

    def __init__(self, path: str) -> None:
        self.path = path

    async def convert_to_file_path(self) -> str:
        return self.path


class FakeReply:
    """Stand-in for ``astrbot.api.message_components.Reply``."""

    def __init__(self, chain: list[Any]) -> None:
        self.chain = chain


class FakeTextPart:
    def __init__(self, text: str) -> None:
        self.text = text
        self.temp = False

    def mark_as_temp(self) -> "FakeTextPart":
        self.temp = True
        return self


class FakeRequest:
    def __init__(self) -> None:
        self.extra_user_content_parts: list[Any] = []
        self.system_prompt = ""


class FakeEvent:
    """Stand-in for ``AstrMessageEvent``; one instance is one message."""

    event_kind = "message"

    def __init__(
        self,
        sender: str = "owner",
        *,
        admin: bool = True,
        origin: str = "test:FriendMessage:owner",
        messages: list[Any] | None = None,
    ) -> None:
        self.unified_msg_origin = origin
        self._sender = sender
        self._admin = admin
        self._extras: dict[str, Any] = {}
        self._messages = messages or []

    def get_sender_id(self) -> str:
        return self._sender

    def is_admin(self) -> bool:
        return self._admin

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value

    def get_extra(self, key: str, default: Any = None) -> Any:
        return self._extras.get(key, default)

    def get_messages(self) -> list[Any]:
        return self._messages


def _install_astrbot() -> None:
    if "astrbot.api" in sys.modules:
        return

    class _Filter:
        @staticmethod
        def llm_tool(name: str | None = None):
            def decorate(func):
                func.llm_tool_name = name or func.__name__
                return func

            return decorate

        @staticmethod
        def on_llm_request():
            return lambda func: func

    class Star:
        def __init__(self, context: Any) -> None:
            self.context = context

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = logging.getLogger("astrbot-test")
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = FakeEvent
    event.filter = _Filter()
    provider = types.ModuleType("astrbot.api.provider")
    provider.ProviderRequest = FakeRequest
    star = types.ModuleType("astrbot.api.star")
    star.Context = object
    star.Star = Star
    components = types.ModuleType("astrbot.api.message_components")
    components.Image = FakeImage
    components.Reply = FakeReply
    agents = types.ModuleType("astrbot.api.agents")
    agents.TextPart = FakeTextPart
    api.message_components = components
    for name, module in (
        ("astrbot", astrbot),
        ("astrbot.api", api),
        ("astrbot.api.event", event),
        ("astrbot.api.provider", provider),
        ("astrbot.api.star", star),
        ("astrbot.api.message_components", components),
        ("astrbot.api.agents", agents),
    ):
        sys.modules[name] = module


def load_plugin_module():
    """Import the plugin's ``main`` the way AstrBot does: as part of a package."""
    _install_httpx()
    _install_astrbot()
    if PACKAGE not in sys.modules:
        package = types.ModuleType(PACKAGE)
        package.__path__ = [str(ROOT)]
        sys.modules[PACKAGE] = package
    return importlib.import_module(f"{PACKAGE}.main")


def load(name: str):
    """Import a submodule of the plugin, e.g. ``notion_blog.client``."""
    load_plugin_module()
    return importlib.import_module(f"{PACKAGE}.{name}")


# ----------------------------------------------------------------------
# Fake Notion
# ----------------------------------------------------------------------
class Reject(Exception):
    """An error response the fake server sends."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class FakeResponse:
    def __init__(
        self, status: int, data: Any, headers: dict[str, str] | None = None
    ) -> None:
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self.content = b"x" if data is not None else b""
        self.text = str(data)

    def json(self) -> Any:
        if self._data is None:
            raise ValueError("no body")
        return self._data


def _invalid(message: str) -> Reject:
    return Reject(400, "validation_error", message)


def _only_keys(obj: Any, allowed: set[str], where: str) -> None:
    """Enforce ``additionalProperties: false``."""
    if not isinstance(obj, dict):
        raise _invalid(f"{where} should be an object")
    extra = set(obj) - allowed
    if extra:
        raise _invalid(f"{where} has unexpected fields: {sorted(extra)}")


def default_schema(status_type: str = "select") -> dict[str, Any]:
    """The column layout of the NotionNext template."""

    def options(*names: str) -> dict[str, Any]:
        return {"options": [{"id": n, "name": n, "color": "default"} for n in names]}

    return {
        "title": {"id": "title", "name": "title", "type": "title", "title": {}},
        "type": {
            "id": "a",
            "name": "type",
            "type": "select",
            "select": options("Post", "Page", "Menu", "SubMenu", "Notice", "Config"),
        },
        "status": {
            "id": "b",
            "name": "status",
            "type": status_type,
            status_type: options("Published", "Invisible", "Draft"),
        },
        "slug": {"id": "c", "name": "slug", "type": "rich_text", "rich_text": {}},
        "summary": {"id": "d", "name": "summary", "type": "rich_text", "rich_text": {}},
        "category": {
            "id": "e",
            "name": "category",
            "type": "select",
            "select": options("技术", "随笔"),
        },
        "date": {"id": "f", "name": "date", "type": "date", "date": {}},
        "tags": {
            "id": "g",
            "name": "tags",
            "type": "multi_select",
            "multi_select": options("Python", "Notion"),
        },
        "password": {
            "id": "h",
            "name": "password",
            "type": "rich_text",
            "rich_text": {},
        },
    }


_TEXT_OPERATORS = {
    "equals",
    "does_not_equal",
    "contains",
    "does_not_contain",
    "starts_with",
    "ends_with",
    "is_empty",
    "is_not_empty",
}
_FILTER_OPERATORS = {
    "title": _TEXT_OPERATORS,
    "rich_text": _TEXT_OPERATORS,
    "url": _TEXT_OPERATORS,
    "select": {"equals", "does_not_equal", "is_empty", "is_not_empty"},
    "status": {
        "equals",
        "does_not_equal",
        "group_equals",
        "group_does_not_equal",
        "is_empty",
        "is_not_empty",
    },
    "multi_select": {"contains", "does_not_contain", "is_empty", "is_not_empty"},
    "date": {
        "equals",
        "before",
        "after",
        "on_or_before",
        "on_or_after",
        "is_empty",
        "is_not_empty",
    },
}
_VERSIONS = {"2026-03-11", "2026-12-01"}


class FakeNotion:
    """In-memory Notion with strict request validation."""

    def __init__(self, schema: dict[str, Any] | None = None) -> None:
        self.schema = schema or default_schema()
        self.pages: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.databases = {DB_ID: [{"id": DS_ID, "name": "Blog"}]}
        # Responses to return before normal handling, keyed by (method, path).
        self.scripted: dict[tuple[str, str], list[Any]] = {}
        self.site_handler: Any = None
        self.site_calls: list[dict[str, Any]] = []
        self._counter = 0

    # -- helpers used by tests -------------------------------------------
    def new_id(self) -> str:
        self._counter += 1
        return f"aaaaaaaa-aaaa-4aaa-8aaa-{self._counter:012d}"

    def add_page(
        self,
        title: str,
        *,
        type: str = "Post",
        status: str = "Published",
        slug: str = "",
        summary: str = "",
        category: str = "",
        tags: list[str] | None = None,
        date: str = "2026-11-01",
        markdown: str = "",
        data_source_id: str = DS_ID,
        password: str = "",
    ) -> str:
        page_id = self.new_id()
        properties = {
            "title": self._stored("title", {"title": self._text(title)}),
            "type": self._stored("type", {"select": {"name": type} if type else None}),
            "status": self._stored(
                "status",
                {self.schema["status"]["type"]: {"name": status} if status else None},
            ),
            "slug": self._stored("slug", {"rich_text": self._text(slug)}),
            "summary": self._stored("summary", {"rich_text": self._text(summary)}),
            "category": self._stored(
                "category", {"select": {"name": category} if category else None}
            ),
            "date": self._stored("date", {"date": {"start": date} if date else None}),
            "tags": self._stored(
                "tags", {"multi_select": [{"name": t} for t in tags or []]}
            ),
            "password": self._stored("password", {"rich_text": self._text(password)}),
        }
        self.pages[page_id] = {
            "object": "page",
            "id": page_id,
            "parent": {
                "type": "data_source_id",
                "data_source_id": data_source_id,
                "database_id": DB_ID,
            },
            "properties": properties,
            "icon": None,
            "cover": None,
            "in_trash": False,
            "url": f"https://www.notion.so/{page_id.replace('-', '')}",
            "created_time": f"{date or '2026-11-01'}T00:00:00.000Z",
            "last_edited_time": "2026-12-01T00:00:00.000Z",
            "_order": self._counter,
            "_blocks": self._new_blocks(markdown),
            "_truncated": False,
            "_unknown": [],
        }
        return page_id

    def markdown_of(self, page_id: str) -> str:
        return "\n\n".join(block["text"] for block in self.pages[page_id]["_blocks"])

    def value_of(self, page_id: str, name: str) -> Any:
        """Plain value of a stored property, for assertions."""
        prop = self.pages[page_id]["properties"][name]
        value = prop[prop["type"]]
        if prop["type"] in ("title", "rich_text"):
            return "".join(item["plain_text"] for item in value)
        if prop["type"] in ("select", "status"):
            return value["name"] if value else None
        if prop["type"] == "multi_select":
            return [item["name"] for item in value]
        if prop["type"] == "date":
            return value["start"] if value else None
        return value

    def last_call(self, method: str, path_suffix: str) -> dict[str, Any]:
        for call in reversed(self.calls):
            if call["method"] == method and call["path"].endswith(path_suffix):
                return call
        raise AssertionError(f"no {method} call ending with {path_suffix}")

    def count_calls(self, method: str, path_suffix: str) -> int:
        return sum(
            1
            for call in self.calls
            if call["method"] == method and call["path"].endswith(path_suffix)
        )

    # -- storage helpers -------------------------------------------------
    @staticmethod
    def _text(content: str) -> list[dict[str, Any]]:
        if not content:
            return []
        return [{"type": "text", "text": {"content": content}}]

    def _stored(self, name: str, value: dict[str, Any]) -> dict[str, Any]:
        """Convert a request property value into the response shape."""
        kind = self.schema[name]["type"]
        raw = value[kind]
        if kind in ("title", "rich_text"):
            raw = [
                {
                    "type": "text",
                    "text": {"content": item["text"]["content"]},
                    "plain_text": item["text"]["content"],
                }
                for item in raw
            ]
        elif kind in ("select", "status") and raw is not None:
            raw = {"id": raw["name"], "name": raw["name"], "color": "default"}
        elif kind == "multi_select":
            raw = [{"id": i["name"], "name": i["name"], "color": "default"} for i in raw]
        elif kind == "date" and raw is not None:
            raw = {
                "start": raw["start"],
                "end": raw.get("end"),
                "time_zone": raw.get("time_zone"),
            }
        return {"id": self.schema[name]["id"], "type": kind, kind: raw}

    def _new_blocks(self, markdown: str) -> list[dict[str, Any]]:
        """Split Markdown into blocks at blank lines, as v2 does."""
        parts = [p for p in re.split(r"\n\s*\n", markdown.strip()) if p.strip()]
        return [{"id": self.new_id(), "text": part} for part in parts]

    # -- HTTP entry points -----------------------------------------------
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: Any = None,
        files: Any = None,
    ) -> FakeResponse:
        path = url.split("/v1", 1)[1]
        call = {
            "method": method,
            "path": path,
            "params": copy.deepcopy(params),
            "json": copy.deepcopy(json),
            "files": files,
            "headers": dict(headers or {}),
        }
        self.calls.append(call)
        scripted = self.scripted.get((method, path))
        if scripted:
            item = scripted.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        try:
            self._check_headers(headers or {})
            data = self._route(method, path, params or {}, json, files)
        except Reject as exc:
            return FakeResponse(
                exc.status,
                {
                    "object": "error",
                    "status": exc.status,
                    "code": exc.code,
                    "message": exc.message,
                },
            )
        return FakeResponse(200, data)

    async def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> FakeResponse:
        """Requests to the blog site (``/api/revalidate``)."""
        call = {"url": url, "headers": dict(headers or {}), "json": copy.deepcopy(json)}
        self.site_calls.append(call)
        if self.site_handler is None:
            raise AssertionError("unexpected request to the site")
        return self.site_handler(call)

    def _check_headers(self, headers: dict[str, str]) -> None:
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            raise Reject(401, "unauthorized", "API token is invalid.")
        # reference/versioning: the header is required on every request.
        if headers.get("Notion-Version") not in _VERSIONS:
            raise Reject(400, "missing_version", "Notion-Version header is invalid.")
        if "Content-Type" in headers:
            raise AssertionError("Content-Type must be left to the HTTP client")

    def _route(
        self, method: str, path: str, params: dict[str, Any], body: Any, files: Any
    ) -> Any:
        parts = [part for part in path.split("/") if part]
        if files is not None and not (
            len(parts) == 3 and parts[0] == "file_uploads" and parts[2] == "send"
        ):
            raise AssertionError("multipart body sent to a JSON endpoint")
        match (method, parts):
            case ("GET", ["databases", database_id]):
                return self._get_database(database_id)
            case ("GET", ["data_sources", source_id]):
                return self._get_data_source(source_id)
            case ("POST", ["data_sources", source_id, "query"]):
                return self._query(source_id, params, body)
            case ("POST", ["pages"]):
                return self._create_page(body)
            case ("GET", ["pages", page_id]):
                return self._public(self._page(page_id))
            case ("PATCH", ["pages", page_id]):
                return self._update_page(page_id, body)
            case ("GET", ["pages", page_id, "markdown"]):
                return self._get_markdown(page_id, params)
            case ("PATCH", ["pages", page_id, "markdown"]):
                return self._update_markdown(page_id, body)
            case ("GET", ["blocks", block_id, "children"]):
                return self._list_children(block_id, params)
            case ("PATCH", ["blocks", block_id, "children"]):
                return self._append_children(block_id, body)
            case ("POST", ["file_uploads"]):
                return self._create_upload(body)
            case ("POST", ["file_uploads", upload_id, "send"]):
                return self._send_upload(upload_id, body, files)
            case ("GET", ["users", "me"]):
                return {
                    "object": "user",
                    "type": "bot",
                    "bot": {
                        "workspace_limits": {
                            "max_file_upload_size_in_bytes": 5 * 1024 * 1024
                        }
                    },
                }
        raise Reject(400, "invalid_request_url", f"Invalid request URL: {method} {path}")

    # -- databases and data sources --------------------------------------
    def _get_database(self, database_id: str) -> dict[str, Any]:
        sources = self.databases.get(database_id)
        if sources is None:
            raise Reject(404, "object_not_found", "Could not find database.")
        # reference/database: a database lists data sources, not properties.
        return {"object": "database", "id": database_id, "data_sources": sources}

    def _get_data_source(self, source_id: str) -> dict[str, Any]:
        if source_id != DS_ID:
            raise Reject(404, "object_not_found", "Could not find data source.")
        return {
            "object": "data_source",
            "id": DS_ID,
            "title": [{"type": "text", "plain_text": "Blog"}],
            "parent": {"type": "database_id", "database_id": DB_ID},
            "properties": copy.deepcopy(self.schema),
        }

    def _property(self, name: Any) -> dict[str, Any]:
        """Look a schema property up by name or ID."""
        if isinstance(name, str):
            if name in self.schema:
                return self.schema[name]
            for definition in self.schema.values():
                if definition["id"] == name:
                    return definition
        raise _invalid(f"Could not find property with name or id: {name}")

    # -- query -------------------------------------------------------------
    def _query(
        self, source_id: str, params: dict[str, Any], body: Any
    ) -> dict[str, Any]:
        if source_id != DS_ID:
            raise Reject(404, "object_not_found", "Could not find data source.")
        # reference/query-a-data-source: body is additionalProperties:false and
        # has neither "in_trash" nor "archived" nor "filter_properties".
        _only_keys(
            body,
            {
                "filter",
                "sorts",
                "start_cursor",
                "page_size",
                "archive_status",
                "is_archived",
                "result_type",
            },
            "body",
        )
        size = body.get("page_size", 100)
        if not isinstance(size, int) or not 1 <= size <= 100:
            raise _invalid("body.page_size should be between 1 and 100")
        if body.get("result_type") not in (None, "page", "data_source"):
            raise _invalid("body.result_type is invalid")
        wanted = params.get("filter_properties")
        if wanted is not None:
            if not isinstance(wanted, list):
                raise _invalid("filter_properties should be a repeated parameter")
            # upgrade-guide-2026-12-01: unknown names are a validation_error.
            names = [self._property(name)["name"] for name in wanted]
        else:
            # upgrade-guide-2026-12-01: without it only the title is returned.
            names = [n for n, d in self.schema.items() if d["type"] == "title"]
        if "filter" in body:
            self._check_filter(body["filter"], depth=1)
        for sort in body.get("sorts") or []:
            self._check_sort(sort)

        rows = [
            page
            for page in self.pages.values()
            if not page["in_trash"]
            and page["parent"]["data_source_id"] == DS_ID
            and ("filter" not in body or self._matches(page, body["filter"]))
        ]
        rows.sort(key=lambda page: page["_order"])
        for sort in reversed(body.get("sorts") or []):
            reverse = sort["direction"] == "descending"
            if "timestamp" in sort:
                rows.sort(key=lambda page: page[sort["timestamp"]], reverse=reverse)
            else:
                name = self._property(sort["property"])["name"]
                rows.sort(
                    key=lambda page: str(self.value_of(page["id"], name) or ""),
                    reverse=reverse,
                )
        start = 0
        cursor = body.get("start_cursor")
        if cursor is not None:
            if not re.fullmatch(r"cursor-\d+", str(cursor)):
                raise _invalid("start_cursor is not a valid cursor")
            start = int(str(cursor).split("-")[1])
        chunk = rows[start : start + size]
        has_more = start + size < len(rows)
        return {
            "object": "list",
            "type": "page_or_data_source",
            "results": [self._public(page, names) for page in chunk],
            "has_more": has_more,
            "next_cursor": f"cursor-{start + size}" if has_more else None,
        }

    def _check_filter(self, flt: Any, depth: int) -> None:
        if not isinstance(flt, dict):
            raise _invalid("filter should be an object")
        for key in ("and", "or"):
            if key in flt:
                _only_keys(flt, {key}, "compound filter")
                # reference/filter-data-source-entries: two levels of nesting.
                if depth > 2:
                    raise _invalid("compound filters nest at most two levels deep")
                if not isinstance(flt[key], list) or len(flt[key]) > 100:
                    raise _invalid(f"filter.{key} should be an array of at most 100")
                for item in flt[key]:
                    self._check_filter(item, depth + 1)
                return
        if "timestamp" in flt:
            # The timestamp filter takes no property name.
            if "property" in flt:
                raise _invalid("timestamp filter does not take a property")
            _only_keys(flt, {"timestamp", flt["timestamp"]}, "timestamp filter")
            return
        definition = self._property(flt.get("property"))
        kind = definition["type"]
        # The condition key must match the property's real type.
        _only_keys(flt, {"property", kind, "type"}, "property filter")
        if kind not in flt:
            raise _invalid(
                f"filter for property {definition['name']} must use the {kind} key"
            )
        condition = flt[kind]
        # "A ... filter condition takes one operator."
        if not isinstance(condition, dict) or len(condition) != 1:
            raise _invalid("a filter condition takes exactly one operator")
        operator, value = next(iter(condition.items()))
        if operator not in _FILTER_OPERATORS.get(kind, set()):
            raise _invalid(f"{operator} is not a valid operator for {kind}")
        if operator in ("is_empty", "is_not_empty") and value is not True:
            raise _invalid(f"{operator} must be true")
        if kind == "status" and operator in ("equals", "does_not_equal"):
            # 2026-12-01: values must be option names.
            options = [o["name"] for o in definition["status"]["options"]]
            if value not in options:
                raise _invalid(f"{value} is not a status option; use group_equals")

    def _check_sort(self, sort: Any) -> None:
        if not isinstance(sort, dict) or sort.get("direction") not in (
            "ascending",
            "descending",
        ):
            raise _invalid("sort.direction should be ascending or descending")
        if "timestamp" in sort:
            _only_keys(sort, {"timestamp", "direction"}, "sort")
            if sort["timestamp"] not in ("created_time", "last_edited_time"):
                raise _invalid("sort.timestamp is invalid")
        else:
            _only_keys(sort, {"property", "direction"}, "sort")
            self._property(sort.get("property"))

    def _matches(self, page: dict[str, Any], flt: dict[str, Any]) -> bool:
        if "and" in flt:
            return all(self._matches(page, item) for item in flt["and"])
        if "or" in flt:
            return any(self._matches(page, item) for item in flt["or"])
        definition = self._property(flt["property"])
        kind = definition["type"]
        operator, expected = next(iter(flt[kind].items()))
        actual = self.value_of(page["id"], definition["name"])
        if kind == "multi_select":
            if operator == "contains":
                return expected in actual
            if operator == "does_not_contain":
                return expected not in actual
        text = "" if actual is None else str(actual)
        if operator == "equals":
            return text == expected
        if operator == "does_not_equal":
            return text != expected
        if operator == "contains":
            return str(expected).casefold() in text.casefold()
        if operator == "on_or_after":
            return bool(text) and text[:10] >= expected
        if operator == "on_or_before":
            return bool(text) and text[:10] <= expected
        if operator == "is_empty":
            return not actual
        if operator == "is_not_empty":
            return bool(actual)
        raise AssertionError(f"fake does not evaluate {operator}")

    # -- pages -------------------------------------------------------------
    def _page(self, page_id: str) -> dict[str, Any]:
        page = self.pages.get(page_id)
        if page is None:
            raise Reject(404, "object_not_found", "Could not find page.")
        return page

    @staticmethod
    def _public(page: dict[str, Any], names: list[str] | None = None) -> dict[str, Any]:
        data = {k: copy.deepcopy(v) for k, v in page.items() if not k.startswith("_")}
        if names is not None:
            data["properties"] = {
                name: value
                for name, value in data["properties"].items()
                if name in names
            }
        return data

    def _check_rich_text(self, items: Any, where: str) -> None:
        # reference/request-limits: 100 items, 2000 characters per text item.
        if not isinstance(items, list) or len(items) > 100:
            raise _invalid(f"{where} should be an array of at most 100 items")
        for item in items:
            _only_keys(item, {"type", "text", "annotations"}, where)
            _only_keys(item.get("text"), {"content", "link"}, f"{where}.text")
            content = item["text"].get("content")
            if not isinstance(content, str):
                raise _invalid(f"{where}.text.content should be a string")
            if len(content.encode("utf-16-le")) // 2 > 2000:
                raise _invalid(f"{where}.text.content should be ≤ 2000 characters")

    def _check_option(self, definition: dict[str, Any], value: Any) -> None:
        kind = definition["type"]
        _only_keys(value, {"id", "name", "color", "description"}, definition["name"])
        name = value.get("name")
        if not isinstance(name, str) or not name:
            raise _invalid(f"{definition['name']}.name should be a non-empty string")
        options = definition[kind]["options"]
        if any(option["name"] == name for option in options):
            return
        if kind == "status":
            # reference/page-property-values: a page write never creates a
            # status option.
            raise _invalid(f"Invalid status option. Status option {name} does not exist")
        # "Option names cannot contain commas."
        if "," in name:
            raise _invalid("Invalid select option, commas not allowed")
        options.append({"id": name, "name": name, "color": "default"})

    def _check_properties(self, properties: Any) -> dict[str, Any]:
        if not isinstance(properties, dict):
            raise _invalid("body.properties should be an object")
        stored: dict[str, Any] = {}
        for name, value in properties.items():
            definition = self._property(name)
            kind = definition["type"]
            # Each value object is additionalProperties:false and must use the
            # key of the property's type.
            _only_keys(value, {kind, "type"}, f"properties.{name}")
            if kind not in value:
                raise _invalid(f"{name} is expected to be {kind}")
            raw = value[kind]
            if kind in ("title", "rich_text"):
                self._check_rich_text(raw, f"properties.{name}")
            elif kind in ("select", "status"):
                if raw is not None:
                    self._check_option(definition, raw)
            elif kind == "multi_select":
                if not isinstance(raw, list) or len(raw) > 100:
                    raise _invalid(f"{name} should be an array of at most 100 options")
                for item in raw:
                    self._check_option(definition, item)
            elif kind == "date":
                if raw is not None:
                    _only_keys(raw, {"start", "end", "time_zone"}, f"properties.{name}")
                    start = raw.get("start")
                    if not isinstance(start, str) or not re.match(
                        r"^\d{4}-\d{2}-\d{2}", start
                    ):
                        raise _invalid(f"{name}.start should be an ISO 8601 date")
            elif kind == "url":
                # minLength 1: an empty string is rejected, null clears.
                if raw is not None and (not isinstance(raw, str) or not raw):
                    raise _invalid(f"{name} should be a non-empty string or null")
            else:
                raise _invalid(f"{name} of type {kind} cannot be written")
            stored[definition["name"]] = self._stored(definition["name"], {kind: raw})
        return stored

    def _check_icon(self, icon: Any) -> None:
        if icon is None:
            return
        kinds = {"emoji", "external", "file_upload", "custom_emoji", "icon"}
        present = kinds & set(icon)
        _only_keys(icon, {"type", *kinds}, "icon")
        if len(present) != 1 or icon.get("type", next(iter(present))) not in present:
            raise _invalid("icon is not a valid icon object")
        if "emoji" in icon and (not isinstance(icon["emoji"], str) or len(icon["emoji"]) > 8):
            raise _invalid("icon.emoji should be an emoji")
        self._check_upload_ref(icon)

    def _check_cover(self, cover: Any) -> None:
        if cover is None:
            return
        # Covers accept only external URLs and file uploads.
        _only_keys(cover, {"type", "external", "file_upload"}, "cover")
        present = {"external", "file_upload"} & set(cover)
        if len(present) != 1:
            raise _invalid("cover is not a valid cover object")
        if "external" in cover and not str(cover["external"].get("url", "")).startswith(
            "http"
        ):
            raise _invalid("cover.external.url should be a URL")
        self._check_upload_ref(cover)

    def _check_upload_ref(self, obj: dict[str, Any]) -> None:
        if "file_upload" not in obj:
            return
        _only_keys(obj["file_upload"], {"id"}, "file_upload")
        upload = self.uploads.get(obj["file_upload"].get("id"))
        # The upload must have status "uploaded" before it can be attached.
        if upload is None or upload["status"] != "uploaded":
            raise _invalid("file_upload must reference an uploaded file")

    def _create_page(self, body: Any) -> dict[str, Any]:
        # reference/post-page: additionalProperties:false.
        _only_keys(
            body,
            {
                "parent",
                "properties",
                "icon",
                "cover",
                "content",
                "children",
                "markdown",
                "allow_async",
                "markdown_version",
                "template",
                "position",
                "notifications",
            },
            "body",
        )
        parent = body.get("parent")
        _only_keys(parent, {"data_source_id", "type"}, "body.parent")
        if parent.get("data_source_id") != DS_ID:
            raise Reject(404, "object_not_found", "Could not find data source.")
        if "position" in body:
            # "position" is rejected for pages whose parent is a data source.
            raise _invalid("position is not supported for pages in a data source")
        if "markdown" in body and ("children" in body or "content" in body):
            raise _invalid("markdown is mutually exclusive with children/content")
        if "markdown_version" in body:
            if "markdown" not in body:
                raise _invalid("markdown_version requires markdown")
            if body["markdown_version"] != "v2":
                raise _invalid("markdown_version v1 is not supported on 2026-12-01")
        self._check_icon(body.get("icon"))
        self._check_cover(body.get("cover"))
        stored = self._check_properties(body.get("properties") or {})
        title = ""
        for name, value in stored.items():
            if value["type"] == "title":
                title = "".join(item["plain_text"] for item in value["title"])
        page_id = self.add_page(title, type="", status="", date="")
        page = self.pages[page_id]
        page["properties"].update(stored)
        page["icon"] = self._stored_file(body.get("icon"))
        page["cover"] = self._stored_file(body.get("cover"))
        page["_blocks"] = self._new_blocks(body.get("markdown") or "")
        return self._public(page)

    @staticmethod
    def _stored_file(obj: Any) -> Any:
        """Reads return an attached upload as type "file", never "file_upload"."""
        if isinstance(obj, dict) and "file_upload" in obj:
            return {"type": "file", "file": {"url": "https://files.example/x"}}
        if isinstance(obj, dict) and "type" not in obj:
            return {"type": next(iter(obj)), **obj}
        return copy.deepcopy(obj)

    def _update_page(self, page_id: str, body: Any) -> dict[str, Any]:
        page = self._page(page_id)
        # reference/patch-page: no "archived" (rejected since 2026-03-11), no
        # "parent", no "markdown", no "children".
        _only_keys(
            body,
            {
                "properties",
                "icon",
                "cover",
                "is_locked",
                "template",
                "erase_content",
                "notifications",
                "in_trash",
                "is_archived",
            },
            "body",
        )
        if "in_trash" in body and not isinstance(body["in_trash"], bool):
            raise _invalid("body.in_trash should be a boolean")
        self._check_icon(body.get("icon"))
        self._check_cover(body.get("cover"))
        if "properties" in body:
            page["properties"].update(self._check_properties(body["properties"]))
        if "icon" in body:
            page["icon"] = self._stored_file(body["icon"])
        if "cover" in body:
            page["cover"] = self._stored_file(body["cover"])
        if "in_trash" in body:
            page["in_trash"] = body["in_trash"]
        page["last_edited_time"] = "2026-12-06T00:00:00.000Z"
        return self._public(page)

    # -- markdown ----------------------------------------------------------
    def _markdown_response(self, page: dict[str, Any]) -> dict[str, Any]:
        return {
            "object": "page_markdown",
            "id": page["id"],
            "markdown": self.markdown_of(page["id"]),
            "truncated": page["_truncated"],
            "unknown_block_ids": list(page["_unknown"]),
        }

    def _get_markdown(self, page_id: str, params: dict[str, Any]) -> dict[str, Any]:
        page = self._page(page_id)
        extra = set(params) - {"markdown_version", "include_transcript"}
        if extra:
            raise _invalid(f"unexpected query parameters: {sorted(extra)}")
        # 2026-12-01: v2 is the default and v1 is a validation_error.
        if params.get("markdown_version", "v2") != "v2":
            raise _invalid("markdown_version v1 is not supported on 2026-12-01")
        return self._markdown_response(page)

    def _anchor_index(self, page: dict[str, Any], anchor: Any) -> int:
        """Index of the block an anchor names, per update-page-markdown."""
        if not isinstance(anchor, str) or not anchor:
            raise _invalid("position.anchor should be a non-empty string")
        blocks = page["_blocks"]
        starts = [i for i, block in enumerate(blocks) if block["text"].startswith(anchor)]
        occurrences = self.markdown_of(page["id"]).count(anchor)
        if occurrences == 0:
            raise _invalid(f'The anchor "{anchor}" was not found on the page.')
        if occurrences > 1:
            raise _invalid(f'The anchor "{anchor}" matches more than one place.')
        if not starts:
            raise _invalid(f'The anchor "{anchor}" does not start at a block start.')
        return starts[0]

    def _update_markdown(self, page_id: str, body: Any) -> dict[str, Any]:
        page = self._page(page_id)
        if not isinstance(body, dict):
            raise _invalid("body should be an object")
        if body.get("markdown_version", "v2") != "v2":
            raise _invalid("markdown_version v1 is not supported on 2026-12-01")
        kind = body.get("type")
        if kind == "replace_content_range":
            # upgrade-guide-2026-12-01: rejected, the page is left unchanged.
            raise _invalid("replace_content_range is not supported; use update_content")
        if kind not in ("insert_content", "update_content", "replace_content"):
            raise _invalid("body.type is invalid")
        _only_keys(body, {"type", kind, "markdown_version", "allow_async"}, "body")
        command = body.get(kind)
        warnings: list[dict[str, str]] = []
        if kind == "insert_content":
            _only_keys(command, {"content", "position", "after"}, kind)
            if not isinstance(command.get("content"), str):
                raise _invalid("insert_content.content is required")
            if "after" in command and "position" in command:
                raise _invalid("after cannot be combined with position")
            if "after" in command:
                raise AssertionError("deprecated insert_content.after was used")
            new_blocks = self._new_blocks(command["content"])
            position = command.get("position", {"type": "end"})
            where = position.get("type") if isinstance(position, dict) else None
            if where == "end":
                _only_keys(position, {"type"}, "position")
                page["_blocks"].extend(new_blocks)
            elif where == "start":
                _only_keys(position, {"type"}, "position")
                page["_blocks"][:0] = new_blocks
            elif where in ("after_content", "before_content"):
                _only_keys(position, {"type", "anchor"}, "position")
                # Anchored positions require markdown_version "v2".
                if body.get("markdown_version") != "v2":
                    raise _invalid("anchored positions require markdown_version v2")
                index = self._anchor_index(page, position.get("anchor"))
                if where == "after_content":
                    index += 1
                page["_blocks"][index:index] = new_blocks
            else:
                raise _invalid("insert_content.position.type is invalid")
        elif kind == "update_content":
            _only_keys(command, {"content_updates", "allow_deleting_content"}, kind)
            updates = command.get("content_updates")
            if not isinstance(updates, list) or not 1 <= len(updates) <= 100:
                raise _invalid("content_updates should hold 1 to 100 items")
            markdown = self.markdown_of(page_id)
            applied = 0
            for update in updates:
                _only_keys(update, {"old_str", "new_str", "replace_all_matches"}, "update")
                old, new = update.get("old_str"), update.get("new_str")
                if not isinstance(old, str) or not old:
                    raise _invalid("old_str should be a non-empty string")
                if not isinstance(new, str):
                    raise _invalid("new_str is required")
                count = markdown.count(old)
                if count == 0:
                    warnings.append({"code": "no_match", "message": f"No match: {old}"})
                    continue
                if count > 1 and not update.get("replace_all_matches"):
                    raise _invalid(
                        f'old_str "{old}" matches {count} locations; set '
                        "replace_all_matches"
                    )
                markdown = markdown.replace(old, new)
                applied += 1
            if applied == 0:
                raise _invalid("No content update matched the page content.")
            page["_blocks"] = self._new_blocks(markdown)
        else:
            _only_keys(command, {"new_str", "allow_deleting_content"}, kind)
            if not isinstance(command.get("new_str"), str):
                raise _invalid("replace_content.new_str is required")
            page["_blocks"] = self._new_blocks(command["new_str"])
        response = self._markdown_response(page)
        if warnings:
            response["warnings"] = warnings
        return response

    # -- blocks ------------------------------------------------------------
    def _list_children(self, block_id: str, params: dict[str, Any]) -> dict[str, Any]:
        page = self._page(block_id)
        extra = set(params) - {"page_size", "start_cursor"}
        if extra:
            raise _invalid(f"unexpected query parameters: {sorted(extra)}")
        results = [
            {
                "object": "block",
                "id": block["id"],
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "plain_text": block["text"]}]
                },
            }
            for block in page["_blocks"]
        ]
        return {"object": "list", "results": results, "has_more": False, "next_cursor": None}

    def _append_children(self, block_id: str, body: Any) -> dict[str, Any]:
        page = self._page(block_id)
        # reference/patch-block-children: the flat "after" parameter is gone
        # since 2026-03-11; "position" uses start / end / after_block.
        _only_keys(body, {"children", "position", "notifications"}, "body")
        children = body.get("children")
        if not isinstance(children, list) or not 1 <= len(children) <= 100:
            raise _invalid("body.children should hold 1 to 100 blocks")
        index = len(page["_blocks"])
        position = body.get("position")
        if position is not None:
            where = position.get("type")
            if where == "after_block":
                _only_keys(position, {"type", "after_block"}, "position")
                _only_keys(position.get("after_block"), {"id"}, "position.after_block")
                ids = [block["id"] for block in page["_blocks"]]
                if position["after_block"].get("id") not in ids:
                    raise _invalid("position.after_block.id is not a child of the block")
                index = ids.index(position["after_block"]["id"]) + 1
            elif where == "start":
                _only_keys(position, {"type"}, "position")
                index = 0
            elif where == "end":
                _only_keys(position, {"type"}, "position")
            else:
                raise _invalid("position.type should be after_block, start or end")
        new_blocks = []
        for child in children:
            _only_keys(child, {"object", "type", "image"}, "child")
            image = child.get("image")
            _only_keys(image, {"type", "file_upload", "external", "caption"}, "image")
            self._check_upload_ref(image)
            if "caption" in image:
                self._check_rich_text(image["caption"], "image.caption")
            caption = "".join(i["text"]["content"] for i in image.get("caption", []))
            new_blocks.append({"id": self.new_id(), "text": f"![{caption}](notion-file)"})
        page["_blocks"][index:index] = new_blocks
        return {"object": "list", "results": [{"id": b["id"]} for b in new_blocks]}

    # -- file uploads ------------------------------------------------------
    def _create_upload(self, body: Any) -> dict[str, Any]:
        _only_keys(
            body or {},
            {"mode", "filename", "content_type", "number_of_parts", "external_url"},
            "body",
        )
        mode = (body or {}).get("mode", "single_part")
        if mode not in ("single_part", "multi_part", "external_url"):
            raise _invalid("body.mode is invalid")
        if mode != "single_part" and not (body or {}).get("filename"):
            raise _invalid("filename is required for this mode")
        upload_id = self.new_id()
        self.uploads[upload_id] = {"status": "pending", **(body or {})}
        return {"object": "file_upload", "id": upload_id, "status": "pending"}

    def _send_upload(self, upload_id: str, body: Any, files: Any) -> dict[str, Any]:
        upload = self.uploads.get(upload_id)
        if upload is None:
            raise Reject(404, "object_not_found", "Could not find file upload.")
        # reference/upload-file: multipart/form-data with a "file" field.
        if body is not None or not isinstance(files, dict) or "file" not in files:
            raise _invalid("send expects multipart/form-data with a file field")
        if upload["status"] != "pending":
            raise _invalid("file upload is not pending")
        filename, data, content_type = files["file"]
        if len(data) > 20 * 1024 * 1024:
            raise _invalid("file is larger than 20 MB")
        upload.update(status="uploaded", data=data, sent_type=content_type)
        return {"object": "file_upload", "id": upload_id, "status": "uploaded"}
