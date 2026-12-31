#!/usr/bin/env python3
"""
内容发布检测压测脚本：依次跑 文字、图片、大图、混合 四轮，输出每档并发的成功率和耗时。

只用标准库，Python 3.7+ 即可运行，不改动服务。会产生真实的检测任务和数据库记录
（content_id 以 loadtest- 开头），并占用大模型，请在没人用的时候跑。

vLLM 会缓存处理过的内容，重复请求会偏快，所以每次请求的文字和图片都是随机的。
（审核规则那段提示词每次都相同，会命中缓存，这和线上真实情况一致。）

  python3 scripts/load_test.py
  python3 scripts/load_test.py --rounds text --text-levels 1,5
"""
import argparse
import base64
import io
import json
import math
import os
import random
import runpy
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import zlib
from collections import Counter
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    Image = None  # 可选，只用于把 --image 指定的图每次裁得略有不同

DEFAULT_URL = "http://100.97.75.81/api/content-publish-audit"
PLACES = ["社区图书馆", "城东体育馆", "滨江公园", "老街茶馆", "科技馆", "市民中心", "郊外果园", "学校礼堂", "湖边步道", "手工作坊"]
TIMES = ["周一上午", "周三晚上", "周五下午", "周六清晨", "周日中午", "月底", "下周", "节假日期间", "傍晚", "午休时间"]
EVENTS = ["读书分享会", "羽毛球友谊赛", "摄影展", "亲子烘焙课", "植物观察活动", "旧物交换市集", "健康讲座", "合唱排练", "徒步活动", "木工体验"]
DETAILS = ["现场准备了茶水和点心", "需要提前十分钟签到", "建议穿舒适的鞋子", "孩子需要家长陪同", "活动结束后会合影留念", "请自带水杯",
           "下雨的话会改到室内", "欢迎第一次来的朋友", "上次来了很多老邻居", "志愿者会在门口引导", "场地不大，请注意安全", "材料由主办方统一准备"]
FEELINGS = ["大家聊得很开心", "收获比想象中多", "气氛很轻松", "学到了不少小技巧", "期待下一次再见", "照片拍得特别好看", "节奏安排得刚刚好"]
STOP_BELOW = 0.8   # 某一档成功率低于它，就不再继续加并发

# 压测内网地址，不走系统代理
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method, url, body=None, timeout=150):
    """返回 (状态码, JSON)；网络错误时状态码为 0"""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw).get("detail")
        except (ValueError, AttributeError):
            detail = raw[:100]
        return e.code, {"detail": detail}
    except (OSError, ValueError) as e:  # 连接失败、超时、返回的不是 JSON
        return 0, {"detail": "{}: {}".format(type(e).__name__, e)}


def random_text():
    """随机拼一段 80 到 300 字左右的正常内容；开头带随机编号，保证从第一个字起就不同"""
    parts = ["编号{}。".format(random.randrange(10 ** 8))]
    for _ in range(random.randint(2, 6)):
        parts.append("{}在{}有一场{}，{}，{}，共{}人参加，{}。".format(
            random.choice(TIMES), random.choice(PLACES), random.choice(EVENTS), *random.sample(DETAILS, 2),
            random.randint(5, 300), random.choice(FEELINGS)))
    return "".join(parts)


def encode_png(w, h, rows, level):
    """rows 是逐行的 RGB 像素数据"""
    raw = b"".join(b"\x00" + row for row in rows)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, level)) + chunk(b"IEND", b""))


