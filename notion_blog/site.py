"""NotionNext site knowledge: public URLs and on-demand revalidation.

Behaviour of NotionNext 4.11.0:

* A post's URL is ``/<POST_URL_PREFIX>/<slug>`` (prefix defaults to
  ``article`` and may contain ``%year%``, ``%month%``, ``%day%``,
  ``%category%``); with an empty slug the page ID is used. A ``Page`` row lives
  at ``/<slug>``.
* ``POST /api/revalidate`` with ``Authorization: Bearer <REVALIDATION_TOKEN>``
  regenerates pages. It answers 200 when done, 202 with ``remainingPaths``
  when more batches are needed, 503 when the token is not set on the site.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from .schema import PUBLISHED, Post

LIST_PATHS = ("/", "/archive", "/category", "/tag")

# The site accepts at most 500 paths per request.
_MAX_PATHS = 500
_MAX_ROUNDS = 40


@dataclass
class SiteConfig:
    """How to reach the NotionNext deployment."""

    base_url: str = ""
    url_prefix: str = "article"
    revalidate_url: str = ""
    revalidate_token: str = ""

    @property
    def endpoint(self) -> str:
        """The revalidation endpoint, derived from the site address if unset."""
        if self.revalidate_url:
            return self.revalidate_url
        return f"{self.base_url}/api/revalidate" if self.base_url else ""

    @property
    def can_revalidate(self) -> bool:
        """Whether on-demand revalidation is configured."""
        return bool(self.endpoint and self.revalidate_token)


@dataclass
class RefreshResult:
    """Outcome of a revalidation attempt."""

    ok: bool
    message: str


def _encode_segment(name: str) -> str:
    """Encode like JavaScript's ``encodeURIComponent``, as the site does."""
    return quote(name, safe="-_.!~*'()")


def post_path(post: Post, prefix: str) -> str:
    """Return the site path of a row, or ``""`` if it has no page of its own.

    Mirrors ``generateCustomizeSlug`` in NotionNext. Category-to-prefix
    mapping (``POST_URL_PREFIX_MAPPING_CATEGORY``) and the ``.html`` suffix of
    ``PSEUDO_STATIC`` live in the site's own config and are not applied.
    """
    slug = post.slug.strip()
    if slug.lower().startswith(("http://", "https://")):
        return ""
    if post.type == "Page":
        return f"/{slug or post.id}"
    if post.type != "Post":
        return ""
    day = (post.date or post.created_time)[:10]
    year, month, date_day = (day.split("-") + ["", "", ""])[:3]
    parts: list[str] = []
    for pattern in prefix.strip("/").split("/"):
        if pattern == "%year%":
            parts.append(year)
        elif pattern == "%month%":
            parts.append(month)
        elif pattern == "%day%":
            parts.append(date_day)
        elif pattern == "%slug%":
            parts.append(slug or post.id)
        elif pattern == "%category%":
            parts.append(post.category)
        elif "%" not in pattern:
            parts.append(pattern)
    parts = [part for part in parts if part]
    return "/" + "/".join([*parts, slug or post.id])


def post_url(site: SiteConfig, post: Post) -> str:
    """Return the public URL of a row, or ``""`` if it cannot be known."""
    if not site.base_url:
        return ""
    path = post_path(post, site.url_prefix)
    return f"{site.base_url}{path}" if path else ""


def affected_paths(before: Post | None, after: Post | None, prefix: str) -> list[str]:
    """Site paths whose content changes when a row goes from one state to another.

    Rows the site never showed and still does not show affect nothing. List
    pages (home, archive, category and tag indexes) only change for published
    posts. Paginated list pages (``/page/2`` ...) are not included.
    """
    paths: list[str] = []

    def add(path: str) -> None:
        if path and path not in paths:
            paths.append(path)

    states = [state for state in (before, after) if state is not None]
    for state in states:
        if state.visible:
            add(post_path(state, prefix))
    listed = [s for s in states if s.status == PUBLISHED and s.type == "Post"]
    if listed:
        for path in LIST_PATHS:
            add(path)
        for state in listed:
            if state.category:
                add(f"/category/{_encode_segment(state.category)}")
            for tag in state.tags:
                add(f"/tag/{_encode_segment(tag)}")
    elif any(s.status == PUBLISHED and s.type == "Page" for s in states):
        # Published pages feed the navigation shown on the home page.
        add("/")
    return paths


