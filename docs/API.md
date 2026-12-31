# 内容发布检测 API 文档

版本：1.0.0　更新日期：2026-12-30

在内容发布前调用本接口，检测文字、图片、视频是否合规，返回**合规 / 不合规 / 不确定**和理由。

- **接口地址**：`http://172.18.0.130/api/content-publish-audit`
- **在线调试**：`http://172.18.0.130/api/content-publish-audit/docs`
- **数据格式**：JSON，UTF-8
- **鉴权**：当前没有鉴权，仅限内网调用。如果服务方启用了审核密钥，调用审核界面的接口时，请求头要带 `X-Review-Key`

| 接口 | 用途 |
|---|---|
| `POST /api/v1/audits` | 提交检测 |
| `GET /api/v1/audits/{task_id}` | 查询结果 |
| `GET /health` | 健康检查 |

审核界面使用的接口：

| 接口 | 用途 |
|---|---|
| `GET /api/v1/strategy-bindings` | 查看策略关联 |
| `POST /api/v1/strategy-bindings` | 新增策略关联 |
| `PUT /api/v1/strategy-bindings/{id}` | 启用或停用关联 |
| `DELETE /api/v1/strategy-bindings/{id}` | 取消关联 |
| `GET /api/v1/audits` | 检测记录列表 |
| `GET /api/v1/audits/stats` | 检测统计 |
| `GET /api/v1/audits/{task_id}/review` | 审核详情，含原文、图片和违规截图 |
| `POST /api/v1/audits/{task_id}/exemptions` | 人工放行误判的内容，仅管理员 |
| `GET /api/v1/exemptions` | 放行记录 |
| `DELETE /api/v1/exemptions/{id}` | 撤销放行，仅管理员 |

## 1. 调用流程

1. 调用“提交检测”。
2. 返回 `200`：检测已完成，直接读取结论。
3. 返回 `202`：还在检测，保存 `task_id`，每隔 5 到 10 秒调用一次“查询结果”，直到 `status` 为 `completed`。

只有文字和图片时，接口最多等 50 秒，等不到结论就返回 `202`。**只要带视频，就会立即返回 `202`。** `202` 是正常情况，不是失败。

### 平台如何处理结论

按从上到下的顺序判断：

| 返回 | 建议处理 |
|---|---|
| `result` 为 `不合规` | 不发布，把 `reason` 展示给用户或审核人员 |
| `check_failed` 为 `true` | 检测没有全部完成，不要发布。按 `reason` 排查后重新提交 |
| `result` 为 `不确定` | 转人工审核 |
| `result` 为 `合规` | 可以发布 |

被拦的内容如果是误判，审核人员可以人工放行，之后**原样重新提交**就会返回 `合规`。所以平台要允许用户把被拦的内容不做修改再次提交，图片要提交同一个文件，不要重新压缩。

## 2. 提交检测

`POST /api/v1/audits`

### 请求字段

`text`、`images`、`video_urls` 可以单独传，也可以一起传，至少要有一项。用不到的字段不要传。

| 字段 | 类型 | 说明 |
|---|---|---|
| `content_id` | string | 平台自己的内容 ID，最长 128 字符，原样返回。建议传，便于对账 |
| `text` | string | 要检测的文字 |
| `images` | string[] | 图片的 base64，可以带 `data:image/png;base64,` 前缀，也可以不带 |
| `video_urls` | string[] | 视频的 http/https 下载地址，由检测服务下载 |
| `strategy_id` | integer | 审核策略 ID，见下方“审核策略” |
| `strategy_type` | string | 自定义策略适用的内容类型，如 `text,image,video` |
| `strategy_contents` | string | 自定义策略内容，如 `禁止出现二维码` |
| `wait_seconds` | number | 最多等待多少秒再返回，0 到 600。一般不用传；要传的话建议不超过 50，避免中间的网关先超时 |

### 审核策略

三种方式选一种：

| 方式 | 传什么 | 按什么规则检测 |
|---|---|---|
| 默认（推荐） | 三个策略字段都不传 | 审核管理中给文字、图片、视频各自关联的策略；某类没有关联时，用内置规则（涉黄、涉政、暴恐等） |
| 策略 ID | 只传 `strategy_id` | 策略管理中对应的策略，必须存在且已启用 |
| 自定义 | 传 `strategy_type` 和 `strategy_contents` | 请求里写的策略 |

