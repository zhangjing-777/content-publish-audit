# 内容发布检测（content-publish-audit）

内容发布平台在用户发布前调用本服务，对文字、图片、视频做内容安全检测，返回 `合规 / 不合规 / 不确定` 和理由。

## 与现有项目的关系

| 能力 | 做法 |
|---|---|
| 检测策略 | 直接调用 `strategy-manager` 的 `GET /api/strategies/{id}` |
| 大模型判断 | 调用 vLLM 上的 Qwen3.6-35B-A3B，`app/prompt.py` 原样拷自该项目，压缩、重试、节流参数也相同 |
| 数据库 | 同一个 OpenGauss，新建 `publish_audit_tasks`、`publish_audit_items`、`publish_audit_files`、`publish_audit_strategy_bindings`、`publish_audit_exemptions` 五张表，不读写其他项目的表 |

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
ACCOUNT_API_URL=http://<IP>/api/account_manager
VIDEO_ALLOWED_HOSTS=
EVIDENCE_DIR=./evidence
```

`STRATEGY_API_URL` 只填到服务前缀，程序会自动拼 `/api/strategies/{id}`。`ACCOUNT_API_URL` 是登录服务的前缀，人工放行时用来核实管理员身份，不填就不能放行，其他功能不受影响。其他可调参数见 `app/config.py`。

```bash
docker compose up -d --build
```

服务端口 8301，接口文档 `http://<IP>:8301/docs`。启动时自动建表（也可以提前手工执行 `sql/create_tables.sql`）。

- 只能单进程、单副本运行：运行中的任务在进程内存里，启动时会把未完成的任务标为“不确定”。
- 前面如果有 nginx，要调大 `client_max_body_size`（base64 会让图片体积增加约 1/3），`proxy_read_timeout` 要大于 `SYNC_WAIT_SECONDS`（默认 50 秒）。
- 默认没有鉴权，请只在内网开放。需要限制时可在 `.env` 配置 `REVIEW_API_KEY`，审核界面的接口（记录列表、统计、审核详情、策略关联）就要带密钥，检测接口不受影响。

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
- 策略三选一：`strategy_id`；或 `strategy_type` + `strategy_contents`；都不传则按审核管理中关联的策略，没有关联的内容类型用内置默认规则。**传了策略就只按该策略判断，不再叠加默认规则**（与现有项目一致）。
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

## 审核界面接口

字段说明见接口文档页 `/docs`。

### 审核管理：策略关联

策略在策略库（strategy-manager）里创建和修改，这里只给文字、图片、视频各自选用哪几条。

| 接口 | 用途 |
|---|---|
| `GET /api/v1/strategy-bindings` | 查看关联，可用 `?content_type=text` 筛选 |
| `POST /api/v1/strategy-bindings` | 新增关联：`{"content_type": "text", "strategy_id": 1}` |
| `PUT /api/v1/strategy-bindings/{id}` | 启用或停用：`{"enabled": false}` |
| `DELETE /api/v1/strategy-bindings/{id}` | 取消关联，不会删除策略 |

- 可选的策略列表直接调用策略库的 `GET /api/strategies`。只能关联已启用、且类型包含该内容的策略。
- 检测请求没有指定策略时，按这里的关联检测；某类没有启用的关联时用内置默认规则。
- 同一类关联多条时合成一次检测，违反任意一条就是不合规。条数太多会影响判断，建议每类不超过 5 条。
- 关联的策略在策略库被停用或删除后，**该类内容的检测会返回 503**，不会悄悄少检一条。列表里的 `problem` 会说明原因，停用或取消这条关联即可恢复。
- 修改策略库里的策略，会影响所有关联了它的业务。

### 不法信息监控：记录和统计

| 接口 | 用途 |
|---|---|
| `GET /api/v1/audits` | 记录列表，从新到旧。`state` 按状态筛选，`page`、`page_size`（最多 100）分页 |
| `GET /api/v1/audits/stats` | 总记录、合规、不合规、不确定、检测未完成、检测中的数量 |
| `GET /api/v1/audits/{task_id}/review` | 单条详情，见“审核留存” |

列表和统计都支持这些筛选：`type`（text / image / video）、`content_id`（可只填一部分）、`start_date`、`end_date`（北京时间，含当天）。

`检测未完成` 从 `不确定` 中单独分出来：它是文件或模型出错，应重新提交，不是转人工。