async def revalidate(
    http: Any,
    site: SiteConfig,
    paths: list[str],
    *,
    full: bool = False,
    budget: float = 30.0,
    logger: logging.Logger | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RefreshResult:
    """Ask the site to regenerate pages. Never raises.

    Args:
        http: An ``httpx.AsyncClient``-like object.
        site: Site configuration.
        paths: Site paths to regenerate (ignored when ``full``).
        full: Clear the data cache and regenerate every page.
        budget: Seconds allowed in total; the caller is a tool call with its
            own timeout, so this must stay well below it.
        logger: Logger for failures.
        clock: Monotonic clock, replaceable in tests.
    """
    log = logger or logging.getLogger(__name__)
    if not site.can_revalidate:
        return RefreshResult(False, "未配置站点刷新（需要站点地址和 revalidate_token）。")
    if not full and not paths:
        return RefreshResult(True, "没有需要刷新的页面。")

    payload: dict[str, Any]
    if full:
        payload = {"all": True, "invalidateData": True}
    else:
        payload = {"paths": paths[:_MAX_PATHS], "invalidateData": True}
    headers = {"Authorization": f"Bearer {site.revalidate_token}"}
    deadline = clock() + budget
    done = 0
    failed = 0

    def unfinished() -> RefreshResult:
        return RefreshResult(
            False, f"已刷新 {done} 个页面，其余页面没有在时限内完成。"
        )

    try:
        for _ in range(_MAX_ROUNDS):
            time_left = deadline - clock()
            if time_left <= 1:
                return unfinished()
            response = await http.post(
                site.endpoint,
                headers=headers,
                json=payload,
                timeout=max(5.0, time_left),
            )
            status = response.status_code
            try:
                data = response.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            results = data.get("results")
            if isinstance(results, list):
                for item in results:
                    if isinstance(item, dict) and item.get("revalidated"):
                        done += 1
                    else:
                        failed += 1
            if status == 202:
                remaining = data.get("remainingPaths")
                if isinstance(remaining, list) and remaining:
                    # Continuations carry only paths: the data cache was
                    # already cleared by the first request.
                    payload = {"paths": remaining[:_MAX_PATHS]}
                    continue
                break
            if status == 200:
                break
            log.warning("NotionNext revalidate returned HTTP %s", status)
            if status == 500 and failed:
                # The site answers 500 when some pages of a batch failed.
                break
            if status == 401:
                return RefreshResult(
                    False,
                    "站点拒绝了刷新请求：revalidate_token 与站点的 "
                    "REVALIDATION_TOKEN 不一致。",
                )
            if status in (404, 405):
                return RefreshResult(
                    False,
                    f"刷新接口不可用（HTTP {status}）。请检查站点地址，"
                    "并确认站点的 NotionNext 版本提供 /api/revalidate。",
                )
            detail = str(data.get("message") or "")[:200]
            return RefreshResult(
                False, f"站点刷新失败（HTTP {status}）{'：' + detail if detail else ''}"
            )
        else:
            return unfinished()
    except httpx.TimeoutException:
        return RefreshResult(False, "站点刷新请求超时，没有收到结果。")
    except httpx.HTTPError as exc:
        log.error("NotionNext revalidate failed: %s", type(exc).__name__)
        return RefreshResult(False, "连接不上博客站点，刷新失败。")
    except Exception:
        log.error("NotionNext revalidate failed", exc_info=True)
        return RefreshResult(False, "站点刷新时出错，详情见 AstrBot 日志。")

    if failed:
        return RefreshResult(False, f"已刷新 {done} 个页面，另有 {failed} 个页面重建失败。")
    return RefreshResult(True, f"已刷新 {done} 个页面。")
