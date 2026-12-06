"""Behaviour tests for the plugin, run against the fake Notion in ``fakes``.

Run from the plugin directory (needs only the Python standard library):

    python -m unittest discover -s tests -t .
"""

import inspect
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

from . import fakes
from .fakes import (
    DB_ID,
    DS_ID,
    OTHER_DS_ID,
    PNG_BYTES,
    TOKEN,
    FakeEvent,
    FakeImage,
    FakeNotion,
    FakeReply,
    FakeRequest,
    FakeResponse,
    default_schema,
)

main = fakes.load_plugin_module()
client_mod = fakes.load("notion_blog.client")
schema_mod = fakes.load("notion_blog.schema")
site_mod = fakes.load("notion_blog.site")
media_mod = fakes.load("notion_blog.media")
errors_mod = fakes.load("notion_blog.errors")
httpx = sys.modules["httpx"]

# Upper bounds, in UTF-8 bytes, for the serialized LLM tool definitions.
TOOL_BYTES_TOTAL = 8000
TOOL_BYTES_EACH = 1500


def make_plugin(notion: FakeNotion | None = None, **config):
    """Build a plugin wired to a fake Notion, without touching the network."""
    settings = {"notion_token": TOKEN, "database_id": DB_ID}
    settings.update(config)
    plugin = main.NotionBlogPlugin(context=object(), config=settings)
    fake = notion or FakeNotion()
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    plugin._http = fake
    plugin.notion = client_mod.NotionClient(
        TOKEN,
        http=fake,
        limiter=client_mod.RateLimiter(0),
        sleep=record_sleep,
    )
    plugin.sleeps = sleeps
    return plugin, fake


class PluginCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.plugin, self.notion = make_plugin()
        self.event = FakeEvent()


class OverviewTests(PluginCase):
    async def test_reports_options_counts_and_columns(self) -> None:
        self.notion.add_page("A", slug="a")
        self.notion.add_page("B", slug="b", status="Draft")
        self.notion.add_page("导航", type="Menu", slug="/archive")
        text = await self.plugin.notion_blog_overview(self.event)
        self.assertIn("现有分类：技术、随笔", text)
        self.assertIn("现有标签：Python、Notion", text)
        self.assertIn("共 3 行", text)
        self.assertIn("- Post: Draft 1，Published 1", text)
        self.assertIn("- Menu: Published 1", text)
        self.assertNotIn("需要注意的问题", text)

    async def test_flags_native_status_column(self) -> None:
        plugin, _ = make_plugin(FakeNotion(default_schema("status")))
        text = await plugin.notion_blog_overview(self.event)
        self.assertIn("需要注意的问题", text)
        self.assertIn("原生的 Status 类型", text)

    async def test_reports_missing_and_renamed_columns(self) -> None:
        schema = default_schema()
        schema["Name"] = {**schema.pop("title"), "name": "Name"}
        del schema["summary"]
        plugin, _ = make_plugin(FakeNotion(schema))
        text = await plugin.notion_blog_overview(self.event)
        self.assertIn("插件改用标题列「Name」", text)
        self.assertIn("没有「summary」列", text)


class DataSourceDiscoveryTests(PluginCase):
    async def test_several_data_sources_need_an_explicit_choice(self) -> None:
        self.notion.databases[DB_ID].append({"id": OTHER_DS_ID, "name": "Other"})
        text = await self.plugin.notion_blog_list(self.event)
        self.assertIn("多个数据源", text)
        self.assertIn(OTHER_DS_ID, text)

    async def test_data_source_id_pasted_as_database_id(self) -> None:
        plugin, notion = make_plugin(database_id=DS_ID)
        notion.add_page("A", slug="a")
        text = await plugin.notion_blog_list(self.event)
        self.assertIn("《A》", text)

    async def test_database_url_is_accepted(self) -> None:
        url = f"https://www.notion.so/me/Blog-{DB_ID.replace('-', '')}?v=" + "f" * 32
        plugin, notion = make_plugin(database_id=url)
        notion.add_page("A", slug="a")
        self.assertIn("《A》", await plugin.notion_blog_list(self.event))

    async def test_missing_configuration_is_explained(self) -> None:
        plugin, _ = make_plugin(database_id="")
        self.assertIn("database_id", await plugin.notion_blog_list(self.event))
        plugin, _ = make_plugin(notion_token="")
        plugin.notion = client_mod.NotionClient("", http=self.notion)
        self.assertIn("notion_token", await plugin.notion_blog_list(self.event))


class ListTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        add = self.notion.add_page
        self.first = add(
            "Notion API 入门", slug="notion-api", tags=["Notion"], date="2026-10-01"
        )
        self.second = add(
            "Python 技巧",
            slug="python-tips",
            status="Draft",
            category="技术",
            tags=["Python"],
            date="2026-11-15",
        )
        add("关于", type="Page", slug="about", date="2026-01-01")
        add("菜单", type="Menu", slug="/archive")
        add("站点配置", type="Config", slug="config")

    async def test_default_lists_posts_and_pages_with_their_properties(self) -> None:
        text = await self.plugin.notion_blog_list(self.event)
        self.assertIn("找到 3 篇", text)
        self.assertNotIn("菜单", text)
        self.assertNotIn("站点配置", text)
        # Status and slug only come back because filter_properties was sent.
        self.assertIn("《Python 技巧》 | Post | Draft | 2026-11-15", text)
        self.assertIn("slug notion-api", text)
        # Newest date first.
        self.assertLess(text.index("Python 技巧"), text.index("Notion API 入门"))
        query = self.notion.last_call("POST", "/query")
        self.assertIn("status", query["params"]["filter_properties"])
        self.assertNotIn("filter_properties", query["json"])

    async def test_all_types(self) -> None:
        text = await self.plugin.notion_blog_list(self.event, post_type="all")
        self.assertIn("找到 5 篇", text)

    async def test_filters_combine(self) -> None:
        text = await self.plugin.notion_blog_list(
            self.event, keyword="python", status="draft", tag="python"
        )
        self.assertIn("找到 1 篇", text)
        self.assertIn("Python 技巧", text)

    async def test_date_range(self) -> None:
        text = await self.plugin.notion_blog_list(
            self.event, date_from="2026-09-01", date_to="2026-10-31"
        )
        self.assertIn("找到 1 篇", text)
        self.assertIn("Notion API 入门", text)

    async def test_unknown_option_lists_the_real_ones(self) -> None:
        text = await self.plugin.notion_blog_list(self.event, status="Publish")
        self.assertIn("Published、Invisible、Draft", text)
        self.assertEqual(self.notion.count_calls("POST", "/query"), 0)

    async def test_pagination_cursor(self) -> None:
        text = await self.plugin.notion_blog_list(self.event, limit=2)
        self.assertIn("找到 2 篇", text)
        cursor = text.rsplit("cursor=", 1)[1].strip()
        text = await self.plugin.notion_blog_list(self.event, limit=2, cursor=cursor)
        self.assertIn("找到 1 篇", text)
        self.assertIn("关于", text)

    async def test_sort_by_title_and_bad_date(self) -> None:
        text = await self.plugin.notion_blog_list(self.event, sort_by="title:asc")
        self.assertLess(text.index("Notion API 入门"), text.index("Python 技巧"))
        text = await self.plugin.notion_blog_list(self.event, sort_by="title")
        self.assertLess(text.index("Python 技巧"), text.index("Notion API 入门"))
        text = await self.plugin.notion_blog_list(self.event, sort_by="date:asc")
        self.assertLess(text.index("关于"), text.index("Python 技巧"))
        text = await self.plugin.notion_blog_list(self.event, date_from="上周")
        self.assertIn("YYYY-MM-DD", text)


class ReadTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.notion.add_page(
            "Notion API 入门",
            slug="notion-api",
            markdown="## 开始\n\n第一段\n\n## 结束\n\n最后一段",
            password="hunter2",
        )
        self.notion.add_page("Notion 进阶", slug="notion-advanced")

    async def test_read_by_slug_title_id_and_url(self) -> None:
        for ref in (
            "notion-api",
            "/notion-api/",
            "Notion API 入门",
            "API 入门",
            self.page,
            self.page.replace("-", ""),
            f"https://www.notion.so/Notion-API-{self.page.replace('-', '')}?pvs=4",
            "https://blog.example.com/article/notion-api",
        ):
            text = await self.plugin.notion_blog_read(self.event, post=ref)
            self.assertIn("《Notion API 入门》", text, ref)
            self.assertIn("## 开始", text, ref)

    async def test_password_is_never_shown(self) -> None:
        text = await self.plugin.notion_blog_read(self.event, post="notion-api")
        self.assertIn("密码保护: 是", text)
        self.assertNotIn("hunter2", text)

    async def test_ambiguous_reference_lists_candidates(self) -> None:
        text = await self.plugin.notion_blog_read(self.event, post="Notion")
        self.assertIn("有 2 篇文章匹配", text)
        self.assertIn("notion-advanced", text)

    async def test_not_found(self) -> None:
        text = await self.plugin.notion_blog_read(self.event, post="不存在")
        self.assertIn("没有找到", text)

    async def test_long_body_is_paged_not_cut_silently(self) -> None:
        body = "\n\n".join(f"第 {index} 段" + "字" * 80 for index in range(40))
        page = self.notion.add_page("长文", slug="long", markdown=body)
        text = await self.plugin.notion_blog_read(self.event, post=page, max_chars=500)
        self.assertIn(f"共 {len(body)} 字符", text)
        offset = int(text.rsplit("offset=", 1)[1].rstrip("。"))
        self.assertLess(offset, len(body))
        rest = await self.plugin.notion_blog_read(
            self.event, post=page, offset=offset, max_chars=50000
        )
        self.assertIn("第 39 段", rest)
        self.assertNotIn("offset=", rest)

    async def test_page_outside_the_blog_is_refused(self) -> None:
        other = self.notion.add_page("私人笔记", data_source_id=OTHER_DS_ID)
        text = await self.plugin.notion_blog_read(self.event, post=other)
        self.assertIn("不属于博客数据库", text)

    async def test_unknown_blocks_are_reported(self) -> None:
        self.notion.pages[self.page]["_unknown"] = ["x"]
        text = await self.plugin.notion_blog_read(self.event, post=self.page)
        self.assertIn("整篇重写会丢掉它们", text)

    async def test_offset_past_the_end(self) -> None:
        text = await self.plugin.notion_blog_read(self.event, post=self.page, offset=999)
        self.assertIn("已经超出正文末尾", text)
        self.assertNotIn("## 开始", text)

    async def test_exact_slug_wins_over_many_partial_title_matches(self) -> None:
        for index in range(30):
            self.notion.add_page(f"guide 第 {index} 篇", slug=f"g-{index}")
        target = self.notion.add_page("别的文章", slug="guide")
        text = await self.plugin.notion_blog_read(self.event, post="guide")
        self.assertIn(f"page_id: {target}", text)
        text = await self.plugin.notion_blog_read(self.event, post="guide 第")
        self.assertIn("至少有 20 篇文章匹配", text)

    async def test_site_link_of_a_post_without_slug(self) -> None:
        page = self.notion.add_page("无 slug", slug="")
        link = f"https://blog.example.com/article/{page}"
        text = await self.plugin.notion_blog_read(self.event, post=link)
        self.assertIn("《无 slug》", text)


