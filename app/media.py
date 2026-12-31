"""图片预处理、视频下载与抽帧。这里都是同步函数，由 service 放到线程里执行。"""
import base64
import binascii
import hashlib
import io
import json
import logging
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

import httpx
from PIL import Image, ImageOps

from app.config import settings

logger = logging.getLogger(__name__)

MAX_PIXELS = 100_000_000   # 防止解压炸弹
LONG_IMAGE_RATIO = 3       # 长宽比超过它就切片，否则整体缩小后文字看不清
MAX_SLICES = 20
MAX_ANIMATION_FRAMES = 8

# 只允许真正的视频容器。HLS/concat 这类“播放列表”格式可以引用别的本地文件或网址，必须禁掉
FFMPEG_INPUT_OPTS = [
    "-protocol_whitelist", "file",
    "-format_whitelist", "mov,mp4,matroska,webm,avi,flv,asf,mpeg,mpegts",
]


class MediaError(Exception):
    """素材本身有问题，message 可直接展示给调用方"""


# ---------------------------------------------------------------- 图片

def decode_base64_image(value: str) -> bytes:
    if value.lstrip()[:5].lower() == "data:":
        _, sep, value = value.partition(",")
        if not sep:
            raise MediaError("data URL 格式不正确")
    limit = settings.IMAGE_MAX_UPLOAD_MB * 1024 * 1024
    value = "".join(value.split())
    if len(value) > limit * 4 / 3 + 4:
        raise MediaError(f"图片超过 {settings.IMAGE_MAX_UPLOAD_MB}MB")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise MediaError("不是合法的 base64")
    if not raw:
        raise MediaError("图片内容为空")
    return raw


def _flatten(img: Image.Image) -> Image.Image:
    """透明图铺白底再转 RGB（直接 convert 会变黑底，黑字就看不见了）"""
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img.convert("RGB")


def _compress(img: Image.Image, max_side: int, max_bytes: int) -> bytes:
    """缩到 max_side 以内并压到 max_bytes 以内：先降质量，仍放不下再逐步缩小尺寸"""
    long_side = max(img.size)
    if long_side > max_side:
        img = _scale(img, max_side / long_side)
    max_bytes = min(max_bytes, settings.IMAGE_MAX_BYTES)
    qualities = [settings.IMAGE_JPEG_QUALITY, 70, 60]
    while True:
        for quality in qualities:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes or max(img.size) < 200:
                return data
        img, qualities = _scale(img, 0.85), [60]


def _scale(img: Image.Image, ratio: float) -> Image.Image:
    return img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)


def _slice(img: Image.Image) -> List[Image.Image]:
    """超长图切成多片，相邻片重叠 10%，避免文字正好被切断"""
    short, long = min(img.size), max(img.size)
    if long <= short * LONG_IMAGE_RATIO or long <= settings.IMAGE_MAX_LONG_SIDE:
        return [img]
    vertical = img.height >= img.width
    size = min(long, max(short * 2, 1000))
    step = int(size * 0.9)
    starts = list(range(0, long - size, step)) + [long - size]
    if len(starts) > MAX_SLICES:
        raise MediaError(f"图片过长（{img.width}x{img.height}），请拆分后上传")
    return [
        img.crop((0, s, img.width, s + size) if vertical else (s, 0, s + size, img.height))
        for s in starts
    ]


def prepare_image(raw: bytes, max_bytes: int = settings.IMAGE_MAX_BYTES) -> Tuple[List[Tuple[str, bytes]], List[str]]:
    """
    把一张图片变成要送审的若干张 JPEG。
    返回 ([(位置说明, jpeg)], warnings)；普通图片只有一项，位置说明为空。
    """
    try:
        img = Image.open(io.BytesIO(raw))
        if img.width * img.height > MAX_PIXELS:
            raise MediaError(f"图片像素过大（{img.width}x{img.height}）")

        warnings = []
        total = getattr(img, "n_frames", 1)
        # MPO 是手机拍的多视角 JPEG，不是动图
        if total > 1 and img.format != "MPO":
            count = min(total, MAX_ANIMATION_FRAMES)
            picks = sorted({round(i * (total - 1) / (count - 1)) for i in range(count)})
            if count < total:
                warnings.append(f"动图共 {total} 帧，抽检了 {count} 帧")
        else:
            picks = [0]

        out = []
        for n in picks:
            img.seek(n)
            frame = _flatten(ImageOps.exif_transpose(img))
            slices = _slice(frame)
            for i, part in enumerate(slices, 1):
                label = "".join([
                    f"第{n + 1}帧" if len(picks) > 1 else "",
                    f"第{i}段" if len(slices) > 1 else "",
                ])
                out.append((label, _compress(part, settings.IMAGE_MAX_LONG_SIDE, max_bytes)))
        return out, warnings
    except MediaError:
        raise
    except Exception as e:
        raise MediaError(f"图片无法解析: {type(e).__name__}")


