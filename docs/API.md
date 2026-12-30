# 内容发布检测 API 文档

版本：1.0.0　更新日期：2026-12-30

在内容发布前调用本接口，检测文字、图片、视频是否合规，返回**合规 / 不合规 / 不确定**和理由。

- **接口地址**：`http://172.18.0.130/api/content-publish-audit`
- **在线调试**：`http://172.18.0.130/api/content-publish-audit/docs`
- **数据格式**：JSON，UTF-8
- **鉴权**：当前没有鉴权，仅限内网调用

| 接口 | 用途 |
|---|---|
| `POST /api/v1/audits` | 提交检测 |
| `GET /api/v1/audits/{task_id}` | 查询结果 |
| `GET /health` | 健康检查 |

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
| `reason` | 总理由，会注明是哪一项内容。长视频的理由可能很长，展示时建议折叠 |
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

## 4. 错误码

出错时返回 `{"detail": "错误原因"}`；`422` 的 `detail` 是列表，会指出哪个字段有问题。

| HTTP 状态码 | 原因 | 处理 |
|---|---|---|
| `400` | 图片不是合法 base64 或超过大小；视频地址不允许；策略不存在、未启用或内容为空 | 按 `detail` 修改后重新提交 |
| `404` | `task_id` 不存在 | 检查 `task_id` |
| `413` | 整个请求太大，被网关拒绝 | 减少图片数量，分几次提交 |
| `422` | 字段缺失、类型不对或超过数量限制 | 按 `detail` 修改后重新提交 |
| `500` | 服务内部错误或配置缺失 | 联系服务方 |
| `502` | 策略服务或检测服务不可用 | 稍后重试 |
| `503` | 任务过多（同时最多 100 个）、数据库不可用，或审核管理中关联的策略已失效 | 稍后重试；提示策略失效时联系服务方 |
| `504` | 网关等待超时 | 稍后重试；自己传了 `wait_seconds` 的，调到 50 以内 |

文件损坏、视频下载失败这类问题在检测过程中才会发现，**不会返回错误码**，而是返回 `不确定`，并且 `check_failed` 为 `true`。

相同的 `content_id` 重复提交不会去重，每次都会产生新任务。

## 5. 性能参考

**文字和普通图片通常几秒内返回，视频通常需要几十秒到几分钟。** 处理能力由大模型决定，请求超过处理能力时会排队，耗时变长。

| 内容 | 单个请求耗时 | 处理能力 |
|---|---|---|
| 文字（100 到 350 字） | 约 1 秒 | 每分钟约 80 条 |
| 普通图片（约 2MB） | 约 3 秒 | 每分钟约 50 张 |
| 超长图（1920 × 28247，约 10MB） | 约 11 秒 | 每分钟约 6 张 |
| 短视频（14 秒） | 约 15 秒 | 未测 |
| 长视频（12 分钟，640 × 360） | 约 2 分钟 | 未测 |

- **图片快慢主要看长度，不是文件大小。** 长图会分成多段逐段检测，上面那张分成了 9 段。
- **视频快慢主要看时长和画面复杂程度。** 最多同时处理 2 个视频，其余排队。
- **并发越高，等待越久。** 普通图片同时提交 10 张时，平均约 9 秒，最慢约 16 秒；上面的超长图同时提交 10 张时，平均约 77 秒，多数会先返回 `202`。

### 对接建议

- 调用超时设为 **60 秒以上**，并且必须处理 `202`。
- 大批量内容分批提交，不要一次全部发出。
- 单个任务最多处理 30 分钟，超时未完成的部分返回 `不确定`，`check_failed` 为 `true`。

> 以上为 2026 年 12 月 30 日在当前环境小批量实测的参考值，每种内容单独测试，不作为性能承诺。文字、图片、视频同时提交时会互相占用处理能力，实际会更慢。高清视频尚未测试，预计比上表慢。

## 6. 检测范围说明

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
