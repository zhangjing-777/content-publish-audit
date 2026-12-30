# 内容发布检测（content-publish-audit）

内容发布平台在用户发布前调用本服务，对文字、图片、视频做内容安全检测，返回 `合规 / 不合规 / 不确定` 和理由。

## 与现有项目的关系

| 能力 | 做法 |
|---|---|
| 检测策略 | 直接调用 `strategy-manager` 的 `GET /api/strategies/{id}` |
| 大模型判断 | 调用 vLLM 上的 Qwen3.6-35B-A3B，`app/prompt.py` 原样拷自该项目，压缩、重试、节流参数也相同 |
| 数据库 | 同一个 OpenGauss，新建 `publish_audit_tasks`、`publish_audit_items` 两张表，不读写其他项目的表 |

没有直接调用现有的 `/cds_url_audit`：它只接收网页 URL、要先经过爬虫截图，并且只返回成功/失败数量，不返回结论和理由。

## 部署

在项目目录新建 `.env`（不要提交到仓库），至少填写：

```
DB_HOST=
DB_PORT=5432
DB_NAME=postgres
DB_USER=
DB_PASSWORD=
LLM_BASE_URL=http://<IP>:<端口>/v1/
LLM_MODEL=Qwen3.6-35B-A3B
LLM_API_KEY=
LLM_ENABLE_THINKING=false
STRATEGY_API_URL=http://<IP>/api/strategy_manager
VIDEO_ALLOWED_HOSTS=
```

`STRATEGY_API_URL` 只填到服务前缀，程序会自动拼 `/api/strategies/{id}`。其他可调参数见 `app/config.py`。

```bash
docker compose up -d --build
```

服务端口 8301，接口文档 `http://<IP>:8301/docs`。启动时自动建表（也可以提前手工执行 `sql/create_tables.sql`）。

- 只能单进程、单副本运行：运行中的任务在进程内存里，启动时会把未完成的任务标为“不确定”。
- 前面如果有 nginx，要调大 `client_max_body_size`（base64 会让图片体积增加约 1/3），`proxy_read_timeout` 要大于 `SYNC_WAIT_SECONDS`（默认 50 秒）。
- 与现有服务一样没有鉴权，请只在内网开放。

## 视频怎么传

平台传视频的 HTTP/HTTPS 地址（`video_urls`），本服务下载到临时文件、抽帧送审，处理完自动删除。

- 必须在 `.env` 的 `VIDEO_ALLOWED_HOSTS` 里写上视频所在的主机，其他主机的地址返回 400。不设白名单，调用方就能借本服务访问其他内网地址。
- 地址要能直接下载，**不支持重定向，也不支持需要登录的页面**。可以用带签名参数的地址；签名只用于下载，不入库、不返回。
- 含视频时是异步检测，签名有效期要留足排队时间，建议 1 小时以上。
- 单个视频默认不超过 2GB，最多同时处理 2 个，临时磁盘（`/tmp`）要留出约 4GB。
- 平台**不需要压缩视频**：送给大模型的是抽出来的画面，每张都会压缩（长边不超过 1280）。
- 请在视频完整上传后再调用检测。

## 接口

### 提交检测 `POST /api/v1/audits`

```json
{
  "content_id": "平台自己的内容ID，可选",
  "text": "用户输入的文字",
  "images": ["<base64，可带 data:image/png;base64, 前缀>"],
  "video_urls": ["http://files.example.com/2026/12/abc.mp4"],
  "strategy_id": 1,
  "wait_seconds": 50
}
```

- `text`、`images`、`video_urls` 至少一项，可以混合。
- 策略三选一：`strategy_id`；或 `strategy_type` + `strategy_contents`；都不传则用内置默认审核规则。**传了策略就只按该策略判断，不再叠加默认规则**（与现有项目一致）。
- `wait_seconds` 是最多同步等待的时间。默认不含视频时等 50 秒，含视频时立即返回。

等待时间内完成返回 `200`；否则返回 `202`，`status` 为 `processing`，之后用 `task_id` 查询。

### 查询结果 `GET /api/v1/audits/{task_id}`

```json
{
  "task_id": "36d0b360c77a46ed920bbf9671cd04e4",
  "content_id": null,
  "status": "completed",
  "result": "不合规",
  "reason": "[图片1] ……",
  "check_failed": false,
  "items": [
    {"type": "text", "index": 1, "video_url": null, "result": "合规", "reason": "……", "check_failed": false, "violations": [], "warnings": []},
    {"type": "image", "index": 1, "video_url": null, "result": "不合规", "reason": "……", "check_failed": false, "violations": [], "warnings": []}
  ],
  "created_at": "2026-12-29T22:05:30",
  "finished_at": "2026-12-29T22:05:33"
}
```

- 总结论：任一项不合规 → 不合规；否则任一项不确定 → 不确定；全部合规 → 合规。
- `check_failed=true`：有内容没检测完（模型不可用、文件损坏、超时等），此时不会给出“合规”，可以重新提交。
- `violations`：仅视频有，列出每段问题的时间，可直接用于播放器跳转：

  ```json
  {"start_seconds": 5.0, "end_seconds": 7.0, "time": "00:00:05-00:00:07", "result": "不合规", "reason": "……"}
  ```

- `warnings`：检测范围提示，例如视频抽帧间隔、音频未检测。

平台侧建议：`合规` 放行，`不合规` 拦截并展示理由，`不确定` 转人工。

## 检测方式和限制

- **文字**：超过 4000 字分段检测，段间重叠 200 字。
- **图片**：超长图切片，动图最多抽 8 帧。
- **视频**：默认每秒抽 1 张画面，每 16 张连续画面作为一组送给模型，让它结合前后文判断。
  - 前后文：相邻组重叠 2 张，并把前面内容的概述带给下一组。
  - 时间：每张画面带序号和时间，模型只回答序号，秒数由程序换算。时间精度等于抽帧间隔（默认约 1 秒）。
  - 最多 300 张：超过约 5 分钟的视频会拉大间隔，**短暂画面可能漏检**，时间也会变粗。可调 `VIDEO_FRAME_INTERVAL`、`VIDEO_MAX_FRAMES`。
  - 大小：每批还受 `LLM_MAX_REQUEST_KB`（默认 900KB）限制，画面复杂时自动减少每批张数（至少 4 张），各批结果合并到同一个 `task_id`。模型网关的上限调大后，把它一起调大，前后文更完整、检测更快。
  - vLLM 的 `--limit-mm-per-prompt` 如果设置过，图片数不能小于 `VIDEO_FRAMES_PER_REQUEST`。
- **视频的音频目前不检测**，现有项目里没有语音识别能力。
- 库里保存文字原文、图片 SHA-256、视频地址（不含参数）、结论和理由，不保存图片内容。

## 测试

测试代码（`tests/`）不在仓库中，只保留在本地。需要本机有 ffmpeg。测试使用临时数据库和模拟的大模型，不会连接真实环境。

```bash
pip install -r requirements-dev.txt
python -m pytest
```