# ---------------------------------------------------------------- 视频

def check_video_url(url: str) -> None:
    """只接受白名单主机上的 http/https 地址"""
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        raise MediaError("地址格式不正确")
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise MediaError("只支持 http/https 地址")
    if parsed.userinfo:
        raise MediaError("地址中不能包含用户名或密码")
    allowed = settings.video_allowed_hosts
    if not allowed:
        raise MediaError("服务未配置 VIDEO_ALLOWED_HOSTS，暂不支持视频检测")
    port = parsed.port or {"http": 80, "https": 443}[parsed.scheme]
    if parsed.host not in allowed and f"{parsed.host}:{port}" not in allowed:
        raise MediaError("该地址的主机不在允许范围内")


def public_url(url: str) -> str:
    """去掉参数部分再入库和返回，签名地址的参数等同于凭证"""
    return url.split("?", 1)[0].split("#", 1)[0]


def download_video(url: str, dest: Path) -> Path:
    """流式下载到临时文件。不跟随重定向，否则可以绕过主机白名单"""
    limit = settings.VIDEO_MAX_MB * 1024 * 1024
    deadline = time.monotonic() + settings.VIDEO_DOWNLOAD_TIMEOUT
    size = 0
    try:
        with httpx.stream("GET", url, timeout=30, follow_redirects=False) as resp:
            if resp.status_code != 200:
                raise MediaError(f"视频下载失败: HTTP {resp.status_code}")
            with open(dest, "wb") as f:
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise MediaError(f"视频超过 {settings.VIDEO_MAX_MB}MB")
                    if time.monotonic() > deadline:
                        raise MediaError("视频下载超时")
                    f.write(chunk)
    except httpx.HTTPError as e:
        raise MediaError(f"视频下载失败: {type(e).__name__}")
    return dest


def file_sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@dataclass
class VideoInfo:
    duration: float
    has_audio: bool


def _run(cmd: List[str], timeout: float) -> bytes:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MediaError("视频处理超时")
    if proc.returncode != 0:
        logger.warning("%s 失败: %s", cmd[0], proc.stderr.decode("utf-8", "replace")[-500:])
        raise MediaError("视频无法解析（文件损坏、未传完或格式不支持）")
    return proc.stdout


def probe_video(path: Path) -> VideoInfo:
    out = _run(
        ["ffprobe", "-v", "error", *FFMPEG_INPUT_OPTS,
         "-show_entries", "format=duration:stream=codec_type,duration:stream_disposition=attached_pic",
         "-of", "json", f"file:{path}"],
        timeout=60,
    )
    data = json.loads(out)
    streams = data.get("streams", [])
    videos = [s for s in streams
              if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
    if not videos:
        raise MediaError("文件中没有视频画面")
    # 优先用画面轨的时长（音频可能比画面长）
    duration = 0.0
    for value in (videos[0].get("duration"), data.get("format", {}).get("duration")):
        try:
            duration = float(value)
        except (TypeError, ValueError):
            continue
        if duration > 0:
            break
    if duration <= 0:
        raise MediaError("无法获取视频时长")
    return VideoInfo(duration, any(s.get("codec_type") == "audio" for s in streams))


def frame_times(duration: float) -> Tuple[List[float], float]:
    """均匀取帧时间点，覆盖首尾。返回 (时间点, 实际间隔)"""
    interval = max(settings.VIDEO_FRAME_INTERVAL, duration / (settings.VIDEO_MAX_FRAMES - 1))
    end = max(0.0, duration - 0.2)  # 正好取结尾时往往解不出画面
    times = []
    t = 0.0
    while t < end and len(times) < settings.VIDEO_MAX_FRAMES - 1:
        times.append(round(t, 3))
        t += interval
    if not times or end - times[-1] > 0.5:
        times.append(round(end, 3))
    return times, interval


def extract_frame(path: Path, second: float, max_bytes: int) -> bytes:
    side = settings.VIDEO_FRAME_LONG_SIDE
    source = ["-ss", f"{second:.3f}", "-i", f"file:{path}", "-map", "0:V:0",
              "-vf", f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease"]
    base = ["ffmpeg", "-v", "error", "-nostdin", *FFMPEG_INPUT_OPTS]
    raw = _run([*base, *source, "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1"], timeout=120)
    if not raw:
        # 低帧率视频（如录屏）的最后一帧可能早于该时间点：从前一个关键帧解码到结尾，取最后一帧
        with tempfile.TemporaryDirectory(prefix="publish-audit-") as tmp:
            last = Path(tmp) / "last.png"
            _run([*base, "-noaccurate_seek", *source, "-update", "1", "-y", str(last)], timeout=120)
            raw = last.read_bytes() if last.exists() else b""
    if not raw:
        raise MediaError("该时间点没有画面")
    return _compress(Image.open(io.BytesIO(raw)).convert("RGB"), side, max_bytes)