class CreateTests(PluginCase):
    async def test_creates_a_hidden_post_in_one_valid_request(self) -> None:
        text = await self.plugin.notion_blog_create(
            self.event,
            title="你好，世界",
            content="# 你好，世界\n\n正文第一段\n\n## 小节\n\n第二段",
            summary="第一篇",
            slug="/hello-world/",
            category="技术",
            tags=["python", "新标签"],
        )
        self.assertIn("已创建文章", text)
        page_id = next(iter(self.notion.pages))
        value = lambda name: self.notion.value_of(page_id, name)  # noqa: E731
        self.assertEqual(value("title"), "你好，世界")
        self.assertEqual(value("status"), "Invisible")
        self.assertEqual(value("type"), "Post")
        self.assertEqual(value("slug"), "hello-world")
        self.assertEqual(value("category"), "技术")
        # "python" reuses the existing option "Python".
        self.assertEqual(value("tags"), ["Python", "新标签"])
        self.assertEqual(value("date"), self.plugin._today().isoformat())
        self.assertIn("新建了标签选项「新标签」", text)
        # The duplicate H1 is dropped, the rest of the body is kept.
        self.assertEqual(
            self.notion.markdown_of(page_id), "正文第一段\n\n## 小节\n\n第二段"
        )

        body = self.notion.last_call("POST", "/pages")["json"]
        self.assertEqual(body["parent"], {"data_source_id": DS_ID})
        self.assertEqual(body["markdown_version"], "v2")
        self.assertNotIn("position", body)
        self.assertNotIn("children", body)
        self.assertEqual(self.notion.count_calls("POST", "/pages"), 1)

    async def test_empty_body_sends_no_markdown_fields(self) -> None:
        await self.plugin.notion_blog_create(self.event, title="空文章", slug="empty")
        body = self.notion.last_call("POST", "/pages")["json"]
        self.assertNotIn("markdown", body)
        self.assertNotIn("markdown_version", body)

    async def test_publish_with_a_future_date(self) -> None:
        text = await self.plugin.notion_blog_create(
            self.event,
            title="发布",
            slug="go-live",
            status="published",
            date="2099/01/02",
        )
        page = next(iter(self.notion.pages.values()))
        self.assertEqual(self.notion.value_of(page["id"], "status"), "Published")
        self.assertEqual(self.notion.value_of(page["id"], "date"), "2099-01-02")
        self.assertIn("定时发布", text)

    async def test_password_is_stored_by_the_request_that_creates_the_post(self) -> None:
        text = await self.plugin.notion_blog_create(
            self.event, title="加密", slug="secret", status="Published", password="pw"
        )
        body = self.notion.last_call("POST", "/pages")["json"]
        self.assertEqual(
            body["properties"]["password"]["rich_text"][0]["text"]["content"], "pw"
        )
        page_id = next(iter(self.notion.pages))
        self.assertEqual(self.notion.value_of(page_id, "password"), "pw")
        self.assertEqual(self.notion.count_calls("PATCH", f"/pages/{page_id}"), 0)
        self.assertIn("密码保护: 是", text)
        self.assertNotIn("pw", text)

    async def test_icon_and_cover_are_set_after_creation(self) -> None:
        await self.plugin.notion_blog_create(self.event, title="新文章", slug="new")
        page = next(iter(self.notion.pages.values()))
        await self.plugin.notion_blog_update(
            self.event,
            post=page["id"],
            icon="🚀",
            cover="https://example.com/c.png",
        )
        self.assertEqual(page["icon"]["emoji"], "🚀")
        self.assertEqual(page["cover"]["external"]["url"], "https://example.com/c.png")

    async def test_standalone_page_is_created_by_one_request(self) -> None:
        text = await self.plugin.notion_blog_create(
            self.event, title="关于", slug="about", post_type="page", status="Published"
        )
        self.assertIn("已创建页面", text)
        page_id = next(iter(self.notion.pages))
        self.assertEqual(self.notion.value_of(page_id, "type"), "Page")
        self.assertEqual(self.notion.value_of(page_id, "status"), "Published")
        self.assertEqual(self.notion.count_calls("POST", "/pages"), 1)
        self.assertEqual(self.notion.count_calls("PATCH", f"/pages/{page_id}"), 0)

    async def test_type_can_be_changed_afterwards(self) -> None:
        await self.plugin.notion_blog_create(self.event, title="关于", slug="about")
        page_id = next(iter(self.notion.pages))
        self.assertEqual(self.notion.value_of(page_id, "type"), "Post")
        text = await self.plugin.notion_blog_update(
            self.event, post=page_id, post_type="page"
        )
        self.assertEqual(self.notion.value_of(page_id, "type"), "Page")
        self.assertIn("类型: Post → Page", text)

    async def test_default_type_from_the_plugin_configuration(self) -> None:
        plugin, notion = make_plugin(default_type="Page")
        text = await plugin.notion_blog_create(self.event, title="关于")
        self.assertIn("必须有 slug", text)
        text = await plugin.notion_blog_create(self.event, title="关于", slug="about")
        self.assertIn("已创建页面", text)
        plugin, notion = make_plugin(default_type="Menu")
        text = await plugin.notion_blog_create(self.event, title="导航", slug="nav")
        self.assertIn("不创建 Menu", text)
        self.assertEqual(notion.count_calls("POST", "/pages"), 0)

    async def test_tags_given_as_one_string(self) -> None:
        await self.plugin.notion_blog_create(
            self.event, title="T", slug="t", tags="Python，Notion, #新"
        )
        page_id = next(iter(self.notion.pages))
        self.assertEqual(self.notion.value_of(page_id, "tags"), ["Python", "Notion", "新"])

    async def test_rejections_happen_before_any_write(self) -> None:
        self.notion.add_page("已有", slug="taken")
        cases = [
            (dict(title=""), "需要标题"),
            (dict(title="A", slug="taken"), "已经被《已有》使用"),
            (dict(title="A", slug="a", status="Publish"), "Published、Invisible、Draft"),
            (dict(title="A", slug="a", post_type="Menu"), "不创建 Menu"),
            (dict(title="A", post_type="Page"), "必须有 slug"),
            (dict(title="A", slug="https://x.com/a"), "不能是链接"),
            (dict(title="A", slug="a b"), "不能包含空格"),
            (dict(title="A", slug="a", date="明天"), "YYYY-MM-DD"),
            (dict(title="A", slug="a", category="a,b"), "英文逗号"),
        ]
        for arguments, expected in cases:
            text = await self.plugin.notion_blog_create(self.event, **arguments)
            self.assertIn(expected, text, arguments)
        self.assertEqual(self.notion.count_calls("POST", "/pages"), 0)

    async def test_missing_slug_is_allowed_for_posts_with_a_note(self) -> None:
        text = await self.plugin.notion_blog_create(self.event, title="无 slug")
        self.assertIn("已创建文章", text)
        self.assertIn("没有设置 slug", text)

    async def test_slug_conflicts_follow_the_site_urls(self) -> None:
        self.notion.add_page("关于", type="Page", slug="about")
        self.notion.add_page("菜单", type="Menu", slug="guide")
        # /article/about and /about are different URLs.
        text = await self.plugin.notion_blog_create(self.event, title="A", slug="about")
        self.assertIn("已创建文章", text)
        # Menu rows have no page of their own.
        text = await self.plugin.notion_blog_create(self.event, title="B", slug="guide")
        self.assertIn("已创建文章", text)
        # Without a prefix, posts and pages share one namespace.
        plugin, _ = make_plugin(self.notion, post_url_prefix="")
        text = await plugin.notion_blog_create(self.event, title="D", slug="about")
        self.assertIn("已经被《关于》使用", text)
        self.assertIn("两者的网址会相同", text)
        # A page cannot take the URL of another page either.
        pages, _ = make_plugin(self.notion, default_type="Page")
        text = await pages.notion_blog_create(self.event, title="C", slug="about")
        self.assertIn("已经被《关于》使用", text)

    async def test_future_date_note_only_for_published_posts(self) -> None:
        text = await self.plugin.notion_blog_create(
            self.event, title="A", slug="a", date="2099-01-01"
        )
        self.assertNotIn("定时发布", text)

    async def test_notion_validation_message_reaches_the_model(self) -> None:
        page = self.notion.add_page("A", slug="a")
        text = await self.plugin.notion_blog_update(
            self.event, post=page, icon="not-an-emoji"
        )
        self.assertIn("Notion 拒绝了这次请求", text)
        self.assertIn("icon.emoji should be an emoji", text)

    async def test_failed_write_is_not_retried_and_is_marked_uncertain(self) -> None:
        self.notion.scripted[("POST", "/pages")] = [
            FakeResponse(500, {"object": "error", "status": 500,
                               "code": "internal_server_error", "message": "boom"})
        ]
        text = await self.plugin.notion_blog_create(self.event, title="A", slug="a")
        self.assertIn("不要直接重试", text)
        self.assertEqual(self.notion.count_calls("POST", "/pages"), 1)

    async def test_timeout_on_create_is_not_retried(self) -> None:
        self.notion.scripted[("POST", "/pages")] = [httpx.ReadTimeout("slow")]
        text = await self.plugin.notion_blog_create(self.event, title="A", slug="a")
        self.assertIn("请求超时", text)
        self.assertIn("不要直接重试", text)
        self.assertEqual(self.notion.count_calls("POST", "/pages"), 1)

    async def test_committed_page_behind_a_503_counts_as_created(self) -> None:
        page_id = self.notion.add_page("A", slug="a", status="Invisible")
        self.notion.scripted[("POST", "/pages")] = [
            FakeResponse(503, {"object": "error", "status": 503,
                               "code": "service_unavailable", "message": "late",
                               "additional_data": {"committed_resource_id": page_id}})
        ]
        text = await self.plugin.notion_blog_create(self.event, title="A", slug="a2")
        self.assertIn("已创建文章", text)
        self.assertIn(page_id, text)


class UpdateTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.notion.add_page(
            "草稿",
            slug="draft-post",
            status="Invisible",
            summary="旧摘要",
            category="随笔",
            tags=["Python", "Notion"],
        )

    def value(self, name: str):
        return self.notion.value_of(self.page, name)

    async def test_publish(self) -> None:
        text = await self.plugin.notion_blog_update(
            self.event, post="draft-post", status="Published"
        )
        self.assertEqual(self.value("status"), "Published")
        self.assertIn("状态: Invisible → Published", text)
        self.assertIn("出现在站点列表里", text)
        body = self.notion.last_call("PATCH", f"/pages/{self.page}")["json"]
        self.assertEqual(set(body), {"properties"})
        self.assertEqual(set(body["properties"]), {"status"})

    async def test_tag_operations(self) -> None:
        await self.plugin.notion_blog_update(
            self.event, post=self.page, add_tags=["新"], remove_tags=["python"]
        )
        self.assertEqual(self.value("tags"), ["Notion", "新"])
        await self.plugin.notion_blog_update(self.event, post=self.page, tags=["Python"])
        self.assertEqual(self.value("tags"), ["Python"])
        await self.plugin.notion_blog_update(
            self.event, post=self.page, remove_tags=["Python"]
        )
        self.assertEqual(self.value("tags"), [])

    async def test_clear_fields(self) -> None:
        self.notion.pages[self.page]["cover"] = {
            "type": "external",
            "external": {"url": "https://example.com/old.png"},
        }
        text = await self.plugin.notion_blog_update(
            self.event, post=self.page, clear=["摘要", "category", "cover", "date"]
        )
        self.assertEqual(self.value("summary"), "")
        self.assertIsNone(self.value("category"))
        self.assertIsNone(self.value("date"))
        self.assertIsNone(self.notion.pages[self.page]["cover"])
        self.assertIn("摘要: 旧摘要 → （空）", text)
        body = self.notion.last_call("PATCH", f"/pages/{self.page}")["json"]
        self.assertIsNone(body["cover"])
        self.assertEqual(body["properties"]["category"], {"select": None})
        self.assertEqual(body["properties"]["summary"], {"rich_text": []})

    async def test_rejections(self) -> None:
        self.notion.add_page("别的", slug="other")
        cases = [
            (dict(post=self.page), "没有要修改的内容"),
            (dict(post=self.page, slug="other"), "已经被《别的》使用"),
            (dict(post=self.page, status="Live"), "Published、Invisible、Draft"),
            (dict(post=self.page, clear=["title"]), "不能清空"),
            (dict(post=self.page, summary="x", clear=["summary"]), "不能同时"),
            (dict(post=self.page, post_type="Config"), "不把文章改成 Config"),
            (dict(post=self.page, cover="封面.png"), "http(s)"),
        ]
        for arguments, expected in cases:
            text = await self.plugin.notion_blog_update(self.event, **arguments)
            self.assertIn(expected, text, arguments)
        self.assertEqual(self.notion.count_calls("PATCH", f"/pages/{self.page}"), 0)

    async def test_same_slug_is_not_a_conflict(self) -> None:
        text = await self.plugin.notion_blog_update(
            self.event, post=self.page, slug="draft-post", title="新标题"
        )
        self.assertIn("标题: 草稿 → 新标题", text)

    async def test_site_rows_are_protected_unless_enabled(self) -> None:
        menu = self.notion.add_page("菜单", type="Menu", slug="/archive")
        text = await self.plugin.notion_blog_update(self.event, post=menu, title="x")
        self.assertIn("不在插件可管理的类型", text)
        plugin, notion = make_plugin(self.notion, manageable_types=["Post", "Menu"])
        text = await plugin.notion_blog_update(self.event, post=menu, title="导航")
        self.assertIn("标题: 菜单 → 导航", text)

    async def test_page_cannot_lose_its_slug_while_visible(self) -> None:
        page = self.notion.add_page("关于", type="Page", slug="about")
        text = await self.plugin.notion_blog_update(self.event, post=page, clear=["slug"])
        self.assertIn("必须有 slug", text)

    async def test_option_added_in_notion_after_the_schema_was_cached(self) -> None:
        await self.plugin.notion_blog_list(self.event)
        self.notion.schema["status"]["select"]["options"].append(
            {"id": "Archived", "name": "Archived", "color": "default"}
        )
        self.plugin._blog_loaded_at -= 60
        text = await self.plugin.notion_blog_update(
            self.event, post=self.page, status="archived"
        )
        self.assertIn("状态: Invisible → Archived", text)

    async def test_menu_slug_keeps_its_leading_slash(self) -> None:
        menu = self.notion.add_page("菜单", type="Menu", slug="/archive")
        plugin, _ = make_plugin(self.notion, manageable_types=["Post", "Menu"])
        await plugin.notion_blog_update(self.event, post=menu, slug="/tag")
        self.assertEqual(self.notion.value_of(menu, "slug"), "/tag")

    async def test_lenient_date_formats(self) -> None:
        for given in ("2026/1/5", "2026.01.05", "2026年1月5日", "2026-01-05T08:00:00+08:00"):
            await self.plugin.notion_blog_update(self.event, post=self.page, date=given)
            self.assertEqual(self.value("date"), "2026-01-05", given)
        text = await self.plugin.notion_blog_update(
            self.event, post=self.page, date="2026-02-30"
        )
        self.assertIn("YYYY-MM-DD", text)


class EditContentTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.notion.add_page(
            "文章", slug="post", markdown="## 开头\n\n第一段\n\n## 参考\n\n- 链接"
        )

    async def edit(self, **arguments) -> str:
        return await self.plugin.notion_blog_edit_content(
            self.event, post=self.page, **arguments
        )

    async def test_every_mode(self) -> None:
        await self.edit(mode="append", content="文末")
        await self.edit(mode="prepend", content="导语")
        await self.edit(mode="insert_after", content="第二段", target="第一段")
        await self.edit(mode="insert_before", content="## 正文", target="## 参考")
        text = await self.edit(mode="replace_text", content="- 新链接", target="- 链接")
        self.assertIn("已替换指定文字", text)
        self.assertEqual(
            self.notion.markdown_of(self.page),
            "导语\n\n## 开头\n\n第一段\n\n第二段\n\n## 正文\n\n## 参考\n\n- 新链接\n\n文末",
        )
        text = await self.edit(mode="rewrite", content="全新正文")
        self.assertIn("已重写整篇正文", text)
        self.assertEqual(self.notion.markdown_of(self.page), "全新正文")

    async def test_requests_use_the_current_markdown_api(self) -> None:
        await self.edit(mode="insert_after", content="x", target="## 开头")
        body = self.notion.last_call("PATCH", "/markdown")["json"]
        self.assertEqual(
            body,
            {
                "type": "insert_content",
                "insert_content": {
                    "content": "x",
                    "position": {"type": "after_content", "anchor": "## 开头"},
                },
                "markdown_version": "v2",
            },
        )
        await self.edit(mode="replace_text", content="y", target="x", replace_all_matches=True)
        body = self.notion.last_call("PATCH", "/markdown")["json"]
        self.assertEqual(body["type"], "update_content")
        self.assertEqual(
            body["update_content"]["content_updates"],
            [{"old_str": "x", "new_str": "y", "replace_all_matches": True}],
        )

    async def test_bad_anchor_returns_notions_explanation(self) -> None:
        text = await self.edit(mode="insert_after", content="x", target="不存在")
        self.assertIn("Notion 拒绝了这次请求", text)
        self.assertIn('The anchor "不存在" was not found', text)
        text = await self.edit(mode="insert_after", content="x", target="一段")
        self.assertIn("does not start at a block start", text)

    async def test_argument_checks(self) -> None:
        self.assertIn("mode 必须是", await self.edit(mode="replace", content="x"))
        self.assertIn("append 需要 content", await self.edit(mode="append"))
        self.assertIn("需要 target", await self.edit(mode="insert_after", content="x"))
        self.assertEqual(self.notion.count_calls("PATCH", "/markdown"), 0)

    async def test_delete_text_with_empty_content(self) -> None:
        await self.edit(mode="replace_text", target="\n\n- 链接")
        self.assertEqual(self.notion.markdown_of(self.page), "## 开头\n\n第一段\n\n## 参考")

    async def test_rewrite_is_refused_when_it_would_lose_blocks(self) -> None:
        self.notion.pages[self.page]["_unknown"] = ["b1"]
        text = await self.edit(mode="rewrite", content="新")
        self.assertIn("整篇重写会丢掉这些部分", text)
        self.assertEqual(self.notion.count_calls("PATCH", "/markdown"), 0)

    async def test_warnings_are_passed_on(self) -> None:
        self.notion.scripted[("PATCH", f"/pages/{self.page}/markdown")] = [
            FakeResponse(200, {"object": "page_markdown", "id": self.page,
                               "markdown": "abc", "truncated": False,
                               "unknown_block_ids": [],
                               "warnings": [{"code": "unsupported_tag",
                                             "message": "<div> saved as text"}]})
        ]
        text = await self.edit(mode="append", content="<div>x</div>")
        self.assertIn("unsupported_tag", text)
        self.assertIn("<div> saved as text", text)


class ImageTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.notion.add_page(
            "文章", slug="post", markdown="## 安装\n\n步骤一\n\n## 使用\n\n步骤二"
        )
        handle, self.path = tempfile.mkstemp(suffix=".bin")
        os.write(handle, PNG_BYTES)
        os.close(handle)
        self.addCleanup(os.unlink, self.path)

    def event_with_image(self, quoted: bool = False) -> FakeEvent:
        image = FakeImage(self.path)
        return FakeEvent(messages=[FakeReply([image])] if quoted else [image])

    async def test_chat_image_is_uploaded_and_placed_after_a_paragraph(self) -> None:
        text = await self.plugin.notion_blog_add_image(
            self.event_with_image(), post="post", caption="截图", after_text="步骤一"
        )
        self.assertIn("已把 1 张图片插入", text)
        self.assertEqual(
            self.notion.markdown_of(self.page),
            "## 安装\n\n步骤一\n\n![截图](notion-file)\n\n## 使用\n\n步骤二",
        )
        create = self.notion.last_call("POST", "/file_uploads")["json"]
        self.assertEqual(create["mode"], "single_part")
        self.assertEqual(create["content_type"], "image/png")
        self.assertTrue(create["filename"].endswith(".png"))
        send = self.notion.last_call("POST", "/send")
        self.assertIsNone(send["json"])
        self.assertEqual(send["files"]["file"][1], PNG_BYTES)
        append = self.notion.last_call("PATCH", "/children")["json"]
        self.assertEqual(append["position"]["type"], "after_block")
        self.assertNotIn("after", append)

    async def test_quoted_image_appended_at_the_end(self) -> None:
        await self.plugin.notion_blog_add_image(
            self.event_with_image(quoted=True), post="post"
        )
        self.assertTrue(self.notion.markdown_of(self.page).endswith("![](notion-file)"))
        self.assertNotIn("position", self.notion.last_call("PATCH", "/children")["json"])

    async def test_cover_and_icon(self) -> None:
        text = await self.plugin.notion_blog_add_image(
            self.event_with_image(), post="post", usage="cover"
        )
        self.assertIn("封面", text)
        self.assertEqual(self.notion.pages[self.page]["cover"]["type"], "file")
        body = self.notion.last_call("PATCH", f"/pages/{self.page}")["json"]
        self.assertEqual(set(body), {"cover"})
        self.assertEqual(body["cover"]["type"], "file_upload")
        await self.plugin.notion_blog_add_image(
            self.event_with_image(), post="post", usage="icon"
        )
        self.assertEqual(self.notion.pages[self.page]["icon"]["type"], "file")

    async def test_problems_are_explained(self) -> None:
        text = await self.plugin.notion_blog_add_image(self.event, post="post")
        self.assertIn("这条消息里没有图片", text)
        text = await self.plugin.notion_blog_add_image(
            self.event_with_image(), post="post", after_text="不存在的文字"
        )
        self.assertIn("没有找到「不存在的文字」", text)
        text = await self.plugin.notion_blog_add_image(
            self.event_with_image(), post="post", after_text="步骤"
        )
        self.assertIn("有 2 个顶层块包含", text)
        Path(self.path).write_bytes(b"not an image")
        text = await self.plugin.notion_blog_add_image(self.event_with_image(), post="post")
        self.assertIn("不是支持的图片格式", text)
        Path(self.path).write_bytes(PNG_BYTES + b"\x00" * (5 * 1024 * 1024))
        text = await self.plugin.notion_blog_add_image(self.event_with_image(), post="post")
        self.assertIn("上传上限", text)
        self.assertEqual(self.notion.count_calls("POST", "/file_uploads"), 0)

    async def test_unknown_workspace_limit_falls_back_to_the_api_ceiling(self) -> None:
        self.notion.scripted[("GET", "/users/me")] = [
            FakeResponse(403, {"object": "error", "status": 403,
                               "code": "restricted_resource", "message": "no"})
        ]
        Path(self.path).write_bytes(PNG_BYTES + b"\x00" * (6 * 1024 * 1024))
        text = await self.plugin.notion_blog_add_image(self.event_with_image(), post="post")
        self.assertIn("已把 1 张图片插入", text)

    async def test_private_addresses_are_not_fetched(self) -> None:
        for url in ("http://127.0.0.1/a.png", "http://192.168.1.1/a.png", "file:///etc/passwd"):
            text = await self.plugin.notion_blog_add_image(
                self.event, post="post", image_url=url
            )
            self.assertTrue("内网" in text or "http://" in text, text)


class DeleteTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.notion.add_page("要删的", slug="bye")

    async def test_two_messages_are_required(self) -> None:
        first = FakeEvent()
        text = await self.plugin.notion_blog_delete(first, post="bye")
        self.assertIn("尚未删除", text)
        # Confirming inside the same message is refused.
        text = await self.plugin.notion_blog_confirm_delete(first)
        self.assertIn("还没有得到用户确认", text)
        self.assertFalse(self.notion.pages[self.page]["in_trash"])

        text = await self.plugin.notion_blog_confirm_delete(FakeEvent())
        self.assertIn("移入 Notion 回收站", text)
        self.assertTrue(self.notion.pages[self.page]["in_trash"])
        body = self.notion.last_call("PATCH", f"/pages/{self.page}")["json"]
        self.assertEqual(body, {"in_trash": True})

    async def test_restore_the_last_deleted_post(self) -> None:
        await self.plugin.notion_blog_delete(FakeEvent(), post="bye")
        await self.plugin.notion_blog_confirm_delete(FakeEvent())
        self.assertIn("没有找到", await self.plugin.notion_blog_read(FakeEvent(), post="bye"))
        self.assertIn("回收站", await self.plugin.notion_blog_read(FakeEvent(), post=self.page))
        text = await self.plugin.notion_blog_restore(FakeEvent())
        self.assertIn("已从回收站恢复", text)
        self.assertFalse(self.notion.pages[self.page]["in_trash"])
        self.assertIn("没有记录到", await self.plugin.notion_blog_restore(FakeEvent()))
        self.assertIn("无需恢复", await self.plugin.notion_blog_restore(FakeEvent(), page_id=self.page))

    async def test_confirmation_is_bound_to_user_page_and_time(self) -> None:
        plugin, _ = make_plugin(self.notion, write_access_mode="all")
        await plugin.notion_blog_delete(FakeEvent("alice"), post="bye")
        text = await plugin.notion_blog_confirm_delete(FakeEvent("bob"))
        self.assertIn("没有待确认的删除请求", text)
        other = self.notion.add_page("别的", slug="other")
        text = await plugin.notion_blog_confirm_delete(FakeEvent("alice"), page_id=other)
        self.assertIn("不一致", text)
        key = plugin._session_key(FakeEvent("alice"))
        plugin._pending_deletes[key]["expires"] = 0
        text = await plugin.notion_blog_confirm_delete(FakeEvent("alice"))
        self.assertIn("没有待确认的删除请求", text)
        self.assertFalse(self.notion.pages[self.page]["in_trash"])

    async def test_pending_request_is_hinted_to_the_model(self) -> None:
        request = FakeRequest()
        await self.plugin.notion_blog_pending_hint(FakeEvent(), request)
        self.assertEqual(request.extra_user_content_parts, [])
        await self.plugin.notion_blog_delete(FakeEvent(), post="bye")
        await self.plugin.notion_blog_pending_hint(FakeEvent(), request)
        self.assertEqual(len(request.extra_user_content_parts), 1)
        part = request.extra_user_content_parts[0]
        self.assertTrue(part.temp)
        self.assertIn("要删的", part.text)
        self.assertEqual(request.system_prompt, "")
        wakeup = FakeEvent()
        wakeup.event_kind = "agent_wakeup"
        await self.plugin.notion_blog_pending_hint(wakeup, request)
        self.assertEqual(len(request.extra_user_content_parts), 1)

    async def test_request_is_offered_to_one_message_only(self) -> None:
        await self.plugin.notion_blog_delete(FakeEvent(), post="bye")
        # The next message gets the reminder but does not confirm.
        await self.plugin.notion_blog_pending_hint(FakeEvent(), FakeRequest())
        # The message after that can no longer confirm the stale request.
        later = FakeEvent()
        request = FakeRequest()
        await self.plugin.notion_blog_pending_hint(later, request)
        self.assertEqual(request.extra_user_content_parts, [])
        text = await self.plugin.notion_blog_confirm_delete(later)
        self.assertIn("没有待确认的删除请求", text)
        self.assertFalse(self.notion.pages[self.page]["in_trash"])

    async def test_offered_message_can_confirm(self) -> None:
        await self.plugin.notion_blog_delete(FakeEvent(), post="bye")
        reply = FakeEvent()
        request = FakeRequest()
        await self.plugin.notion_blog_pending_hint(reply, request)
        # A second model request while handling the same message keeps it.
        await self.plugin.notion_blog_pending_hint(reply, request)
        self.assertEqual(len(request.extra_user_content_parts), 2)
        text = await self.plugin.notion_blog_confirm_delete(reply)
        self.assertIn("移入 Notion 回收站", text)
        self.assertTrue(self.notion.pages[self.page]["in_trash"])

    async def test_site_rows_cannot_be_deleted_or_restored(self) -> None:
        menu = self.notion.add_page("菜单", type="Menu", slug="/archive")
        text = await self.plugin.notion_blog_delete(FakeEvent(), post=menu)
        self.assertIn("不在插件可管理的类型", text)
        self.notion.pages[menu]["in_trash"] = True
        text = await self.plugin.notion_blog_restore(FakeEvent(), page_id=menu)
        self.assertIn("不在插件可管理的类型", text)
        self.assertTrue(self.notion.pages[menu]["in_trash"])