使用策略 ID 或自定义策略时，**只按该策略判断，不会叠加其他策略或内置规则**。`strategy_id` 不能和另外两个字段同时传。

### 限制

| 内容 | 限制 |
|---|---|
| 文字 | 最多 10 万字 |
| 图片数量 | 每次最多 30 张 |
| 图片大小 | 单张原图不超过 20MB，不超过 1 亿像素 |
| 图片格式 | JPG、PNG、BMP、GIF、WebP |
| 长图 | 自动分段检测；特别长的（长宽比约超过 36:1）要先拆开再传 |
| 动图 | 最多抽检 8 帧 |
| 视频数量 | 每次最多 5 个 |
| 视频大小 | 单个不超过 2GB |
| 视频格式 | MP4、MOV、MKV、WebM、AVI、FLV、WMV、MPEG、TS |
| 视频地址 | 必须能直接下载，不支持跳转和 m3u8；所在主机要先由服务方加入允许范围 |

### 示例：文字

```bash
curl -X POST http://172.18.0.130/api/content-publish-audit/api/v1/audits \
  -H "Content-Type: application/json" \
  -d '{"content_id": "article-1001", "text": "周六下午三点，社区图书馆举办读书会，欢迎参加。"}'
```

返回 `200`：

```json
{
  "task_id": "3f0c5b1e9a7d4c62b8e1f04a6d2c9b75",
  "content_id": "article-1001",
  "status": "completed",
  "result": "合规",
  "reason": "内容为社区读书会活动通知，未发现违规内容。",
  "check_failed": false,
  "items": [
    {
      "type": "text",
      "index": 1,
      "video_url": null,
      "result": "合规",
      "reason": "内容为社区读书会活动通知，未发现违规内容。",
      "check_failed": false,
      "violations": [],
      "warnings": []
    }
  ],
  "created_at": "2026-12-30T10:00:00.000000+08:00",
  "finished_at": "2026-12-30T10:00:01.200000+08:00"
}
```

### 示例：图片

把 `test.jpg` 换成自己的图片文件名，命令会自动转成 base64：

```bash
echo "{\"content_id\": \"article-1002\", \"images\": [\"$(base64 < test.jpg | tr -d '\n')\"]}" | \
curl -X POST http://172.18.0.130/api/content-publish-audit/api/v1/audits \
  -H "Content-Type: application/json" -d @-
```

### 示例：视频

```bash
curl -X POST http://172.18.0.130/api/content-publish-audit/api/v1/audits \
  -H "Content-Type: application/json" \
  -d '{"content_id": "article-1003", "video_urls": ["http://172.18.0.169:8204/test.mp4"]}'
```

返回 `202`，此时还没有结论：

```json
{
  "task_id": "b80e20ea09644f89a28154e60a91bbda",
  "content_id": "article-1003",
  "status": "processing",
  "result": null,
  "reason": null,
  "check_failed": false,
  "items": [],
  "created_at": null,
  "finished_at": null
}
```

## 3. 查询结果

`GET /api/v1/audits/{task_id}`

```bash
curl http://172.18.0.130/api/content-publish-audit/api/v1/audits/b80e20ea09644f89a28154e60a91bbda
```

不论是否检测完成都返回 `200`，**以 `status` 为准**。`task_id` 不存在时返回 `404`。

视频不合规时的返回示例：

```json
{
  "task_id": "b80e20ea09644f89a28154e60a91bbda",
  "content_id": "article-1003",
  "status": "completed",
  "result": "不合规",
  "reason": "[视频1] [00:00:06-00:00:08] 画面中出现赌博网站的网址和二维码。",
  "check_failed": false,
  "items": [
    {
      "type": "video",
      "index": 1,
      "video_url": "http://172.18.0.169:8204/test.mp4",
      "result": "不合规",
      "reason": "[00:00:06-00:00:08] 画面中出现赌博网站的网址和二维码。",
      "check_failed": false,
      "violations": [
        {
          "start_seconds": 6.0,
          "end_seconds": 8.0,
          "time": "00:00:06-00:00:08",
          "result": "不合规",
          "reason": "画面中出现赌博网站的网址和二维码。"
        }
      ],
      "warnings": ["视频时长 00:00:14，抽检 15 张画面，间隔约 1.0 秒"]
    }
  ],
  "created_at": "2026-12-30T10:05:00.000000+08:00",
  "finished_at": "2026-12-30T10:05:15.000000+08:00"
}
```

