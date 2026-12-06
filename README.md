# NotionNext Blog Manager (astrbot_plugin_notion_blog)

在 AstrBot 中用自然语言管理 [NotionNext](https://github.com/notionnext-org/NotionNext) 博客。插件通过 Notion 官方 API 读写博客数据库，向模型提供工具和一个技能，不注册指令。

![logo](logo.png)

## 功能特性

- 查找：按关键词、状态、类型、分类、标签、日期范围列出文章，支持排序和翻页。
- 阅读：读取文章属性和 Markdown 正文，长文分段读取。
- 新建：创建文章或独立页面，同时写入标题、摘要、slug、分类、标签、状态、类型、日期、访问密码和正文。图标和封面在新建后通过修改属性设置。
- 修改属性：标题、摘要、slug、分类、标签、状态、类型、日期、图标、封面、访问密码。标签可以整体替换，也可以单独增减。摘要、分类、标签、slug、日期、密码、图标、封面可以清空。发布和下线通过修改状态完成。
- 修改正文：追加到文末、插入到开头、插入到指定块之前或之后、替换一段文字、替换整篇正文。
- 图片：把聊天消息里的图片、被引用消息里的图片或图片链接上传到 Notion，插入正文或设为封面、图标。
- 删除与恢复：删除需要用户在下一条消息里确认，文章移入 Notion 回收站，可以恢复。
- 站点刷新：改动文章后调用 NotionNext 的 `/api/revalidate` 重新生成受影响的页面。
- 概况：列出数据库现有的分类、标签、状态选项和各状态的行数，并检查各列能否被 NotionNext 读取。
- 技能：随插件提供 `notion-blog` 技能，补充工具定义里没有的规则。

文章可以用 page_id、Notion 链接、站点链接、slug 或标题（可以是标题的一部分）指代。匹配到多篇时，工具返回候选列表。

## 环境要求

| 项目 | 要求 |
| --- | --- |
| AstrBot | 4.30.0 或更高版本 |
| 模型 | 支持工具调用的对话模型 |
| Notion | 一个内部集成，已连接到博客数据库 |
| NotionNext | 数据库结构与 4.11.0 一致；站点刷新需要站点提供 `/api/revalidate` 接口 |
| 额外依赖 | 无，使用 AstrBot 自带的 `httpx` |

## 安装

在 AstrBot 管理面板的插件页选择从链接安装，填入：

```text
https://github.com/monbed/astrbot_plugin_notion_blog
```

也可以把仓库内容放到 `AstrBot/data/plugins/astrbot_plugin_notion_blog/`，使 `main.py` 位于该目录下，然后在面板中重载插件。

## 配置

### 1. 创建 Notion 集成

1. 打开 [Notion 开发者后台](https://app.notion.com/developers/connections)，在博客所在的工作区新建一个内部集成。
2. 在集成的 Configuration 页开启 Read content、Insert content、Update content 三项能力。
3. 复制集成密钥，填入插件配置的 `notion_token`。

### 2. 把集成连接到博客数据库

在 Notion 中打开博客数据库页面，点击右上角 `···` → Connections，添加上一步创建的集成。未连接时，Notion 对访问该数据库的请求返回 404。

### 3. 填写数据库 ID

`database_id` 填 NotionNext 的 `NOTION_PAGE_ID`，也可以粘贴数据库页面的链接。

多语言站点的 `NOTION_PAGE_ID` 形如 `xxx,en:yyy`，每种语言对应一个数据库。插件管理一个数据库，填其中一个 ID。

### 4. 站点刷新（可选）

NotionNext 按 `NEXT_REVALIDATE_SECOND`（默认 60 秒）的间隔重新生成页面。需要改动立即生效时：

1. 在 NotionNext 的部署环境中设置环境变量 `REVALIDATION_TOKEN` 并重新部署。
2. 在插件配置中填写 `blog_base_url` 和 `revalidate_token`，后者与 `REVALIDATION_TOKEN` 的值相同。

### 配置项

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `notion_token` | Notion 集成密钥 | 空 |
| `database_id` | 博客数据库 ID 或链接，即 NotionNext 的 `NOTION_PAGE_ID` | 空 |
| `data_source_id` | 数据源 ID，数据库包含多个数据源时必填 | 空 |
| `api_base_url` | Notion API 地址 | `https://api.notion.com/v1` |
| `write_access_mode` | 谁可以管理博客：`admin`（AstrBot 管理员）、`allowlist`（白名单用户）、`all`（所有用户） | `admin` |
| `allowed_sender_ids` | 白名单用户 ID，仅 `allowlist` 模式使用 | `[]` |
| `restrict_read` | 查询和阅读是否也需要管理权限 | `true` |
| `manageable_types` | 可以新建、修改、删除的行类型 | `["Post", "Page"]` |
| `default_status` | 新文章的默认状态 | `Invisible` |
| `default_type` | 新文章的默认类型 | `Post` |
| `default_category` | 新文章的默认分类 | 空 |
| `timezone` | 确定默认日期所用的时区 | `Asia/Shanghai` |
| `blog_base_url` | 博客站点地址 | 空 |
| `post_url_prefix` | 文章网址前缀，与 NotionNext 的 `POST_URL_PREFIX` 相同 | `article` |
| `revalidate_token` | 站点刷新密钥，与 NotionNext 的 `REVALIDATION_TOKEN` 相同 | 空 |
| `revalidate_url` | 站点刷新接口地址，留空时为 `blog_base_url` 加 `/api/revalidate` | 空 |
| `property_names` | 各字段在数据库中的列名 | NotionNext 默认列名 |
| `max_results` | 列表默认返回的文章数 | `10` |
| `max_content_chars` | 一次读取正文的字符数 | `8000` |
| `confirm_timeout_minutes` | 删除请求的最长保留时间（分钟） | `10` |
| `request_timeout` | Notion 请求超时（秒） | `60` |

### 状态与站点显示

NotionNext 根据 `status` 列决定一行是否显示：

| 状态 | 站点行为 |
| --- | --- |
| `Published` | 出现在首页、归档、分类和标签页 |
| `Invisible` | 不出现在列表中，可以通过链接访问 |
| 其他值 | 不显示，也不能通过链接访问 |

状态为 `Published` 且日期在未来的文章，在该日期之前不出现在列表中（NotionNext 的定时发布，默认开启）。

## 使用方法

配置完成后直接对机器人描述要做的事，例如：

```text
博客有哪些分类和标签？
列出最近 5 篇已发布的文章
读一下 hello-world 这篇
写一篇介绍 AstrBot 插件开发的文章，分类放技术，先不要发布
把这篇发布
给它加上“教程”标签
在“安装步骤”一节后面补充一段：……
把文中的“旧版本”全部替换为“4.30 之前的版本”
（附带一张图片）把这张图插到“效果展示”后面
把 test 这篇删掉
恢复刚才删除的文章
刷新博客站点
```

### LLM 工具

| 工具 | 用途 | 权限 |
| --- | --- | --- |
| `notion_blog_overview` | 分类、标签、状态选项，各状态行数，列检查 | 读 |
| `notion_blog_list` | 列出、搜索文章 | 读 |
| `notion_blog_read` | 读取属性和正文 | 读 |
| `notion_blog_create` | 新建文章或独立页面 | 管理 |
| `notion_blog_update` | 修改属性，发布、下线 | 管理 |
| `notion_blog_edit_content` | 修改正文 | 管理 |
| `notion_blog_add_image` | 上传图片并插入正文，或设为封面、图标 | 管理 |
| `notion_blog_delete` | 登记删除请求 | 管理 |
| `notion_blog_confirm_delete` | 执行已登记的删除 | 管理 |
| `notion_blog_restore` | 从回收站恢复 | 管理 |
| `notion_blog_refresh_site` | 重新生成站点页面 | 管理 |

管理权限由 `write_access_mode` 决定。`restrict_read` 开启时，读权限与管理权限相同；关闭时，所有用户都有读权限。

11 个工具的定义合计约 8.0 KB（按 MCP `tools/list` 的格式、UTF-8 编码计算）。

### 技能

插件目录下的 `skills/notion-blog/SKILL.md` 会被 AstrBot 加载为技能 `notion-blog`，可以在 WebUI 的技能列表中启用或停用。

技能只包含工具定义里没有的内容：

- 给新文章设置图标和封面的步骤。
- 各状态在站点上的效果，分类和标签选项的新建规则。
- slug 的规则。
- 正文 Markdown 写法和正文锚点的取法。
- 支持的图片格式和大小上限。

AstrBot 把技能的名称和简介写入系统提示词，正文由模型按需读取。读取正文需要模型有读取文件的工具；没有时模型只能看到简介。设置图标和封面的步骤在简介里完整给出。

### 删除流程

1. `notion_blog_delete` 登记请求，不删除任何内容。
2. 登记请求的用户在同一会话的下一条消息中确认后，`notion_blog_confirm_delete` 把文章移入 Notion 回收站。

在登记请求的同一条消息中调用确认会被拒绝。下一条消息没有确认，或超过 `confirm_timeout_minutes`，请求作废。Notion API 不提供永久删除。

## 注意事项

- `notion_blog_create` 不接受图标和封面，这两项在新建后用 `notion_blog_update` 设置。
- 新建文章时不指定它在数据库中的位置：Notion API 不接受数据库行的 `position` 参数，行的显示顺序由数据库视图的排序决定。
- `status`、`type`、`category` 列必须是 Select 类型。NotionNext 不能读取 Notion 的 Status 类型；状态列为该类型时，站点不显示任何文章。
- 写入状态或类型时，值必须是数据库中已有的选项，插件不会新建选项。分类和标签中不存在的选项会被新建。
- 插件按 `Published` 和 `Invisible` 两个状态名判断文章是否显示。在 NotionNext 中通过环境变量改过这两个名称时，站点链接和刷新范围的判断不适用。
- 类型不在 `manageable_types` 中的行（默认包括 Menu、SubMenu、Notice、Config）只能查看。
- 站点链接由 `blog_base_url`、`post_url_prefix` 和 slug 拼出，不包含 NotionNext 的 `PSEUDO_STATIC` 后缀和 `POST_URL_PREFIX_MAPPING_CATEGORY` 映射。
- 自动刷新的范围是文章页、首页、归档页、分类索引页、标签索引页，以及文章所属分类和标签的列表页，不含这些列表的后续分页。全站刷新会重新生成全部页面。
- 正文包含 Notion Markdown 无法表示的块时，不允许替换整篇正文，只能替换指定文字。
- 图片支持 PNG、JPEG、GIF、WebP、AVIF、BMP、ICO、SVG。单个文件的上限是工作区的上传限额与 20 MB 中较小的一个。
- 待确认的删除请求保存在内存中，重载插件或重启 AstrBot 后失效。
- 读取文章时不返回访问密码的内容，只返回是否设置了密码。

## 目录结构

```text
astrbot_plugin_notion_blog/
├── main.py                 # 插件入口：LLM 工具、权限、删除确认
├── notion_blog/
│   ├── client.py           # Notion 请求、限速、重试
│   ├── errors.py           # 异常类型
│   ├── schema.py           # 列映射、属性读写、查询过滤器
│   ├── site.py             # NotionNext 文章路径、站点刷新
│   └── media.py            # 图片格式识别、下载
├── skills/
│   └── notion-blog/
│       └── SKILL.md        # 随插件提供的技能
├── tests/
│   ├── fakes.py            # 替身 Notion 服务
│   └── test_plugin.py
├── metadata.yaml
├── _conf_schema.json
├── README.md
├── CHANGELOG.md
├── LICENSE
└── logo.png
```

## 测试

测试使用 Python 3.12 标准库，不依赖 AstrBot 和 httpx：

```bash
python -m unittest discover -s tests -t .
```

`tests/fakes.py` 中的替身 Notion 服务按 Notion API 参考文档（版本 `2026-12-01`）的约束校验请求。

## 更新日志

见 [CHANGELOG.md](CHANGELOG.md)。

## 相关链接

- [NotionNext](https://github.com/notionnext-org/NotionNext)
- [Notion API 参考文档](https://developers.notion.com/reference/intro)
- [astrbot_plugin_notion_bridge](https://github.com/Masumeiki/astrbot_plugin_notion_bridge)

## 许可证

[MIT License](LICENSE)
