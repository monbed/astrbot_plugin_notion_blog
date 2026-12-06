# 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式。

## [1.1.0] - 2026-12-06

### 新增

- 随插件提供技能 `notion-blog`（`skills/notion-blog/SKILL.md`），补充工具定义里没有的规则。

### 变更

- `notion_blog_create` 不再接受 `icon`、`cover` 参数，这两项在新建后用 `notion_blog_update` 设置。
- `notion_blog_list` 去掉 `ascending` 参数，升序改为在 `sort_by` 后加 `:asc`，例如 `date:asc`。

### 优化

- 精简 LLM 工具的说明和参数说明。工具定义的总大小由约 11.5 KB 降到约 8.0 KB。

## [1.0.0] - 2026-12-06

### 新增

- `notion_blog_overview`：列出数据库现有的分类、标签、状态选项和各状态的行数，检查各列能否被 NotionNext 读取。
- `notion_blog_list`：按关键词、状态、类型、分类、标签、日期范围列出文章，支持排序和翻页。
- `notion_blog_read`：读取文章属性和 Markdown 正文，长文分段读取。
- `notion_blog_create`：新建文章或独立页面，同时写入属性和正文。
- `notion_blog_update`：修改或清空文章属性，发布、下线文章。
- `notion_blog_edit_content`：追加、插入、替换文字或替换整篇正文。
- `notion_blog_add_image`：上传聊天消息里的图片或图片链接，插入正文或设为封面、图标。
- `notion_blog_delete`、`notion_blog_confirm_delete`：经用户在下一条消息里确认后把文章移入 Notion 回收站。
- `notion_blog_restore`：从回收站恢复文章。
- `notion_blog_refresh_site`：调用 NotionNext 的 `/api/revalidate` 重新生成页面；改动文章后自动刷新受影响的页面。
- 用 page_id、Notion 链接、站点链接、slug 或标题指代文章。
- 管理权限控制：AstrBot 管理员、白名单用户或所有用户；可选的读权限限制。
- 只操作博客数据库中的行；类型不在 `manageable_types` 中的行只读。
- Notion 请求限速；对连接失败、429、529 以及读请求的 5xx 响应重试。