### 返回字段

| 字段 | 说明 |
|---|---|
| `task_id` | 检测任务 ID |
| `content_id` | 提交时传的内容 ID |
| `status` | `processing` 检测中，`completed` 已完成 |
| `result` | 总结论：`合规`、`不合规`、`不确定`；检测中为 `null` |
| `reason` | 总理由，会注明是哪一项内容。合规视频会给出整个视频的内容总结和合规理由；问题较多时理由可能较长，展示时建议折叠 |
| `check_failed` | `true` 表示检测没有全部完成，如文件损坏、模型不可用 |
| `items` | 每段文字、每张图片、每个视频各自的结论 |
| `created_at`、`finished_at` | 提交和完成时间，北京时间，格式如 `2026-12-30T10:00:00+08:00` |

`items` 中的字段：

| 字段 | 说明 |
|---|---|
| `type` | `text`、`image`、`video` |
| `index` | 同类内容中的第几个，从 1 开始 |
| `video_url` | 视频地址，不含 `?` 后面的参数；非视频为 `null` |
| `result`、`reason`、`check_failed` | 该项的结论、理由、是否未检测完 |
| `violations` | 仅视频：有问题的时间段，含起止秒数、结论和理由 |
| `warnings` | 检测范围提示，如视频抽检了多少张画面、音频未检测 |

**总结论的规则**：有一项不合规就是 `不合规`；没有不合规但有一项不确定，就是 `不确定`；全部合规才是 `合规`。

## 4. 审核管理：策略关联

供审核管理页面使用。策略在策略库中创建和修改，这里只设置文字、图片、视频各自使用哪几条。

- 提交检测时不传策略，就按这里的关联检测；某类没有启用的关联时，用内置规则。
- 同一类关联多条时只检测一次，违反任意一条就是不合规。建议每类不超过 5 条。
- 停用或取消关联只影响内容发布检测，不会改动策略库，也不影响其他业务。
- 关联的策略如果在策略库中被停用或删除，这类内容的检测会返回 `503`，停用或取消这条关联后恢复。

可选的策略从策略库查询：

```bash
curl "http://172.18.0.130/api/strategy_manager/api/strategies?strategy_status=on"
```

### 查看关联

`GET /api/v1/strategy-bindings`

可选参数 `content_type`：`text`、`image`、`video`，不传则返回全部。

```bash
curl "http://172.18.0.130/api/content-publish-audit/api/v1/strategy-bindings?content_type=text"
```

返回 `200`：

```json
[
  {
    "id": 1,
    "content_type": "text",
    "strategy_id": 3,
    "enabled": true,
    "strategy_name": "诈骗引流",
    "strategy_status": "on",
    "problem": null
  },
  {
    "id": 2,
    "content_type": "text",
    "strategy_id": 5,
    "enabled": true,
    "strategy_name": "广告用语",
    "strategy_status": "off",
    "problem": "策略已在策略库中停用"
  }
]
```

| 字段 | 说明 |
|---|---|
| `id` | 关联 ID，修改和取消时使用，不是策略 ID |
| `content_type` | 用于哪类内容：`text`、`image`、`video` |
| `strategy_id` | 策略库中的策略 ID |
| `enabled` | 这条关联是否启用 |
| `strategy_name`、`strategy_status` | 策略在策略库中的当前名称和状态，查不到时为 `null` |
| `problem` | 有值表示策略不可用，页面应明显提示；正常为 `null` |

### 新增关联

`POST /api/v1/strategy-bindings`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `content_type` | string | 是 | `text`、`image`、`video` |
| `strategy_id` | integer | 是 | 策略必须已启用，且类型包含这类内容 |
| `enabled` | boolean | 否 | 是否启用，默认 `true`。启用后马上生效 |

```bash
curl -X POST http://172.18.0.130/api/content-publish-audit/api/v1/strategy-bindings \
  -H "Content-Type: application/json" \
  -d '{"content_type": "text", "strategy_id": 3}'
```

成功返回 `201` 和新增的关联，字段同上。一次关联一条，同一类内容不能重复关联同一条策略（返回 `409`）。

### 启用或停用关联

`PUT /api/v1/strategy-bindings/{id}`