### 不法信息监控：人工放行

模型误判时，管理员对记录里的某一项放行，之后原样再提交就直接合规，不再送模型。

| 接口 | 用途 |
|---|---|
| `POST /api/v1/audits/{task_id}/exemptions` | 放行：`{"type": "text", "index": 1, "reason": "误判"}` |
| `GET /api/v1/exemptions` | 放行记录，`active=true` 只看生效中的 |
| `DELETE /api/v1/exemptions/{id}` | 撤销，记录保留 |

- 放行和撤销要带登录令牌 `Authorization: Bearer ...`，由登录服务（account_manager）核实管理员身份。
- 按文件或文字的 SHA-256 匹配，内容改动就重新检测。平台如果重新压缩图片，就匹配不上。
- 视频指纹从本功能上线后才开始保存，更早的视频记录要重新提交一次才能放行。
- 查询放行记录出错时照常检测，不会放过内容。

## 审核留存

供审核界面查看有问题的内容。文件存在服务器目录里，数据库表 `publish_audit_files` 只记位置。

| 内容 | 存什么 | 保留 |
|---|---|---|
| 不合规、不确定的图片 | 原图 | 180 天 |
| 合规的图片 | 压缩图 | 7 天 |
| 不合规、不确定的视频 | 问题时间点的截图，每段最多 3 张，每个视频最多 30 张 | 180 天 |
| 合规的视频 | 不存 | - |

- **存放位置**：`.env` 的 `EVIDENCE_DIR`，默认是项目目录下的 `./evidence`。
- **换磁盘或服务器**：停服务，把整个目录搬到新位置，修改 `EVIDENCE_DIR`，再 `docker compose up -d`。数据库不用改。
- **到期清理**：启动时和之后每 24 小时各清理一次，只删文件，检测记录和文字结论保留。
- **磁盘保护**：剩余空间低于 `EVIDENCE_MIN_FREE_GB`（默认 5）就暂停留存并记录错误日志，检测照常。
- 其他可调参数：`EVIDENCE_KEEP_DAYS_BAD`、`EVIDENCE_KEEP_DAYS_OK`、`EVIDENCE_LINK_SECONDS`、`EVIDENCE_ENABLED`。

### 审核详情 `GET /api/v1/audits/{task_id}/review`

默认直接调用。如果 `.env` 配置了 `REVIEW_API_KEY`（至少 16 位），请求头要带上 `X-Review-Key`，这时应由审核界面的后端调用，不要把密钥放进浏览器。

返回内容在“查询结果”的基础上，多了文字原文 `text` 和文件列表 `files`：

```json
{"type": "video", "index": 1, "second": 6.0, "time": "00:00:06",
 "url": "/api/content-publish-audit/api/v1/files/12?expires=1767089400&sign=……",
 "content_type": "image/jpeg", "size_bytes": 84213, "expires_at": "2027-06-28T10:05:15+08:00"}
```

`url` 前面加上主机名就能直接放进 `<img>`，默认 10 分钟后失效，失效后重新调用本接口。服务重启后旧链接也会失效。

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
- 库里保存文字原文、图片 SHA-256、视频地址（不含参数）、结论和理由；图片和违规截图存在目录里，见“审核留存”。

## 压测

`scripts/load_test.py` 依次跑文字、图片、50MB 大图、混合四轮，输出每档并发的成功率和耗时。只用标准库，不改动服务，但会占用大模型并产生 `loadtest-` 开头的真实记录，请在没人用的时候跑。

```bash
python3 scripts/load_test.py
```

图片超过 20MB 时，要先在 `.env` 中调大 `IMAGE_MAX_UPLOAD_MB`，否则大图轮会返回 400。

每次请求的文字和图片都随机生成，避免命中 vLLM 缓存使结果偏快。`--image` 可指定自己的图片或文件夹（需要 Pillow 才能每次做细微变化）。

常用参数：`--rounds text` 只跑一轮，`--text-levels 1,5,10` 改并发档位，`--output result.json` 保存结果，`-h` 查看全部。

## 测试

测试代码（`tests/`）不在仓库中，只保留在本地。需要本机有 ffmpeg。测试使用临时数据库和模拟的大模型，不会连接真实环境。

```bash
pip install -r requirements-dev.txt
python -m pytest
```
