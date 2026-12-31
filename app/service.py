"""检测编排：拆分素材 → 并发送审 → 汇总结论 → 入库"""
import asyncio
import hashlib
import logging
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple, Union

from fastapi import HTTPException

from app import media
from app.config import settings
from app.database import Database, text_sha256
from app.evidence import Evidence, EvidenceStore
from app.llm import Check, Finding, FramesCheck, LLMAuditor, Strategy, fmt_time, image_budget
from app.schemas import AuditItem, AuditRequest, AuditResponse, Violation
from app.strategy import TYPE_NAMES, fetch_strategy, resolve_bindings

logger = logging.getLogger(__name__)

VIDEO_SUMMARY_TIMEOUT = 60.0  # 生成视频总结的时限（秒）

# (结论, 提示, 问题时间段, 问题截图)
VideoOutcome = Tuple[Check, List[str], List[Violation], List[Tuple[float, bytes]]]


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


MIN_FRAMES_PER_REQUEST = 4  # 再大的画面也要压到一次能放下这么多张，否则看不出前后文


def take_frames(frames: List[Tuple[float, bytes]], budget: int) -> List[Tuple[float, bytes]]:
    """从头取尽量多的连续画面，合计不超过 budget 字节"""
    total, count = 0, 0
    for _, jpeg in frames:
        total += len(jpeg)
        if count and total > budget:
            break
        count += 1
    return frames[:count]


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
    def __init__(self, db: Database, llm: LLMAuditor, evidence: EvidenceStore):
        self.evidence = evidence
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
        strategies, snapshot = await self._choose_strategies(req)

        task_id = uuid.uuid4().hex
        try:
            await self.db.create_task(task_id, req, snapshot)
        except Exception as e:
            logger.error("创建任务失败: %s: %s", type(e).__name__, e)
            raise HTTPException(503, "数据库不可用，请稍后重试")
        task = asyncio.create_task(self._run(task_id, req, images, strategies))
        self.running[task_id] = task
        task.add_done_callback(lambda _: self.running.pop(task_id, None))
        return task_id, task

    async def _choose_strategies(self, req: AuditRequest) -> Tuple[Dict[str, Strategy], Strategy]:
        """返回 (每类内容使用的策略, 入库留痕的快照)。优先级：请求里指定的 > 审核管理关联的 > 内置默认规则"""
        types = [t for t, value in (("text", req.text), ("image", req.images), ("video", req.video_urls)) if value]
        if req.strategy_id is not None:
            strategy = await fetch_strategy(req.strategy_id)
        elif req.strategy_type or req.strategy_contents:
            strategy = Strategy(req.strategy_type, req.strategy_contents)
        else:
            try:
                bindings = [b for b in await self.db.list_bindings() if b["enabled"]]
            except Exception as e:
                logger.error("读取策略关联失败: %s: %s", type(e).__name__, e)
                raise HTTPException(503, "数据库不可用，请稍后重试")
            return await resolve_bindings(bindings, types)
        return {t: strategy for t in types}, strategy

    async def get(self, task_id: str) -> Optional[AuditResponse]:
        return self.unsaved.get(task_id) or await self.db.get_task(task_id)

    # ------------------------------------------------------------ 执行

    async def _run(self, task_id: str, req: AuditRequest, images: List[bytes],
                   strategies: Dict[str, Strategy]) -> AuditResponse:
        # 图片和视频文件的指纹，随明细入库；视频要等下载完才有
        hashes = {("image", i): hashlib.sha256(raw).hexdigest() for i, raw in enumerate(images, 1)}
        jobs = []  # (类型, 序号, video_url, 协程)
        if req.text:
            jobs.append(("text", 1, None, self._unless_exempt(
                "text", text_sha256(req.text), lambda: self._audit_text(req.text, strategies["text"]))))
        for i, raw in enumerate(images, 1):
            jobs.append(("image", i, None, self._unless_exempt(
                "image", hashes["image", i], lambda raw=raw: self._audit_image(raw, strategies["image"]))))
        for i, url in enumerate(req.video_urls, 1):
            jobs.append(("video", i, media.public_url(url), self._audit_video(url, strategies["video"], i, hashes)))

        futures = [asyncio.create_task(job[3]) for job in jobs]
        try:
            await asyncio.wait(futures, timeout=settings.TASK_TIMEOUT_SECONDS)
        finally:
            for f in futures:
                f.cancel()  # 对已完成的没有影响
        outcomes = await asyncio.gather(*futures, return_exceptions=True)

        items = []
        keep: List[Evidence] = []  # 留给审核界面查看的图片和截图
        for (type_, index, video_url, _), outcome in zip(jobs, outcomes):
            warnings: List[str] = []
            violations: List[Violation] = []
            shots: List[Tuple[float, bytes]] = []
            if isinstance(outcome, media.MediaError):
                check = Check("不确定", f"检测未完成：{outcome}", failed=True)
            elif isinstance(outcome, asyncio.CancelledError):
                check = Check("不确定", "检测未完成：处理超时", failed=True)
            elif isinstance(outcome, BaseException):
                logger.error("任务 %s %s%d 异常", task_id, type_, index, exc_info=outcome)
                check = Check("不确定", f"检测未完成：内部错误 {type(outcome).__name__}", failed=True)
            else:
                check, warnings, *rest = outcome
                violations, shots = rest if rest else ([], [])
            items.append(AuditItem(type=type_, index=index, video_url=video_url, result=check.result,
                                   reason=check.reason, check_failed=check.failed,
                                   violations=violations, warnings=warnings))
            if type_ == "image":
                keep.append(Evidence("image", index, check.result, images[index - 1]))
            keep += [Evidence("video", index, check.result, jpeg, second) for second, jpeg in shots]

        total = summarize([
            (TYPE_NAMES[i.type] + ("" if i.type == "text" else str(i.index)),
             Check(i.result, i.reason, i.check_failed)) for i in items
        ])
        resp = AuditResponse(task_id=task_id, content_id=req.content_id, status="completed", result=total.result,
                             reason=total.reason, check_failed=total.failed, items=items)
        # 先存文件再标记完成，审核界面看到结论时图片已经可以查看
        await self.evidence.save(task_id, keep)
        saved = await self._save(resp, hashes)
        logger.info("任务 %s 完成: %s", task_id, total.result)
        return saved

    async def _save(self, resp: AuditResponse, hashes: Dict[Tuple[str, int], str]) -> AuditResponse:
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

    async def _unless_exempt(self, type_: str, sha256: str, audit: Callable[[], Awaitable[tuple]]) -> tuple:
        """人工放行过的内容直接判合规，否则正常检测。只影响这一个素材"""
        try:
            exemption_id = await self.db.find_exemption(type_, sha256)
        except Exception as e:  # 查不到放行记录就照常检测，不能因此放过内容
            logger.error("查询放行记录失败，照常检测: %s: %s", type(e).__name__, e)
            exemption_id = None
        if exemption_id is not None:
            return Check("合规", f"人工放行（编号 {exemption_id}）"), []
        return await audit()

    async def _audit_text(self, text: str, strategy: Strategy) -> Tuple[Check, List[str]]:
        chunks = split_text(text)
        checks = await asyncio.gather(*[self.llm.check_text(c, strategy) for c in chunks])
        labels = [f"第{i}段" if len(chunks) > 1 else "" for i in range(1, len(chunks) + 1)]
        return summarize(list(zip(labels, checks))), []

    async def _audit_image(self, raw: bytes, strategy: Strategy) -> Tuple[Check, List[str]]:
        parts, warnings = await asyncio.to_thread(media.prepare_image, raw, image_budget(strategy))
        checks = await asyncio.gather(*[self.llm.check_image(jpeg, strategy) for _, jpeg in parts])
        return summarize([(label, c) for (label, _), c in zip(parts, checks)]), warnings

    async def _audit_video(self, url: str, strategy: Strategy, index: int,
                           hashes: Dict[Tuple[str, int], str]) -> tuple:
        deadline = time.monotonic() + settings.TASK_TIMEOUT_SECONDS
        async with self._video_jobs:
            with tempfile.TemporaryDirectory(prefix="publish-audit-") as tmp:
                path = await asyncio.to_thread(media.download_video, url, Path(tmp) / "video")
                sha256 = hashes["video", index] = await asyncio.to_thread(media.file_sha256, path)
                return await self._unless_exempt(
                    "video", sha256, lambda: self._audit_video_file(path, strategy, deadline))

    async def _audit_video_file(
            self, path: Path, strategy: Strategy, deadline: float) -> VideoOutcome:
        info = await asyncio.to_thread(media.probe_video, path)
        times, interval = media.frame_times(info.duration)

        warnings = [f"视频时长 {fmt_time(info.duration)}，抽检 {len(times)} 张画面，间隔约 {interval:.1f} 秒"]
        if interval > settings.VIDEO_FRAME_INTERVAL:
            warnings.append(f"视频较长，抽帧间隔已从 {settings.VIDEO_FRAME_INTERVAL:g} 秒拉大，短暂画面可能漏检")
        if info.has_audio:
            warnings.append("视频含有音频，音频内容未检测")

        # 按时间先后分批检测，每批不超过模型网关的请求上限，最后合并成这一个视频的结论。
        # 必须依次进行：后一批要用到前面的内容概述来理解前后文
        findings: List[Finding] = []
        budget = image_budget(strategy)
        cache: Dict[float, Union[bytes, media.MediaError]] = {}
        summary, failed, failures = "", False, 0
        reasons: List[Tuple[str, Check]] = []  # 各批的判断理由，全部合规时返回
        start = 0
        while start < len(times):
            if failures >= 2:  # 连续失败说明模型不可用，不再逐批重试
                findings.append(Finding(times[start], times[-1], "不确定", "检测未完成：大模型连续调用失败，后续画面未检测"))
                break
            window = times[start:start + settings.VIDEO_FRAMES_PER_REQUEST]
            cache = await self._extract(path, window, cache, budget // MIN_FRAMES_PER_REQUEST)
            frames = take_frames([(t, cache[t]) for t in window if isinstance(cache[t], bytes)], budget)
            # 本批处理到哪里：取到的最后一张；后面只剩坏画面时算到窗口末尾
            end = start + len(window)
            if frames and any(t > frames[-1][0] and isinstance(cache[t], bytes) for t in window):
                end = times.index(frames[-1][0]) + 1
            for t in times[start:end]:
                if isinstance(cache[t], media.MediaError):
                    failed = True
                    findings.append(Finding(t, t, "不确定", f"检测未完成：{cache[t]}"))
            if frames:
                async with self._video_slots:
                    check = await self.llm.check_frames(frames, summary, strategy)
                findings += check.findings
                if check.failed:
                    failed, failures = True, failures + 1
                else:
                    summary, failures = check.summary or summary, 0
                    reasons.append((f"{fmt_time(frames[0][0])}-{fmt_time(frames[-1][0])}", Check("合规", check.reason)))
            if end >= len(times):
                break
            # 相邻两批重叠几张，避免动作被切断；一批画面少时只重叠 1 张，否则重复太多
            overlap = min(settings.VIDEO_FRAMES_OVERLAP, len(frames) // 4)
            start = max(start + 1, end - overlap)

        violations = merge_findings(findings, interval)
        if not violations:
            # 各批的概述容易只剩后面的内容，所以多于一批时根据全部批次重新总结
            parts = [(when, c.reason) for when, c in reasons if c.reason]
            detail = parts[0][1] if parts else ""
            if len(reasons) > 1:
                whole = await self._summarize_video(parts, deadline)
                summary, detail = (whole.summary, whole.reason) if whole else ("", "")
            lines = [f"视频内容：{summary}"] if summary else []
            lines.append("合规理由：" + (detail or "各段画面均未发现违规内容"))
            lines.append(f"（共抽检 {len(times)} 张画面，结合前后文判断）")
            return Check("合规", "\n".join(lines)), warnings, [], []
        total = summarize([(v.time, Check(v.result, v.reason)) for v in violations])
        total.failed = failed
        return total, warnings, violations, await self._screenshots(path, times, violations)

    async def _summarize_video(self, parts: List[Tuple[str, str]], deadline: float) -> Optional[FramesCheck]:
        """总结只是说明，限时完成；失败或来不及时放弃，不能影响已经得出的结论"""
        timeout = min(VIDEO_SUMMARY_TIMEOUT, deadline - time.monotonic() - 5)
        if not parts or timeout <= 0:
            return None

        async def run():
            async with self._video_slots:
                return await self.llm.summarize_video(parts)

        try:
            return await asyncio.wait_for(run(), timeout)
        except Exception as e:
            logger.warning("视频总结失败，不影响结论: %s: %s", type(e).__name__, e)
            return None

    async def _screenshots(self, path: Path, times: List[float],
                           violations: List[Violation]) -> List[Tuple[float, bytes]]:
        """截取问题时间段的画面供人工查看：每段最多 3 张（首、中、尾），每个视频最多 30 张"""
        if not settings.EVIDENCE_ENABLED:
            return []
        picks: List[float] = []
        for v in sorted(violations, key=lambda x: x.result != "不合规"):  # 数量有限，优先不合规的
            inside = [t for t in times if v.start_seconds <= t <= v.end_seconds]
            for t in [inside[0], inside[len(inside) // 2], inside[-1]] if inside else []:
                if t not in picks:
                    picks.append(t)
        shots = await self._extract(path, sorted(picks[:30]), {}, settings.IMAGE_MAX_BYTES)
        return [(t, jpeg) for t, jpeg in shots.items() if isinstance(jpeg, bytes)]

    async def _extract(self, path: Path, times: List[float], cache: Dict[float, Union[bytes, media.MediaError]],
                       max_bytes: int) -> Dict[float, Union[bytes, media.MediaError]]:
        """抽取这些时间点的画面，已在 cache 中的不重复抽。抽不出来的，值为 MediaError"""
        async def one(second: float):
            if second in cache:
                return cache[second]
            async with self._extract_slots:
                try:
                    return await asyncio.to_thread(media.extract_frame, path, second, max_bytes)
                except media.MediaError as e:
                    return e

        return dict(zip(times, await asyncio.gather(*[one(t) for t in times])))