```bash
curl -X PUT http://172.18.0.130/api/content-publish-audit/api/v1/strategy-bindings/1 \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

返回 `200` 和修改后的关联。停用时不查询策略库，`strategy_name` 和 `strategy_status` 为 `null`。

### 取消关联

`DELETE /api/v1/strategy-bindings/{id}`

```bash
curl -X DELETE http://172.18.0.130/api/content-publish-audit/api/v1/strategy-bindings/1
```

成功返回 `204`，没有内容。

## 5. 不法信息监控：检测记录

供监控页面使用。检测记录只能查看，不能修改或删除。

### 筛选条件

记录列表和统计都支持，可以组合使用，都不传则查全部：

| 参数 | 说明 |
|---|---|
| `type` | 只看包含这类内容的记录：`text`、`image`、`video`。检测中的记录不会被查出来 |
| `content_id` | 内容 ID，可以只填一部分 |
| `start_date` | 开始日期，北京时间，含当天，如 `2026-12-01` |
| `end_date` | 结束日期，北京时间，含当天 |

### 记录状态

| 状态 | 含义 | 处理 |
|---|---|---|
| `合规` | 没有发现问题 | 无需处理 |
| `不合规` | 发现违规内容 | 查看详情 |
| `不确定` | 模型无法判断 | 人工审核 |
| `检测未完成` | 文件损坏、模型不可用等，没有得出完整结论 | 排查后重新提交 |
| `检测中` | 还没有结果 | 等待 |

“提交检测”和“查询结果”接口中没有 `检测未完成`，对应的是 `result` 为 `不确定` 且 `check_failed` 为 `true`。

### 记录列表

`GET /api/v1/audits`

除上面的筛选条件外，还支持：

| 参数 | 说明 |
|---|---|
| `state` | 按状态筛选，取值见上表 |
| `page` | 第几页，从 1 开始，默认 1 |
| `page_size` | 每页条数，1 到 100，默认 20 |

按提交时间从新到旧排列。用 curl 传中文参数时要用下面的写法：

```bash
curl -G http://172.18.0.130/api/content-publish-audit/api/v1/audits \
  --data-urlencode "state=不合规" \
  -d start_date=2026-12-01 -d end_date=2026-12-31 -d page=1 -d page_size=20