class AccessTests(PluginCase):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.notion.add_page("A", slug="a")

    async def test_admin_mode_blocks_everyone_else(self) -> None:
        guest = FakeEvent("guest", admin=False)
        for call in (
            self.plugin.notion_blog_list(guest),
            self.plugin.notion_blog_read(guest, post="a"),
            self.plugin.notion_blog_update(guest, post="a", status="Draft"),
            self.plugin.notion_blog_delete(guest, post="a"),
        ):
            self.assertIn("没有管理博客的权限", await call)
        self.assertEqual(self.notion.calls, [])

    async def test_open_reading(self) -> None:
        plugin, notion = make_plugin(self.notion, restrict_read=False)
        guest = FakeEvent("guest", admin=False)
        self.assertIn("《A》", await plugin.notion_blog_list(guest))
        self.assertIn("没有管理博客的权限", await plugin.notion_blog_create(guest, title="x"))

    async def test_allowlist(self) -> None:
        plugin, _ = make_plugin(
            self.notion, write_access_mode="allowlist", allowed_sender_ids=["42"]
        )
        self.assertIn("《A》", await plugin.notion_blog_list(FakeEvent("42", admin=False)))
        denied = await plugin.notion_blog_list(FakeEvent("owner", admin=True))
        self.assertIn("仅白名单用户", denied)

    async def test_unknown_mode_falls_back_to_admin(self) -> None:
        plugin, _ = make_plugin(self.notion, write_access_mode="everyone")
        self.assertIn("没有管理博客的权限", await plugin.notion_blog_list(FakeEvent(admin=False)))