def random_image():
    """1600x1200 的随机色块图。模型处理图片的开销主要取决于分辨率，和常见照片相当"""
    w, h, block = 1600, 1200, 40
    rows = []
    for _ in range(h // block):
        rows += [b"".join(os.urandom(3) * block for _ in range(w // block))] * block
    return encode_png(w, h, rows, 1)


def random_big_image(megabytes):
    """接近指定大小的随机噪点图，压缩不掉，体积就是像素数据的大小"""
    side = int(math.sqrt(megabytes * 1024 * 1024 * 0.995 / 3))
    return encode_png(side, side, (os.urandom(side * 3) for _ in range(side)), 0)


def vary(raw):
    """把图片四边随机裁掉一点，使画面内容每次不同；补齐到原来的大小，上传量不变"""
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = img.size
    dx, dy = max(1, w // 30), max(1, h // 30)
    img = img.crop((random.randint(0, dx), random.randint(0, dy), w - random.randint(0, dx), h - random.randint(0, dy)))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=95)
    return buf.getvalue().ljust(len(raw), b"\0")


def load_images(path):
    """path 是一张图片或一个图片文件夹"""
    p = Path(path)
    files = sorted(f for f in p.iterdir() if f.is_file() and not f.name.startswith(".")) if p.is_dir() else [p]
    if not files:
        raise OSError("文件夹是空的")
    return [f.read_bytes() for f in files]


class Result:
    def __init__(self, seconds, ok, queued=False, error=""):
        self.seconds, self.ok, self.queued, self.error = seconds, ok, queued, error


def audit(base, body, max_wait):
    """提交一次检测并等到出结论（返回 202 时自动轮询），耗时按用户实际等待计算"""
    start = time.monotonic()
    code, data = http("POST", base + "/api/v1/audits", body)
    queued = code == 202
    while code in (200, 202) and data.get("status") != "completed":
        if time.monotonic() - start > max_wait:
            return Result(time.monotonic() - start, False, queued, "超过 {} 秒仍未完成".format(max_wait))
        time.sleep(1)
        code, data = http("GET", "{}/api/v1/audits/{}".format(base, data["task_id"]))
    seconds = time.monotonic() - start
    if code != 200:
        return Result(seconds, False, queued, "HTTP {}: {}".format(code or "无响应", str(data.get("detail"))[:100]))
    if data.get("check_failed"):
        return Result(seconds, False, queued, "检测未完成: " + (data.get("reason") or "")[:100])
    return Result(seconds, True, queued)


def run_level(concurrency, total, job):
    """concurrency 个线程一共执行 total 次 job(序号)，返回 (结果列表, 总耗时)"""
    results, lock, counter = [], threading.Lock(), iter(range(1, total + 1))

    def worker():
        while True:
            with lock:
                n = next(counter, None)
            if n is None:
                return
            r = job(n)
            with lock:
                results.append(r)
                print("\r    进度 {}/{}".format(len(results), total), end="", file=sys.stderr, flush=True)

    start = time.monotonic()
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("\r" + " " * 30 + "\r", end="", file=sys.stderr, flush=True)
    return results, time.monotonic() - start


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)]


HEADERS = ["场景", "并发", "请求数", "成功率", "排队(202)", "平均(秒)", "P95(秒)", "最慢(秒)", "每秒完成"]


def summarize(name, concurrency, results, elapsed):
    ok = [r.seconds for r in results if r.ok]
    row = {
        "场景": name, "并发": concurrency, "请求数": len(results),
        "成功率": "{:.0%}".format(len(ok) / len(results)) if results else "-",
        "排队(202)": sum(r.queued for r in results),
        # 耗时只统计成功的请求，失败的往往很快返回，混进来会让结果显得更好
        "平均(秒)": "{:.1f}".format(sum(ok) / len(ok)) if ok else "-",
        "P95(秒)": "{:.1f}".format(percentile(ok, 0.95)) if ok else "-",
        "最慢(秒)": "{:.1f}".format(max(ok)) if ok else "-",
        "每秒完成": "{:.2f}".format(len(ok) / elapsed) if elapsed else "-",
    }
    print("  并发 {}: 成功率 {}, 平均 {} 秒, 最慢 {} 秒, 每秒完成 {}".format(
        concurrency, row["成功率"], row["平均(秒)"], row["最慢(秒)"], row["每秒完成"]))
    for error, count in Counter(r.error for r in results if not r.ok).most_common(3):
        print("    失败 {} 次: {}".format(count, error))
    return row


def width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def print_table(rows):
    table = [HEADERS] + [[str(r[h]) for h in HEADERS] for r in rows]
    widths = [max(width(line[i]) for line in table) for i in range(len(HEADERS))]
    for n, line in enumerate(table):
        print("  ".join(cell + " " * (w - width(cell)) for cell, w in zip(line, widths)))
        if n == 0:
            print("  ".join("-" * w for w in widths))


def levels(value):
    try:
        out = [int(x) for x in value.split(",") if x.strip()]
    except ValueError:
        out = []
    if not out or min(out) < 1 or max(out) > 200:
        raise argparse.ArgumentTypeError("应为逗号分隔的并发数，如 1,5,10，每个在 1 到 200 之间")
    return out


def main():
    p = argparse.ArgumentParser(description="内容发布检测压测", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--url", default=DEFAULT_URL, help="服务地址")
    p.add_argument("--rounds", default="text,image,bigimage,mixed", help="要跑的轮次")
    p.add_argument("--text-levels", type=levels, default="1,5,10,20,30", help="文字轮的并发档位")
    p.add_argument("--image-levels", type=levels, default="1,5,10", help="图片轮的并发档位")
    p.add_argument("--big-levels", type=levels, default="1,2,3", help="大图轮的并发档位")
    p.add_argument("--big-mb", type=int, default=50, help="大图轮自动生成的图片大小（MB）")
    p.add_argument("--big-image", help="大图轮用的图片文件或文件夹；不填则每次生成 --big-mb 大小的随机图")
    p.add_argument("--mixed-level", type=int, default=5, help="混合轮中文字请求的并发数")
    p.add_argument("--requests", type=int, default=20, help="每档至少发多少个请求（并发更高时自动加到并发数的 2 倍）")
    p.add_argument("--image", help="压测用的图片文件或文件夹；不填则每次生成随机图片")
    p.add_argument("--video", help="混合轮用的视频地址，多个用逗号隔开；不填则用文档页示例里的测试视频")
    p.add_argument("--videos", type=int, default=2, help="混合轮中同时持续检测的视频数")
    p.add_argument("--strategy-id", type=int, help="指定审核策略，不填用默认规则")
    p.add_argument("--max-wait", type=int, default=600, help="单个请求最多等多少秒")
    p.add_argument("--output", help="把结果另存为 JSON 文件")
    args = p.parse_args()

    base = args.url.rstrip("/")
    rounds = [r.strip() for r in args.rounds.split(",") if r.strip()]
    if not rounds or set(rounds) - {"text", "image", "bigimage", "mixed"}:
        p.error("--rounds 只能是 text、image、bigimage、mixed 的组合")
    if args.requests < 1 or args.mixed_level < 1 or args.videos < 1 or args.big_mb < 1:
        p.error("请求数、并发数和视频数都要大于 0")

    video = args.video
    if "mixed" in rounds and not video:
        sample_file = Path(__file__).resolve().parent.parent / "app" / "examples.py"
        video = runpy.run_path(str(sample_file)).get("SAMPLE_VIDEO_URL") if sample_file.exists() else None
    notes = []

    def image_source(path, generate):
        """返回一个函数，每次调用给出一张不同的图片"""
        if not path:
            return generate
        try:
            pool = load_images(path)
            if Image:
                vary(pool[0])  # 提前确认图片能打开
        except Exception as e:
            p.error("图片读取失败 {}: {}".format(path, e))
        if Image:
            return lambda: vary(random.choice(pool))
        notes.append("没有安装 Pillow，{} 只能原样重复发送，会命中模型缓存，结果偏快。"
                     "可以不指定图片（自动随机生成），或 pip install Pillow".format(path))
        return lambda: random.choice(pool)

    next_image = image_source(args.image if "image" in rounds else None, random_image)
    next_big = image_source(args.big_image if "bigimage" in rounds else None, lambda: random_big_image(args.big_mb))
    if "mixed" in rounds and not video:
        p.error("请用 --video 指定视频地址")

    code, data = http("GET", base + "/health", timeout=15)
    if code != 200:
        sys.exit("服务不可用，未开始压测。{}/health 返回 {}: {}".format(base, code or "无响应", data.get("detail")))

    run_id = "loadtest-" + time.strftime("%Y%m%d%H%M%S")
    print("服务: {}\n本次标识: {}".format(base, run_id))

    def body(kind, tag, n, **content):
        out = dict(content, content_id="{}-{}-{}-{}".format(run_id, kind, tag, n))
        if args.strategy_id is not None:
            out["strategy_id"] = args.strategy_id
        return out

    def text_job(tag):
        return lambda n: audit(base, body("text", tag, n, text=random_text()), args.max_wait)

    def image_job(tag):
        return lambda n: audit(base, body("image", tag, n, images=[base64.b64encode(next_image()).decode()]), args.max_wait)

    def big_job(tag):
        return lambda n: audit(base, body("bigimage", tag, n, images=[base64.b64encode(next_big()).decode()]), args.max_wait)

    rows = []

    def ramp(name, steps, make_job, least=args.requests):
        for c in steps:
            results, elapsed = run_level(c, max(least, c * 2), make_job(c))
            rows.append(summarize(name, c, results, elapsed))
            if sum(r.ok for r in results) / len(results) < STOP_BELOW:
                notes.append("{}并发 {} 时成功率低于 {:.0%}，没有继续加并发".format(name, c, STOP_BELOW))
                break

    try:
        if "text" in rounds:
            print("\n第一轮：文字")
            ramp("文字", args.text_levels, text_job)
        if "image" in rounds:
            print("\n第二轮：图片" + ("" if args.image else "（随机生成 1600x1200）"))
            ramp("图片", args.image_levels, image_job)
        if "bigimage" in rounds:
            print("\n第三轮：大图（{}，每档请求较少；同时可另开窗口用 docker stats 看内存）".format(
                args.big_image or "随机生成约 {}MB".format(args.big_mb)))
            ramp("大图", args.big_levels, big_job, least=min(args.requests, 5))
        if "mixed" in rounds:
            c = args.mixed_level
            print("\n第四轮：混合（先测没有视频时的文字，再测同时有 {} 个视频时的文字）".format(args.videos))
            results, elapsed = run_level(c, max(args.requests, c * 2), text_job("base"))
            rows.append(summarize("文字(无视频)", c, results, elapsed))

            stop, video_results, lock = threading.Event(), [], threading.Lock()

            def video_worker(w):
                n = 0
                while not stop.is_set():  # 一个检测完接着提交下一个，保证压测期间一直有视频
                    n += 1
                    r = audit(base, body("video", w, n, video_urls=[random.choice(video.split(",")).strip()]), args.max_wait)
                    with lock:
                        video_results.append(r)
                    if not r.ok:
                        stop.wait(2)

            start = time.monotonic()
            workers = [threading.Thread(target=video_worker, args=(w,), daemon=True) for w in range(args.videos)]
            for w in workers:
                w.start()
            time.sleep(2)
            results, elapsed = run_level(c, max(args.requests, c * 2), text_job("mixed"))
            rows.append(summarize("文字(有视频)", c, results, elapsed))
            stop.set()
            print("  等待剩余视频检测完……")
            for w in workers:
                w.join()
            rows.append(summarize("视频", args.videos, video_results, time.monotonic() - start))
            if len(video.split(",")) == 1:
                notes.append("视频一直是同一个，会命中模型缓存，视频那一行偏快；可用 --video 地址1,地址2 指定多个视频")
            if not any(r.ok for r in video_results):
                notes.append("视频全部失败，“有视频”那一行不能说明问题，请先解决视频报错")
    except KeyboardInterrupt:
        notes.append("手动中断，下面只有已完成的档位；已提交的任务仍会在服务端跑完")

    if rows:
        print("\n========== 汇总 ==========")
        print_table(rows)
    for note in notes:
        print("注意: " + note)
    print("\n耗时只统计成功的请求，包含排队时间。成功 = 检测完成且 check_failed 为 false。")
    print("本次产生的记录 content_id 以 {}- 开头。".format(run_id))
    if args.output:
        Path(args.output).write_text(json.dumps({"run_id": run_id, "url": base, "rows": rows, "notes": notes},
                                                ensure_ascii=False, indent=2), encoding="utf-8")
        print("结果已保存到 " + args.output)


if __name__ == "__main__":
    main()
