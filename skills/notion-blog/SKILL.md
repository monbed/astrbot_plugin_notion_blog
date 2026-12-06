---
name: notion-blog
description: "给新文章设置图标或封面时使用：新建后用 notion_blog_update 的 icon、cover 设置；图片来自聊天消息时用 notion_blog_add_image，usage 填 cover 或 icon。正文另有状态含义、slug 规则、Markdown 写法、正文锚点和图片格式的说明，相关工具调用被拒绝时再读。"
---

# NotionNext 博客：工具定义之外的规则

`notion_blog_*` 工具的参数以各自的工具定义为准。本文只写工具定义里没有的内容。

## 图标和封面

`notion_blog_create` 没有图标和封面参数。新建后调用 `notion_blog_update`：

- `post=<新建结果里的 page_id>`
- `icon=<一个 emoji 或图片的 http(s) 链接>`
- `cover=<图片的 http(s) 链接>`

两项可以在同一次调用里设置。图片来自聊天消息时，改用 `notion_blog_add_image`，`usage=cover` 或 `usage=icon`。

## 状态和选项

- `Published`：出现在站点的首页、归档、分类和标签页。
- `Invisible`：不出现在列表里，可以通过链接访问。
- 其他状态：站点不显示，也不能通过链接访问。

状态和类型只能用数据库里已有的选项。分类和标签里不存在的名称会被新建为选项，名称不能包含英文逗号。已有选项用 `notion_blog_overview` 查看。

## slug

- 用小写英文单词和连字符，例如 `notion-api-guide`。
- 不能是链接，不能包含空格、`?`、`#`、反斜杠或连续的斜杠。
- Post 的网址是 `/<文章网址前缀>/<slug>`，Page 的网址是 `/<slug>`。网址与另一行相同时工具会拒绝，换一个 slug。
- 状态为 Published 或 Invisible 的 Page 必须有 slug。

## 正文 Markdown

正文按 Notion 的 Markdown 语法解析。

- 块与块之间空一行。只隔一个换行的两行会合并成同一个块。
- 小节标题用 `##` 和 `###`。
- 图片单独成段，写成 `![说明](https://图片地址)`。图片写在一行文字中间时，Notion 拒绝整次写入。
- 代码用三个反引号围栏，并注明语言。
- 表格用带分隔行的管道表格。
- 不写 HTML 标签。代码块以外的字面量 `<` 写成 `\<`。

## 正文锚点

`notion_blog_edit_content` 的 `insert_after`、`insert_before` 用 `target` 作锚点：

- 从 `notion_blog_read` 读到的正文里原样复制，从某个块的行首开始，带上 `##`、`-` 等开头符号。
- 不需要复制整行，够在全文里唯一即可。
- Notion 报告锚点找不到或匹配多处时，重新读正文，换一段更长的开头。

正文里有 Markdown 无法表示的块时（读取结果里显示为 `<unknown>`），`rewrite` 会被拒绝，改用 `replace_text` 替换具体文字。

## 图片

`notion_blog_add_image` 支持 PNG、JPEG、GIF、WebP、AVIF、BMP、ICO、SVG。单个文件的上限是工作区上传限额与 20 MB 中较小的一个。