class SiteRefreshTests(PluginCase):
    def setUp(self) -> None:
        self.plugin, self.notion = make_plugin(
            blog_base_url="https://blog.example.com/", revalidate_token="rt"
        )
        self.event = FakeEvent()
        self.page = self.notion.add_page(
            "文章", slug="post", status="Invisible", category="技术", tags=["C++"]
        )
        self.notion.site_handler = lambda call: FakeResponse(
            200,
            {"ok": True, "results": [{"path": p, "revalidated": True}
                                     for p in call["json"]["paths"]]},
        )

    async def test_publishing_refreshes_the_pages_it_touches(self) -> None:
        text = await self.plugin.notion_blog_update(
            self.event, post="post", status="Published"
        )
        self.assertIn("站点链接: https://blog.example.com/article/post", text)
        self.assertIn("站点刷新：已刷新 7 个页面", text)
        call = self.notion.site_calls[-1]
        self.assertEqual(call["url"], "https://blog.example.com/api/revalidate")
        self.assertEqual(call["headers"], {"Authorization": "Bearer rt"})
        self.assertEqual(
            call["json"],
            {
                "paths": ["/article/post", "/", "/archive", "/category", "/tag",
                          "/category/%E6%8A%80%E6%9C%AF", "/tag/C%2B%2B"],
                "invalidateData": True,
            },
        )

    async def test_rows_the_site_never_shows_cause_no_refresh(self) -> None:
        draft = self.notion.add_page("草稿", slug="d", status="Draft")
        text = await self.plugin.notion_blog_update(self.event, post=draft, title="草稿2")
        self.assertNotIn("站点刷新", text)
        self.assertEqual(self.notion.site_calls, [])

    async def test_hidden_post_only_refreshes_its_own_page(self) -> None:
        await self.plugin.notion_blog_edit_content(
            self.event, post="post", mode="append", content="x"
        )
        self.assertEqual(self.notion.site_calls[-1]["json"]["paths"], ["/article/post"])

    async def test_continuation_batches_and_failures(self) -> None:
        replies = [
            FakeResponse(202, {"results": [{"revalidated": True}],
                               "remainingPaths": ["/a", "/b"]}),
            FakeResponse(200, {"results": [{"revalidated": True},
                                           {"revalidated": False}]}),
        ]
        self.notion.site_handler = lambda call: replies.pop(0)
        text = await self.plugin.notion_blog_refresh_site(self.event, full=True)
        self.assertIn("已刷新 2 个页面，另有 1 个页面重建失败", text)
        first, second = self.notion.site_calls
        self.assertEqual(first["json"], {"all": True, "invalidateData": True})
        self.assertEqual(second["json"], {"paths": ["/a", "/b"]})

    async def test_site_errors_never_fail_the_write(self) -> None:
        self.notion.site_handler = lambda call: FakeResponse(401, {"message": "Unauthorized"})
        text = await self.plugin.notion_blog_update(self.event, post="post", status="Published")
        self.assertIn("已更新", text)
        self.assertIn("REVALIDATION_TOKEN 不一致", text)

        def unreachable(call):
            raise httpx.ConnectError("down")

        self.notion.site_handler = unreachable
        text = await self.plugin.notion_blog_refresh_site(self.event)
        self.assertIn("连接不上博客站点", text)

    async def test_unconfigured_refresh_is_explained(self) -> None:
        plugin, notion = make_plugin(self.notion)
        text = await plugin.notion_blog_refresh_site(self.event)
        self.assertIn("还没有配置站点刷新", text)
        text = await plugin.notion_blog_update(self.event, post="post", status="Published")
        self.assertIn("站点没有配置刷新", text)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.plugin, self.notion = make_plugin()
        self.page = self.notion.add_page("A", slug="a")
        self.path = f"/pages/{self.page}"

    @staticmethod
    def error(status: int, code: str, headers=None, extra=None) -> FakeResponse:
        body = {"object": "error", "status": status, "code": code, "message": "m"}
        if extra:
            body["additional_data"] = extra
        return FakeResponse(status, body, headers)

    async def test_rate_limit_waits_for_retry_after(self) -> None:
        self.notion.scripted[("PATCH", self.path)] = [
            self.error(429, "rate_limited", {"Retry-After": "2"}),
            self.error(529, "service_overload", extra={"retry_after": "1"}),
        ]
        data = await self.plugin.notion.request("PATCH", self.path, body={})
        self.assertEqual(data["id"], self.page)
        self.assertEqual(len(self.plugin.sleeps), 2)
        self.assertTrue(2 <= self.plugin.sleeps[0] < 2.5)
        self.assertTrue(1 <= self.plugin.sleeps[1] < 1.5)

    async def test_blocked_or_very_long_limits_are_not_awaited(self) -> None:
        for response in (
            self.error(429, "rate_limited", extra={"rate_limit_reason": "public_api_request_blocked"}),
            self.error(429, "rate_limited", {"Retry-After": "300"}),
        ):
            self.notion.scripted[("GET", self.path)] = [response]
            with self.assertRaises(errors_mod.NotionError):
                await self.plugin.notion.request("GET", self.path)
        self.assertEqual(self.plugin.sleeps, [])

    async def test_reads_retry_server_errors_and_timeouts(self) -> None:
        self.notion.scripted[("GET", self.path)] = [
            self.error(503, "service_unavailable"),
            httpx.ReadTimeout("slow"),
        ]
        data = await self.plugin.notion.request("GET", self.path)
        self.assertEqual(data["id"], self.page)
        self.assertEqual(self.notion.count_calls("GET", self.path), 3)

    async def test_connection_failures_retry_even_for_writes(self) -> None:
        self.notion.scripted[("PATCH", self.path)] = [httpx.ConnectError("refused")]
        await self.plugin.notion.request("PATCH", self.path, body={})
        self.assertEqual(self.notion.count_calls("PATCH", self.path), 2)

    async def test_retries_are_bounded(self) -> None:
        self.notion.scripted[("GET", self.path)] = [
            self.error(500, "internal_server_error") for _ in range(10)
        ]
        with self.assertRaises(errors_mod.NotionError) as caught:
            await self.plugin.notion.request("GET", self.path)
        self.assertEqual(self.notion.count_calls("GET", self.path), client_mod.MAX_RETRIES + 1)
        self.assertFalse(caught.exception.uncertain)

    async def test_error_descriptions(self) -> None:
        describe = lambda **kw: errors_mod.NotionError("原始说明", **kw).describe()  # noqa: E731
        self.assertIn("notion_token", describe(status=401, code="unauthorized"))
        self.assertIn("Connections", describe(status=404, code="object_not_found"))
        self.assertIn("原始说明", describe(status=400, code="validation_error"))
        self.assertIn("不要直接重试", describe(status=502, code="bad_gateway", uncertain=True))
        self.assertNotIn(TOKEN, describe(status=401, code="unauthorized"))


