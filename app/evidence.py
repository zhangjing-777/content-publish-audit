"""
审核留存：把图片和视频违规截图存到本地目录，供审核界面查看，到期自动清理。

- 有问题的图片（不合规、不确定）存原图，合规的只存压缩图；视频只存问题时间点的截图，不存视频本身
- 数据库只记相对路径，换磁盘或服务器时搬走整个目录、改 EVIDENCE_DIR 即可
- 留存失败（磁盘满、无权限等）只记日志，不影响检测结论
"""
import asyncio
import hashlib
import hmac
import io
import logging
import secrets
import shutil
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageOps

from app import media
from app.config import settings
from app.database import Database

logger = logging.getLogger(__name__)

CLEANUP_INTERVAL = 24 * 3600
_LINK_SECRET = secrets.token_bytes(32)  # 只用来给临时链接签名，每次启动自动生成；重启后旧链接失效，重新获取即可
# 浏览器能直接显示的格式才存原图；类型由 Pillow 识别，不相信调用方的说法
ORIGINAL_TYPES = {"JPEG": ("jpg", "image/jpeg"), "MPO": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"),
                  "GIF": ("gif", "image/gif"), "WEBP": ("webp", "image/webp"), "BMP": ("bmp", "image/bmp")}


@dataclass
class Evidence:
    item_type: str            # image / video
    item_index: int
    result: str
    data: bytes               # 图片为原始文件，视频为截图 JPEG
    second: Optional[float] = None  # 视频截图所在的秒数


def _preview(img: Image.Image) -> bytes:
    """合规图片的压缩图：只限制短边，长图里的文字仍能看清"""
    img = media._flatten(ImageOps.exif_transpose(img))
    ratio = min(1.0, 1080 / min(img.size), 65000 / max(img.size))  # JPEG 单边最大 65535
    if ratio < 1:
        img = media._scale(img, ratio)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=75, optimize=True)
    return buf.getvalue()


def _prepare(e: Evidence) -> Optional[Tuple[str, str, bytes]]:
    """返回 (扩展名, 类型, 内容)；无法识别的图片返回 None"""
    if e.item_type == "video":
        return "jpg", "image/jpeg", e.data
    try:
        img = Image.open(io.BytesIO(e.data))
        if e.result != "合规" and img.format in ORIGINAL_TYPES:
            return (*ORIGINAL_TYPES[img.format], e.data)
        if img.width * img.height > media.MAX_PIXELS:
            return None
        return "jpg", "image/jpeg", _preview(img)
    except Exception as ex:
        logger.warning("图片无法识别，不留存: %s", type(ex).__name__)
        return None


class EvidenceStore:
    def __init__(self, db: Database):
        self.db = db
        self.root = Path(settings.EVIDENCE_PATH).resolve()
        self._stopping = asyncio.Event()

    def _has_space(self) -> bool:
        self.root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.root).free / 1024 ** 3
        if free < settings.EVIDENCE_MIN_FREE_GB:
            logger.error("留存目录剩余空间 %.1fGB，低于 %gGB，已暂停留存（检测不受影响）", free, settings.EVIDENCE_MIN_FREE_GB)
            return False
        return True

    def _locate(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if self.root not in path.parents:
            raise ValueError("路径不在留存目录内")
        return path

    def _write(self, relative: str, data: bytes):
        path = self._locate(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.write_bytes(data)
        except OSError:
            path.unlink(missing_ok=True)  # 不留下写了一半的文件
            raise

    async def save(self, task_id: str, items: List[Evidence]):
        if not settings.EVIDENCE_ENABLED:
            return
        for e in items:
            try:
                if not await asyncio.to_thread(self._has_space):
                    return
                prepared = await asyncio.to_thread(_prepare, e)
                if not prepared:
                    continue
                ext, content_type, data = prepared
                suffix = f"-{int(e.second * 1000)}" if e.second is not None else ""
                relative = f"{date.today():%Y/%m/%d}/{task_id}/{e.item_type}-{e.item_index}{suffix}.{ext}"
                days = settings.EVIDENCE_KEEP_DAYS_OK if e.result == "合规" else settings.EVIDENCE_KEEP_DAYS_BAD
                # 先写库再写文件：中途退出最多留下一条没有文件的记录，不会有永远清理不到的文件
                file_id = await self.db.add_file(task_id, e.item_type, e.item_index, e.second, relative,
                                                 content_type, len(data), days)
                try:
                    await asyncio.to_thread(self._write, relative, data)
                except Exception:
                    await self.db.delete_file(file_id)
                    raise
            except Exception as ex:
                logger.error("任务 %s %s%d 留存失败: %s: %s", task_id, e.item_type, e.item_index, type(ex).__name__, ex)

    # ------------------------------------------------------------ 临时链接

    @staticmethod
    def _sign(file_id: int, expires: int) -> str:
        return hmac.new(_LINK_SECRET, f"file:{file_id}:{expires}".encode(),
                        hashlib.sha256).hexdigest()

    def link(self, file_id: int) -> str:
        expires = int(time.time()) + settings.EVIDENCE_LINK_SECONDS
        return f"/api/v1/files/{file_id}?expires={expires}&sign={self._sign(file_id, expires)}"

    async def open(self, file_id: int, expires: int, sign: str) -> Optional[Tuple[Path, str]]:
        """链接有效且文件还在时返回 (路径, 类型)，否则返回 None"""
        if expires < time.time() \
                or not hmac.compare_digest(self._sign(file_id, expires).encode(), sign.encode()):
            return None
        row = await self.db.get_file(file_id)
        path = self._locate(row["path"]) if row else None
        return (path, row["content_type"]) if path and path.is_file() else None

    # ------------------------------------------------------------ 到期清理

    def _remove(self, relative: str):
        path = self._locate(relative)
        path.unlink(missing_ok=True)
        for parent in list(path.parents)[:4]:  # 任务/日/月/年，空了才删
            if parent == self.root:
                break
            try:
                parent.rmdir()
            except OSError:
                break

    async def cleanup(self) -> int:
        """删除到期的文件；检测记录和文字结论保留"""
        removed = last_id = 0
        while rows := await self.db.expired_files(last_id):
            for row in rows:
                if self._stopping.is_set():
                    return removed
                last_id = row["id"]
                try:
                    await asyncio.to_thread(self._remove, row["path"])
                    await self.db.delete_file(row["id"])
                    removed += 1
                except Exception as e:  # 留着记录，下次再清理
                    logger.error("清理文件 %s 失败: %s: %s", row["path"], type(e).__name__, e)
        return removed

    async def cleanup_forever(self):
        while not self._stopping.is_set():
            try:
                removed = await self.cleanup()
                if removed:
                    logger.info("已清理 %d 个到期的留存文件", removed)
            except Exception as e:
                logger.error("清理留存文件失败: %s: %s", type(e).__name__, e)
            try:
                await asyncio.wait_for(self._stopping.wait(), CLEANUP_INTERVAL)
            except asyncio.TimeoutError:
                pass

    def stop(self):
        """通知清理任务做完手头这一个就退出。不用 cancel()：取消正在执行的数据库操作时信号可能丢失，服务会停不下来"""
        self._stopping.set()
