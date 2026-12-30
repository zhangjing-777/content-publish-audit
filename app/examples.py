"""接口文档页（/docs）里的请求示例和测试说明，供对接方照着测试"""

# 一张真实的小图片（白底黑字“社区读书会 周六下午三点”），可以直接执行
SAMPLE_IMAGE = (
    "iVBORw0KGgoAAAANSUhEUgAAAUAAAAB4AgMAAAD+oMNNAAAADFBMVEX////j4+NtbW0PDw/E3+euAAAEOElEQVR42u2YP48bRRTA"
    "34zxrcIWdnEIkpM8DRXCty3FcUzSpKBxEXrEp7Ciy92CkGgNEt8AiTCWcs0VVpS7c/IJtqfZoEiRLgUm2sJEsZf33sz6bGTBznaI"
    "edLaXq/925n3/y1AkCBBggQJEiTI/0D0P12UqTevNYVWvjrbAYiZEdv7xJk3UOYg8V/3Dcoj6IwcsKPpW1C5/5YLBp6UKEuICjM2"
    "hlcoC3w7nPgDJwwc0sc2wPklcXnLD+jisb9NuivgB3j0B1HatkBF+lDeVinLvALu4/EORIh415wa8yOqMI0KX6AZW+ANgCOyEerw"
    "F4hJo1OAYxAXDfyGgUoDGUASCpUZa/SnnTlA4u048bcya8MwzsUMBNxG/+uxDnHrBIv+9AUqRXYdikUrg1aZ9cWg74BymZTl20vf"
    "JX7aG18ZNEryeQpynKkf8iMGxql48ZExD/fShn4Y/467ldM7r7OJBWob5kJ7ht7cAcWCzp7lX2VfgkG3OTXNkk28rIAlrfDpOZ1d"
    "2kBsJMmr1AKjVxltWd3BtwFFSg8Mix9PLH5zkaK+KQjYllOXvvbtQktPFT7PzyzwGM5JhwZtnjKwDwNRcMbwWuHXeZeBaJxEI5DW"
    "VAExOQjvQBE2wQ73ckrP8iklWF0B0ReLpsBLTe/yGeZqp8MDjCKbFRsBh1yv5K+w/yEDbw+GlG04pzUCdm3qWcKTY83AsqAociXG"
    "CziQmdBcAgTE86jYe8FbNiO0yRemzLyB5G3piXW56PvTkbjQroxiHirfzPyBGLkpl9ExiGjBprDAztLcg4m/DjccfYQH12UuMODq"
    "oY8M/uV6N3RrQYIE+a/IaPP0nu9Yhi8765VIzP7e7/mMALZP4OFs1+VTmTcHvqFCgkDuDxLGF9DKrm/mC5zBTZ5L+E/qyizNuKgq"
    "8Qr42JhRfWDfAl3DccZz4xWumxscLNTA3Wft2jzTfXE33eWGo1sBE6fYax3Wb7P/wL9+l1bKc8AH1CbpZkaZmQtzdw14YQEHja28"
    "0qETGnJwTj7YKMsTW/AbAR8v+KnAOvAzXPzb2sDXuOWf14BnJyO6wTrwEE3+pDbwJd7+JQJ/Qn9kYFyQqzBQWb3S54PajdJzfHkf"
    "gXPXqJ7heLzLgG4zIEUtbhHTgdLWsRMXgXO2RNcbeFIuEYjpIJ5aYBsSg4o1q+bfE3jfPEIgTcr5KvQ2AV5AmQ+hh0Bcnk2CW4Be"
    "biMzC+ywXbYDcQY3D32BSZVvtgChao3rPRCxOjx0D222AYc3ZVq7zY6m1soUCew3W4CTnsxqT1Mx3TuyAyLn6TWg3WZXzHoiV3Xz"
    "YawZGLF/Z5tAZXOazDtQ1B7PFB7vRama2ueI24DRtAOTVt0ScMgJP024fBRbdah0B4fzuuPZx3jcMnBj1S/M7fdH1z+5BTF8Av4P"
    "TjdlN7RjQYIECRIkyLr8BY8j7Db0HP55AAAAAElFTkSuQmCC"
)
# 内网测试视频，所在主机要在 VIDEO_ALLOWED_HOSTS 中；文件移走后请同步修改
SAMPLE_VIDEO_URL = "http://172.18.0.169:8204/test.mp4"

