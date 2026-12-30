"""检测编排：拆分素材 → 并发送审 → 汇总结论 → 入库"""
import asyncio
import hashlib
import logging
import tempfile
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException

from app import media
from app.config import settings
from app.database import Database
from app.llm import Check, Finding, LLMAuditor, Strategy, fmt_time
from app.schemas import AuditItem, AuditRequest, AuditResponse, Violation
from app.strategy import fetch_strategy

logger = logging.getLogger(__name__)

TYPE_NAMES = {"text": "文字", "image": "图片", "video": "视频"}


def summarize(checks: List[Tuple[str, Check]]) -> Check:
    """
    汇总多个判断：有一个不合规就是不合规，否则有一个不确定就是不确定，全部合规才是合规。
    理由只列有问题的部分；相同理由合并位置。
    """
    verdicts = {c.result for _, c in checks}
    result = next(v for v in ("不合规", "不确定", "合规") if v in verdicts)
    grouped: "OrderedDict[Tuple[str, str], List[str]]" = OrderedDict()
    for label, c in checks:
        if result == "合规" or c.result != "合规":
            grouped.setdefault((c.result, c.reason), []).append(label)
    # 不合规的理由排在不确定前面
    ordered = sorted(grouped.items(), key=lambda kv: kv[0][0] != "不合规")
    mixed = len({key[0] for key, _ in ordered}) > 1
    lines = []
    for (verdict, reason), labels in ordered:
        where = "、".join(x for x in labels if x)
        if mixed:
            where = f"{where} {verdict}".strip()
        lines.append(f"[{where}] {reason}" if where else reason)
    return Check(result, "\n".join(lines), any(c.failed for _, c in checks))


def split_text(text: str) -> List[str]:
    size, overlap = settings.TEXT_CHUNK_CHARS, settings.TEXT_CHUNK_OVERLAP
    if len(text) <= size:
        return [text]
    return [text[i:i + size] for i in range(0, len(text) - overlap, size - overlap)]


def split_frames(times: List[float]) -> List[List[float]]:
    """把时间点分成连续的若干组，相邻组重叠几张"""
    size, step = settings.VIDEO_FRAMES_PER_REQUEST, settings.VIDEO_FRAMES_PER_REQUEST - settings.VIDEO_FRAMES_OVERLAP
    return [times[i:i + size] for i in range(0, max(1, len(times) - settings.VIDEO_FRAMES_OVERLAP), step)]


def merge_findings(findings: List[Finding], gap: float) -> List[Violation]:
    """按时间排序，并把前后相接、理由相同的合并成一段"""
    merged: List[Finding] = []
    for f in sorted(findings, key=lambda x: (x.start, x.end)):
        same = next((m for m in merged if (m.result, m.reason) == (f.result, f.reason) and f.start <= m.end + gap), None)
        if same:
            same.end = max(same.end, f.end)
        else:
            merged.append(Finding(f.start, f.end, f.result, f.reason))
    out = []
    for f in merged:
        start, end = fmt_time(f.start), fmt_time(f.end)
        out.append(Violation(start_seconds=f.start, end_seconds=f.end, result=f.result, reason=f.reason,
                             time=start if start == end else f"{start}-{end}"))
    return out


