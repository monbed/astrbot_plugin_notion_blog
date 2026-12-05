"""Exceptions shared by the plugin modules."""

from typing import Any


class BlogError(Exception):
    """A problem the model or the user can fix.

    The message is written for the model: it is returned as the tool result
    unchanged, so it must say what went wrong and what to do next.
    """


# Hints keyed by Notion error ``code``. Notion documents the codes as stable;
# the ``message`` text is not, so it is shown but never parsed.
_CODE_HINTS = {
    "unauthorized": "Notion Token 无效或已失效，请检查插件配置里的 notion_token。",
    "restricted_resource": (
        "集成没有执行这个操作的权限。请在 Notion 开发者后台为集成开启"
        "读取内容、插入内容、更新内容三项能力；工作区达到免费版 block 上限时"
        "也会返回这个错误。"
    ),
    "object_not_found": (
        "找不到目标对象：ID 不存在，或者集成没有访问它的权限"
        "（博客数据库需要在页面右上角 ··· → Connections 里添加集成）。"
    ),
    "validation_error": "Notion 拒绝了这次请求。",
    "conflict_error": "Notion 报告数据冲突，请稍后再试。",
    "rate_limited": "触发了 Notion 的速率限制，请稍后再试。",
    "service_overload": "Notion 暂时过载，请稍后再试。",
    "missing_version": "请求的 Notion-Version 头缺失或无效。",
}


class NotionError(Exception):
    """A failed Notion API call.

    Attributes:
        status: HTTP status, or 0 when no response was received.
        code: Notion error code such as ``validation_error``.
        additional_data: Extra fields Notion attached to the error.
        uncertain: True when a write may have been applied even though the
            call failed (timeout or 5xx on a non-idempotent request).
    """

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        code: str = "",
        additional_data: dict[str, Any] | None = None,
        uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.additional_data = additional_data or {}
        self.uncertain = uncertain

    def describe(self) -> str:
        """Return a Chinese explanation suitable as a tool result."""
        if self.status == 0:
            text = f"无法完成对 Notion 的请求：{self.message}"
        else:
            hint = _CODE_HINTS.get(self.code)
            if hint is None and self.status >= 500:
                # "Try again" would contradict the warning below for a write
                # that may already have been applied.
                hint = "Notion 服务暂时出错。"
                if not self.uncertain:
                    hint += "请稍后再试。"
            if hint is None:
                hint = "Notion 请求失败。"
            text = f"{hint}（HTTP {self.status} {self.code}）"
            detail = self.message.strip()
            if detail:
                # Notion's own message usually names the offending field.
                text += f"\nNotion 返回的说明：{detail[:600]}"
        if self.uncertain:
            text += (
                "\n注意：这是一次写入请求，Notion 可能已经执行了它。"
                "请先查询确认结果，不要直接重试。"
            )
        return text