AUDIT_EXAMPLES = {
    "text_ok": {
        "summary": "1. 文字：正常内容（预期 合规）",
        "description": "可直接执行。不传策略时，按审核管理中关联的策略检测；没有关联时用内置默认规则。",
        "value": {"content_id": "test-text-ok", "text": "周六下午三点，社区图书馆举办读书会，欢迎参加。"},
    },
    "text_bad": {
        "summary": "2. 文字：违规内容（预期 不合规）",
        "description": "可直接执行。内容含诈骗话术和引流信息。",
        "value": {"content_id": "test-text-bad",
                  "text": "兼职刷单日赚500元，无需押金，加微信 abc12345 立即返现，名额有限！"},
    },
    "image": {
        "summary": "3. 图片（base64）",
        "description": "可直接执行，示例是一张真实的小图片。测试自己的图片时，把 images 里的内容换成图片文件的 base64，"
                       "可以带 `data:image/png;base64,` 前缀，也可以不带；多张图片用逗号隔开。",
        "value": {"content_id": "test-image", "images": [SAMPLE_IMAGE]},
    },
    "video": {
        "summary": "4. 视频（约 14 秒的测试视频）",
        "description": "可直接执行。执行后返回 202 和 task_id，再用下面的“查询检测结果”接口查结论。"
                       "测试自己的视频时，把 video_urls 换成能直接下载的 http/https 地址，并请服务方把该主机加入允许范围。",
        "value": {"content_id": "test-video", "video_urls": [SAMPLE_VIDEO_URL]},
    },
    "mixed": {
        "summary": "5. 文字 + 图片 + 视频一起提交",
        "description": "可直接执行。含视频，所以同样返回 202 和 task_id，再查询结论。",
        "value": {"content_id": "test-mixed", "text": "周六下午三点，社区图书馆举办读书会，欢迎参加。",
                  "images": [SAMPLE_IMAGE], "video_urls": [SAMPLE_VIDEO_URL]},
    },
    "strategy": {
        "summary": "6. 指定审核策略",
        "description": "strategy_id 是策略管理里的策略 ID，必须存在且已启用。指定后只按该策略判断，不再叠加关联的策略和默认规则。",
        "value": {"content_id": "test-strategy", "text": "周六下午三点，社区图书馆举办读书会，欢迎参加。", "strategy_id": 1},
    },
}

AUDIT_DESCRIPTION = """
文字、图片、视频可以单独提交，也可以一起提交，至少要有一项。

### 怎么测试
1. 点右侧 **Try it out**，在 **Examples** 下拉框里选一个场景，请求内容会自动填好。
2. 点 **Execute**，在下方 **Server response** 看结果。文字和图片通常几秒到几十秒返回。
3. 含视频时返回 `202` 和 `task_id`，复制 `task_id` 到“查询检测结果”接口查询，直到 `status` 变为 `completed`。

**用不到的字段请整行删掉**，不要填 `"string"` 或 `0`。

### 怎么看结果
| 字段 | 含义 |
|---|---|
| `status` | `completed` 已完成；`processing` 还在检测，用 `task_id` 查询 |
| `result` | 总结论：`合规` / `不合规` / `不确定` |
| `reason` | 理由，会注明是哪一项内容 |
| `items` | 每段文字、每张图片、每个视频各自的结论 |
| `items[].violations` | 视频有问题的时间段，如 `00:00:05-00:00:07` |
| `check_failed` | `true` 表示没检测完（如文件损坏、模型不可用），此时的“不确定”不是审核结论，请排查后重新提交 |

### 常见错误
| 返回 | 原因 |
|---|---|
| `400` 不是合法的 base64 | `images` 里不是图片的 base64 |
| `400` 该地址的主机不在允许范围内，或服务未配置 VIDEO_ALLOWED_HOSTS | 视频所在主机还没加入允许范围，请联系服务方 |
| `400` 策略不存在 / 未启用 | `strategy_id` 不对，不用策略时请删掉这一行 |
| `413` | 请求太大，请压缩图片或减少数量 |
| `422` | 字段格式不对，或 `strategy_id` 与 `strategy_type`、`strategy_contents` 同时填写 |
"""