class AuditService:
    def __init__(self, db: Database, llm: LLMAuditor):
        self.db = db
        self.llm = llm
        self.running: Dict[str, asyncio.Task] = {}
        self.unsaved: Dict[str, AuditResponse] = {}  # 写库失败的结果，兜底供查询
        # 视频帧最多占用 N-1 个模型并发，给文字和图片留一个，避免长视频堵住同步请求
        self._extract_slots = asyncio.Semaphore(4)  # 同时运行的 ffmpeg 抽帧进程数
        self._video_jobs = asyncio.Semaphore(settings.VIDEO_MAX_CONCURRENCY)
        self._video_slots = asyncio.Semaphore(max(1, settings.LLM_MAX_CONCURRENCY - 1))

    async def submit(self, req: AuditRequest) -> Tuple[str, asyncio.Task]:
        if len(self.running) >= settings.MAX_RUNNING_TASKS:
            raise HTTPException(503, "检测任务过多，请稍后重试")
        images = []
        for i, value in enumerate(req.images, 1):
            try:
                images.append(media.decode_base64_image(value))
            except media.MediaError as e:
                raise HTTPException(400, f"图片{i}: {e}")
        for i, url in enumerate(req.video_urls, 1):
            try:
                media.check_video_url(url)
            except media.MediaError as e:
                raise HTTPException(400, f"视频{i}: {e}")
        strategy = Strategy(req.strategy_type, req.strategy_contents)
        if req.strategy_id is not None:
            strategy = await fetch_strategy(req.strategy_id)

        task_id = uuid.uuid4().hex
        try:
            await self.db.create_task(task_id, req, strategy)
        except Exception as e:
            logger.error("创建任务失败: %s: %s", type(e).__name__, e)
            raise HTTPException(503, "数据库不可用，请稍后重试")
        task = asyncio.create_task(self._run(task_id, req, images, strategy))
        self.running[task_id] = task
        task.add_done_callback(lambda _: self.running.pop(task_id, None))
        return task_id, task

    async def get(self, task_id: str) -> Optional[AuditResponse]:
        return self.unsaved.get(task_id) or await self.db.get_task(task_id)

    # ------------------------------------------------------------ 执行

    async def _run(self, task_id: str, req: AuditRequest, images: List[bytes], strategy: Strategy) -> AuditResponse:
        jobs = []  # (类型, 序号, video_url, 协程)
        if req.text:
            jobs.append(("text", 1, None, self._audit_text(req.text, strategy)))
        for i, raw in enumerate(images, 1):
            jobs.append(("image", i, None, self._audit_image(raw, strategy)))
        for i, url in enumerate(req.video_urls, 1):
            jobs.append(("video", i, media.public_url(url), self._audit_video(url, strategy)))

        futures = [asyncio.create_task(job[3]) for job in jobs]
        try:
            await asyncio.wait(futures, timeout=settings.TASK_TIMEOUT_SECONDS)
        finally:
            for f in futures:
                f.cancel()  # 对已完成的没有影响
        outcomes = await asyncio.gather(*futures, return_exceptions=True)

        items = []
        for (type_, index, video_url, _), outcome in zip(jobs, outcomes):
            warnings: List[str] = []
            violations: List[Violation] = []
            if isinstance(outcome, media.MediaError):
                check = Check("不确定", f"检测未完成：{outcome}", failed=True)
            elif isinstance(outcome, asyncio.CancelledError):
                check = Check("不确定", "检测未完成：处理超时", failed=True)
            elif isinstance(outcome, BaseException):
                logger.error("任务 %s %s%d 异常", task_id, type_, index, exc_info=outcome)
                check = Check("不确定", f"检测未完成：内部错误 {type(outcome).__name__}", failed=True)
            else:
                check, warnings, *rest = outcome
                violations = rest[0] if rest else []
            items.append(AuditItem(type=type_, index=index, video_url=video_url, result=check.result,
                                   reason=check.reason, check_failed=check.failed,
                                   violations=violations, warnings=warnings))

        total = summarize([
            (TYPE_NAMES[i.type] + ("" if i.type == "text" else str(i.index)),
             Check(i.result, i.reason, i.check_failed)) for i in items
        ])
        resp = AuditResponse(task_id=task_id, content_id=req.content_id, status="completed", result=total.result,
                             reason=total.reason, check_failed=total.failed, items=items)
        hashes = {i: hashlib.sha256(raw).hexdigest() for i, raw in enumerate(images, 1)}
        saved = await self._save(resp, hashes)
        logger.info("任务 %s 完成: %s", task_id, total.result)
        return saved

    async def _save(self, resp: AuditResponse, hashes: Dict[int, str]) -> AuditResponse:
        for attempt in range(1, 4):
            try:
                await self.db.finish_task(resp, hashes)
                break
            except Exception as e:
                logger.error("任务 %s 写库失败 (%d/3): %s: %s", resp.task_id, attempt, type(e).__name__, e)
                if attempt == 3:
                    self.unsaved[resp.task_id] = resp
                    return resp
                await asyncio.sleep(attempt)
        try:
            return await self.db.get_task(resp.task_id) or resp  # 带上数据库里的时间
        except Exception:
            return resp

    async def _audit_text(self, text: str, strategy: Strategy) -> Tuple[Check, List[str]]:
        chunks = split_text(text)
        checks = await asyncio.gather(*[self.llm.check_text(c, strategy) for c in chunks])
        labels = [f"第{i}段" if len(chunks) > 1 else "" for i in range(1, len(chunks) + 1)]
        return summarize(list(zip(labels, checks))), []

    async def _audit_image(self, raw: bytes, strategy: Strategy) -> Tuple[Check, List[str]]:
        parts, warnings = await asyncio.to_thread(media.prepare_image, raw)
        checks = await asyncio.gather(*[self.llm.check_image(jpeg, strategy) for _, jpeg in parts])
        return summarize([(label, c) for (label, _), c in zip(parts, checks)]), warnings

    async def _audit_video(self, url: str, strategy: Strategy) -> Tuple[Check, List[str], List[Violation]]:
        async with self._video_jobs:
            with tempfile.TemporaryDirectory(prefix="publish-audit-") as tmp:
                path = await asyncio.to_thread(media.download_video, url, Path(tmp) / "video")
                return await self._audit_video_file(path, strategy)

    async def _audit_video_file(
            self, path: Path, strategy: Strategy) -> Tuple[Check, List[str], List[Violation]]:
        info = await asyncio.to_thread(media.probe_video, path)
        times, interval = media.frame_times(info.duration)

        warnings = [f"视频时长 {fmt_time(info.duration)}，抽检 {len(times)} 张画面，间隔约 {interval:.1f} 秒"]
        if interval > settings.VIDEO_FRAME_INTERVAL:
            warnings.append(f"视频较长，抽帧间隔已从 {settings.VIDEO_FRAME_INTERVAL:g} 秒拉大，短暂画面可能漏检")
        if info.has_audio:
            warnings.append("视频含有音频，音频内容未检测")

        # 各组按时间先后依次检测：后一组要用到前一组的内容概述来理解前后文
        findings: List[Finding] = []
        cache: Dict[float, bytes] = {}
        summary, failed, failures = "", False, 0
        reasons: List[Tuple[str, Check]] = []  # 各组的判断理由，全部合规时返回
        for group in split_frames(times):
            if failures >= 2:  # 连续失败说明模型不可用，不再逐组重试
                findings.append(Finding(group[0], times[-1], "不确定", "检测未完成：大模型连续调用失败，后续画面未检测"))
                break
            frames, bad = await self._extract(path, group, cache)
            cache = dict(frames)
            if bad:
                failed = True
                findings += [Finding(t, t, "不确定", reason) for t, reason in bad]
            if not frames:
                continue
            async with self._video_slots:
                check = await self.llm.check_frames(frames, summary, strategy)
            findings += check.findings
            if check.failed:
                failed, failures = True, failures + 1
            else:
                summary, failures = check.summary or summary, 0
                reasons.append((f"{fmt_time(frames[0][0])}-{fmt_time(frames[-1][0])}", Check("合规", check.reason)))

        violations = merge_findings(findings, interval)
        if not violations:
            lines = [f"视频内容：{summary}"] if summary else []
            detail = summarize([r for r in reasons if r[1].reason]).reason if any(r[1].reason for r in reasons) else ""
            lines.append("合规理由：" + ("\n" if "\n" in detail else "") + (detail or "未发现违规内容"))
            lines.append(f"（共抽检 {len(times)} 张画面，结合前后文判断）")
            return Check("合规", "\n".join(lines)), warnings, []
        total = summarize([(v.time, Check(v.result, v.reason)) for v in violations])
        total.failed = failed
        return total, warnings, violations

    async def _extract(self, path: Path, times: List[float], cache: Dict[float, bytes]):
        """抽取一组画面。返回 ([(秒, jpeg)], [(秒, 失败原因)])"""
        async def one(second: float) -> bytes:
            if second in cache:
                return cache[second]
            async with self._extract_slots:
                return await asyncio.to_thread(media.extract_frame, path, second)

        results = await asyncio.gather(*[one(t) for t in times], return_exceptions=True)
        frames, bad = [], []
        for t, r in zip(times, results):
            if isinstance(r, media.MediaError):
                bad.append((t, f"检测未完成：{r}"))
            elif isinstance(r, BaseException):
                raise r
            else:
                frames.append((t, r))
        return frames, bad