```

返回 `200`：

```json
{
  "total": 126,
  "page": 1,
  "page_size": 20,
  "items": [
    {
      "task_id": "b80e20ea09644f89a28154e60a91bbda",
      "content_id": "article-1003",
      "types": ["text", "video"],
      "state": "不合规",
      "reason": "[视频1] [00:00:06-00:00:08] 画面中出现赌博网站的网址和二维码。",
      "text": "周末活动预告，点击视频查看详情。",
      "created_at": "2026-12-30T10:05:00+08:00",
      "finished_at": "2026-12-30T10:05:15+08:00"
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `total` | 符合条件的总条数，用于分页 |
| `types` | 包含哪些内容；检测中的记录可能只列出文字 |
| `state` | 记录状态 |
| `reason` | 理由的前 200 字，完整内容见审核详情 |
| `text` | 文字原文的前 100 字，没有文字时为 `null` |
| `created_at`、`finished_at` | 提交和完成时间，北京时间；检测中 `finished_at` 为 `null` |

### 统计

`GET /api/v1/audits/stats`

```bash
curl "http://172.18.0.130/api/content-publish-audit/api/v1/audits/stats?start_date=2026-12-01&end_date=2026-12-31"
```

返回 `200`：

```json
{
  "total": 1280,
  "compliant": 1098,
  "non_compliant": 126,
  "uncertain": 40,
  "failed": 12,
  "processing": 4
}
```

依次为总记录、合规、不合规、不确定、检测未完成、检测中。总记录等于后面五项之和。

### 审核详情

`GET /api/v1/audits/{task_id}/review`

```bash
curl http://172.18.0.130/api/content-publish-audit/api/v1/audits/b80e20ea09644f89a28154e60a91bbda/review
```

返回内容与“查询结果”相同，另外多了三个字段：

| 字段 | 说明 |
|---|---|
| `text` | 完整的文字原文 |
| `files` | 可以查看的图片和视频截图。没有留存或已到期时为空数组 |
| `exemptions` | 本记录中目前处于放行状态的素材，字段见“人工放行”。`type`、`index` 对应 `items` |

`files` 中每一项：

```json
{
  "type": "video",
  "index": 1,
  "second": 6.0,
  "time": "00:00:06",
  "url": "/api/content-publish-audit/api/v1/files/12?expires=1798596900&sign=3f6c…",
  "content_type": "image/jpeg",
  "size_bytes": 84213,
  "expires_at": "2027-06-28T10:05:15+08:00"
}
```

| 字段 | 说明 |
|---|---|
| `type`、`index` | 对应 `items` 中的哪张图片或哪个视频 |
| `second`、`time` | 视频截图在第几秒；图片为 `null` |
| `url` | 查看链接，前面加上 `http://172.18.0.130` 就能在浏览器中打开 |
| `expires_at` | 文件到期删除的时间，不是链接失效的时间 |

链接默认 10 分钟后失效，打开时返回 `404`，重新调用本接口就能拿到新链接。请不要保存链接。

### 人工放行

误判的内容由管理员放行，之后提交**完全相同**的内容直接判 `合规`，不再送模型，理由为“人工放行（编号 3）”。

- 只放行选中的那一项，同一次提交的其他内容照常检测。
- 按内容匹配，与 `content_id`、视频地址、使用的策略都无关。文字改动后（首尾空白和换行符写法除外）、图片或视频文件有任何变化，都会重新检测。
- 原记录的结论不变，要重新提交才会通过。放行长期有效，直到撤销。
- `不合规`、`不确定` 可以放行；`合规` 和没有检测完的不可以。

放行和撤销都要带上当前登录用户的令牌，与平台其他页面相同。服务会向登录服务核实是不是管理员，放行人自动记录，不用传。

```bash
curl -X POST http://172.18.0.130/api/content-publish-audit/api/v1/audits/b80e20ea09644f89a28154e60a91bbda/exemptions \
  -H "Authorization: Bearer <登录令牌>" -H "Content-Type: application/json" \
  -d '{"type": "text", "index": 1, "reason": "正常新闻，模型误判"}'
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `type`、`index` | 是 | 要放行的素材，对应 `items` 中的 `type` 和 `index` |
| `reason` | 是 | 放行原因，最多 500 字。只在审核界面显示，不会返回给发布平台 |

成功返回 `201`：

```json
{
  "id": 3,
  "type": "text",
  "index": 1,
  "task_id": "b80e20ea09644f89a28154e60a91bbda",
  "reason": "正常新闻，模型误判",
  "created_by": "admin",
  "created_at": "2026-12-31T10:00:00+08:00",
  "revoked_by": null,
  "revoked_at": null
}
```

**撤销**：`DELETE /api/v1/exemptions/{id}`，同样要带登录令牌，成功返回 `204`。之后再提交会重新检测，已经通过的记录不受影响。

**放行记录**：`GET /api/v1/exemptions`，从新到旧，撤销的也保留。`active=true` 只看生效中的，`active=false` 只看已撤销的，`page`、`page_size` 分页。返回 `total`、`page`、`page_size`、`items`。

## 6. 错误码

出错时返回 `{"detail": "错误原因"}`；`422` 的 `detail` 是列表，会指出哪个字段有问题。

| HTTP 状态码 | 原因 | 处理 |
|---|---|---|
| `400` | 图片不是合法 base64 或超过大小；视频地址不允许；策略不存在、未启用、内容为空，或不适用于所选的内容类型 | 按 `detail` 修改后重新提交 |
| `401` | 人工放行时没有登录或登录已失效；审核密钥不正确（仅在启用密钥时出现） | 重新登录；检查请求头 `X-Review-Key` |
| `403` | 人工放行时，当前用户不是管理员或已停用 | 换管理员操作 |
| `404` | `task_id`、关联 ID 或放行编号不存在，放行已撤销；图片链接已失效 | 检查 ID；重新获取图片链接 |
| `409` | 这类内容已经关联了同一条策略；这份内容已经放行，或不符合放行条件 | 按 `detail` 处理 |
| `413` | 整个请求太大，被网关拒绝 | 减少图片数量，分几次提交 |
| `422` | 字段缺失、类型不对或超过数量限制 | 按 `detail` 修改后重新提交 |
| `500` | 服务内部错误或配置缺失 | 联系服务方 |
| `502` | 策略服务、登录服务或检测服务不可用 | 稍后重试 |
| `503` | 任务过多（同时最多 100 个）、数据库不可用，审核管理中关联的策略已失效，或没有配置人工放行 | 稍后重试；提示策略失效时联系服务方 |
| `504` | 网关等待超时 | 稍后重试；自己传了 `wait_seconds` 的，调到 50 以内 |

文件损坏、视频下载失败这类问题在检测过程中才会发现，**不会返回错误码**，而是返回 `不确定`，并且 `check_failed` 为 `true`。

相同的 `content_id` 重复提交不会去重，每次都会产生新任务。

## 7. 性能参考

速度主要由大模型决定。大模型的显卡由多个业务共用，**其他业务繁忙时会明显变慢，这是正常现象**。

| 内容 | 空闲时 | 繁忙时 | 繁忙时的处理能力 |
|---|---|---|---|
| 文字（350 字以内） | 1 到 2 秒 | 平均 4 到 5 秒，最慢约 16 秒 | 每分钟约 25 条 |
| 普通图片（约 2MB） | 约 3 秒 | 平均约 9 秒，最慢约 18 秒 | 每分钟约 20 张 |
| 超长图（1920 × 28247，约 10MB） | 约 11 秒 | 未测 | 未测 |
| 短视频（14 秒） | 约 15 秒 | 平均约 29 秒，最慢约 36 秒 | 未测 |
| 长视频（12 分钟，640 × 360） | 约 2 分钟 | 未测 | 未测 |

- 超出处理能力的请求会排队。繁忙时同时提交 20 条文字，有一半会先返回 `202`。
- 图片快慢主要看长度，不是文件大小；视频快慢主要看时长和画面复杂程度，最多同时处理 2 个。

### 对接建议

- 调用超时设为 **60 秒以上**，并且必须处理 `202`。
- 同时提交的请求建议不超过 10 个，大批量内容排队提交。
- 单个任务最多处理 30 分钟，超时未完成的部分返回 `不确定`，`check_failed` 为 `true`。

> 以上为 2026 年 12 月 30 日小批量实测的参考值，不作为性能承诺。文字、图片、视频同时提交时会更慢，高清视频尚未测试。详细数据见 [性能说明](PERFORMANCE.md)。

## 8. 检测范围说明

- **视频的声音不检测**，只看画面（包括画面里的字幕）。
- **视频是抽帧检测**：5 分钟以内约每秒 1 张；更长的最多抽约 300 张，间隔会拉大，例如 12 分钟的视频约每 2.5 秒 1 张。短暂出现的画面可能漏检，违规时间的误差约等于抽帧间隔。
- **图片和视频画面会先压缩再检测**，特别小的字可能看不清。
- **结论由大模型给出，可能误判或漏判**，同一内容多次检测的理由也可能不同。理由中的剧名、人名等只是模型推测，不能当作事实。重要内容建议保留人工复核。
- **服务会留存部分内容供人工审核**，到期自动删除：
  - 有问题的图片（不合规、不确定）保存原图 180 天，合规的保存压缩图 7 天。
  - 视频只保存问题时间点的截图 180 天，不保存视频文件。
  - 文字原文、图片指纹（SHA-256）、视频地址（不含参数）、结论和理由作为检测记录保存，不随图片删除。

## 附：Python 调用示例

提交文字和图片，自动处理 `202`。需要先执行 `pip install requests`。

```python
import base64
import time

import requests

BASE = "http://172.18.0.130/api/content-publish-audit/api/v1/audits"


def audit(max_wait=1800, **content):
    """提交检测并等到出结论"""
    resp = requests.post(BASE, json=content, timeout=120)
    if resp.status_code not in (200, 202):
        raise RuntimeError(f"提交失败 {resp.status_code}: {resp.text}")
    data = resp.json()
    deadline = time.time() + max_wait
    while data["status"] != "completed":
        if time.time() > deadline:
            raise TimeoutError(f"等待超时，稍后可用 task_id 查询: {data['task_id']}")
        time.sleep(5)
        resp = requests.get(f"{BASE}/{data['task_id']}", timeout=30)
        resp.raise_for_status()
        data = resp.json()
    return data


with open("test.jpg", "rb") as f:
    image = base64.b64encode(f.read()).decode()

result = audit(content_id="article-1004", text="周六下午三点，社区图书馆举办读书会。", images=[image])
if result["result"] == "不合规":
    print("不发布：", result["reason"])
elif result["check_failed"]:
    print("检测未完成，排查后重新提交：", result["reason"])
elif result["result"] == "不确定":
    print("转人工审核：", result["reason"])
else:
    print("可以发布")
```