class SchemaHelperTests(unittest.TestCase):
    def test_extract_id(self) -> None:
        compact = "0123456789abcdef0123456789abcdef"
        dashed = "01234567-89ab-cdef-0123-456789abcdef"
        extract = schema_mod.extract_id
        self.assertEqual(extract(compact), dashed)
        self.assertEqual(extract(dashed.upper()), dashed)
        self.assertEqual(extract(f"https://www.notion.so/ws/Blog-{compact}?v={'f' * 32}"), dashed)
        self.assertEqual(extract(f"https://me.notion.site/{compact}"), dashed)
        self.assertEqual(extract("hello-world"), "")
        self.assertEqual(extract(f"https://blog.example.com/{compact}"), "")
        self.assertEqual(extract(""), "")

    def test_rich_text_respects_notion_limits(self) -> None:
        items = schema_mod.rich_text("字" * 4500)
        self.assertEqual([len(i["text"]["content"]) for i in items], [2000, 2000, 500])
        # Astral characters count as two UTF-16 units.
        items = schema_mod.rich_text("😀" * 1500)
        self.assertEqual([len(i["text"]["content"]) for i in items], [1000, 500])
        self.assertEqual(schema_mod.rich_text(""), [])
        with self.assertRaises(errors_mod.BlogError):
            schema_mod.rich_text("字" * 200001)

    def test_split_names(self) -> None:
        self.assertEqual(main._split_names(["a, b", "A", "#c"]), ["a", "b", "c"])
        self.assertEqual(main._split_names('["x","y"]'), ["x", "y"])
        self.assertEqual(main._split_names(None), [])

    def test_post_paths_follow_notionnext(self) -> None:
        post = schema_mod.Post(
            id="1a2b3c4d-0000-4000-8000-123456789abc", type="Post", status="Published",
            slug="hello", date="2026-03-09", category="技术",
        )
        path = site_mod.post_path
        self.assertEqual(path(post, "article"), "/article/hello")
        self.assertEqual(path(post, ""), "/hello")
        self.assertEqual(path(post, "%year%/%month%/%day%"), "/2026/03/09/hello")
        self.assertEqual(path(post, "%category%"), "/技术/hello")
        post.slug = ""
        self.assertEqual(path(post, "article"), f"/article/{post.id}")
        post.type, post.slug = "Page", "about"
        self.assertEqual(path(post, "article"), "/about")
        post.type = "Menu"
        self.assertEqual(path(post, "article"), "")
        post.type, post.slug = "Post", "https://example.com"
        self.assertEqual(path(post, "article"), "")

    def test_sniff_image(self) -> None:
        sniff = media_mod.sniff_image
        self.assertEqual(sniff(PNG_BYTES), ("image/png", ".png"))
        self.assertEqual(sniff(b"\xff\xd8\xff\xe0rest"), ("image/jpeg", ".jpg"))
        self.assertEqual(sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 "), ("image/webp", ".webp"))
        self.assertEqual(sniff(b"<?xml version='1.0'?><svg></svg>"), ("image/svg+xml", ".svg"))
        self.assertIsNone(sniff(b"%PDF-1.7"))


class FakeStrictnessTests(PluginCase):
    """The fake rejects requests the API reference documents as invalid."""

    async def call(self, method: str, path: str, **kwargs):
        try:
            return await self.plugin.notion.request(method, path, **kwargs)
        except errors_mod.NotionError as exc:
            return exc

    async def test_documented_mistakes_are_rejected(self) -> None:
        page = self.notion.add_page("A", slug="a", markdown="## 标题\n\n正文")
        title = {"title": [{"type": "text", "text": {"content": "T"}}]}
        parent = {"data_source_id": DS_ID}
        query = f"/data_sources/{DS_ID}/query"
        markdown = f"/pages/{page}/markdown"
        mistakes = [
            ("POST", "/pages", {"body": {"parent": parent, "properties": {"title": title},
                                         "position": {"type": "page_start"}}}),
            ("POST", "/pages", {"body": {"parent": parent, "properties": {"title": title},
                                         "markdown_version": "v2"}}),
            ("POST", "/pages", {"body": {"parent": parent, "properties": {"title": title},
                                         "markdown": "x", "markdown_version": "v1"}}),
            ("POST", "/pages", {"body": {"parent": parent, "properties": {"title": title},
                                         "markdown": "x", "children": []}}),
            ("POST", "/pages", {"body": {"parent": parent,
                                         "properties": {"Name": title}}}),
            ("POST", "/pages", {"body": {"parent": parent, "properties": {
                "title": title, "slug": {"title": title["title"]}}}}),
            ("POST", "/pages", {"body": {"parent": parent, "properties": {
                "title": title, "category": {"select": {"name": "a,b"}}}}}),
            ("PATCH", f"/pages/{page}", {"body": {"archived": True}}),
            ("PATCH", f"/pages/{page}", {"body": {"parent": parent}}),
            ("POST", query, {"body": {"in_trash": False}}),
            ("POST", query, {"body": {"filter_properties": ["title"]}}),
            ("POST", query, {"body": {"page_size": 200}}),
            ("POST", query, {"body": {}, "params": {"filter_properties": ["nope"]}}),
            ("POST", query, {"body": {"filter": {
                "property": "title", "rich_text": {"contains": "x"}}}}),
            ("POST", query, {"body": {"filter": {
                "property": "status", "status": {"equals": "Published"}}}}),
            ("POST", query, {"body": {"filter": {"property": "date", "date": {
                "on_or_after": "2026-01-01", "on_or_before": "2026-02-01"}}}}),
            ("POST", query, {"body": {"filter": {"and": [{"or": [{"and": []}]}]}}}),
            ("PATCH", markdown, {"body": {"type": "replace_content_range",
                                          "replace_content_range": {
                                              "content": "x", "content_range": "a...b"}}}),
            ("PATCH", markdown, {"body": {"type": "insert_content", "insert_content": {
                "content": "x", "position": {"type": "after_content", "anchor": "标题"}},
                "markdown_version": "v2"}}),
            ("PATCH", markdown, {"body": {"type": "insert_content", "insert_content": {
                "content": "x", "position": {"type": "page_end"}}}}),
            ("GET", markdown, {"params": {"markdown_version": "v1"}}),
            ("PATCH", f"/blocks/{page}/children", {"body": {"children": [], "after": "x"}}),
            ("PATCH", f"/blocks/{page}/children", {"body": {"children": [
                {"type": "image", "image": {"file_upload": {"id": "missing"}}}]}}),
            ("POST", "/file_uploads/x/send", {"body": {"file": "x"}}),
        ]
        for method, path, kwargs in mistakes:
            result = await self.call(method, path, **kwargs)
            self.assertIsInstance(result, errors_mod.NotionError, (path, kwargs))
            self.assertIn(result.status, (400, 404), (path, kwargs))

    async def test_query_without_filter_properties_returns_only_the_title(self) -> None:
        self.notion.add_page("A", slug="a")
        data = await self.call("POST", f"/data_sources/{DS_ID}/query", body={})
        self.assertEqual(list(data["results"][0]["properties"]), ["title"])


class ToolRegistrationTests(unittest.TestCase):
    def test_every_tool_is_prefixed_and_documents_its_arguments(self) -> None:
        tools = [
            member
            for _, member in inspect.getmembers(main.NotionBlogPlugin)
            if hasattr(member, "llm_tool_name")
        ]
        self.assertEqual(len(tools), 11)
        for tool in tools:
            self.assertTrue(tool.llm_tool_name.startswith("notion_blog_"))
            self.assertEqual(tool.llm_tool_name, tool.__name__)
            signature = inspect.signature(tool)
            names = [n for n in signature.parameters if n not in ("self", "event")]
            documented = re.findall(
                r"^\s+(\w+)\((?:string|number|boolean|array\[string\])\): \S",
                tool.__doc__ or "",
                flags=re.MULTILINE,
            )
            self.assertEqual(documented, names, tool.__name__)
            for name in names:
                default = signature.parameters[name].default
                self.assertIsNot(default, inspect.Parameter.empty, name)

    def test_tool_definitions_stay_small(self) -> None:
        """Some agent runtimes cap the combined size of all tool definitions.

        The size is measured on the MCP ``tools/list`` shape (name,
        description, inputSchema) built from the docstrings the same way
        AstrBot's ``llm_tool`` decorator builds its schema.
        """
        sizes = {}
        for _, tool in inspect.getmembers(main.NotionBlogPlugin):
            if not hasattr(tool, "llm_tool_name"):
                continue
            head, _, args = inspect.cleandoc(tool.__doc__ or "").partition("\nArgs:")
            properties = {}
            for name, kind, text in re.findall(
                r"^\s*(\w+)\(([^)]+)\): (.+)$", args, flags=re.MULTILINE
            ):
                nested = re.fullmatch(r"(\w+)\[(\w+)\]", kind)
                properties[name] = {
                    "type": nested.group(1) if nested else kind,
                    "description": text,
                }
                if nested:
                    properties[name]["items"] = {"type": nested.group(2)}
            definition = {
                "name": tool.llm_tool_name,
                "description": head.strip(),
                "inputSchema": {"type": "object", "properties": properties},
            }
            encoded = json.dumps(definition, ensure_ascii=False).encode("utf-8")
            sizes[tool.llm_tool_name] = len(encoded)
        self.assertLessEqual(sum(sizes.values()), TOOL_BYTES_TOTAL, sizes)
        self.assertLessEqual(max(sizes.values()), TOOL_BYTES_EACH, sizes)


class SkillTests(unittest.TestCase):
    """The bundled skill holds the rules the tool definitions leave out."""

    def setUp(self) -> None:
        self.directory = fakes.ROOT / "skills" / "notion-blog"
        self.text = (self.directory / "SKILL.md").read_text(encoding="utf-8")

    def test_frontmatter_names_the_skill_and_describes_it(self) -> None:
        # AstrBot takes the skill name from the directory and lists the
        # description from the frontmatter in the system prompt.
        self.assertRegex(self.directory.name, r"^[\w.-]+$")
        match = re.match(r"---\n(.*?)\n---\n", self.text, flags=re.DOTALL)
        self.assertIsNotNone(match)
        fields = dict(
            line.split(": ", 1) for line in match.group(1).splitlines() if line
        )
        self.assertEqual(fields["name"], self.directory.name)
        description = fields["description"].strip('"')
        self.assertGreater(len(description), 20)
        self.assertNotIn('"', description)
        self.assertNotIn("`", description)

    def test_skill_agrees_with_the_tool_definitions(self) -> None:
        tools = {
            tool.llm_tool_name: tool
            for _, tool in inspect.getmembers(main.NotionBlogPlugin)
            if hasattr(tool, "llm_tool_name")
        }
        # Properties that can only be set through notion_blog_update.
        create = inspect.signature(tools["notion_blog_create"]).parameters
        update = inspect.signature(tools["notion_blog_update"]).parameters
        for name in ("icon", "cover"):
            self.assertNotIn(name, create)
            self.assertIn(name, update)
            self.assertIn(f"{name}=", self.text)
        # Type and password are written by the request that creates the row.
        self.assertIn("post_type", create)
        self.assertIn("password", create)
        # Every tool and every ``name=`` argument the skill mentions exists.
        for name in re.findall(r"notion_blog_[a-z_]+", self.text):
            self.assertIn(name, tools)
        known = {
            name
            for tool in tools.values()
            for name in inspect.signature(tool).parameters
        }
        for name in re.findall(r"\b([a-z_]+)=", self.text):
            self.assertIn(name, known)


if __name__ == "__main__":
    unittest.main()
