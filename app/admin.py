"""审核界面用的接口：记录列表、统计、审核详情、人工放行、策略关联"""
import asyncio
import hmac
import logging
from datetime import date
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from psycopg.errors import UniqueViolation

from app.account import require_admin
from app.config import settings
from app.database import Database
from app.llm import fmt_time
from app.schemas import (AuditList, AuditState, AuditStats, BindingCreate, BindingUpdate, ContentType, Exemption,
                         ExemptionCreate, ExemptionList, ReviewFile, ReviewResponse, StrategyBinding)
from app.strategy import TYPE_NAMES, get_strategy, get_usable_strategy, supports


logger = logging.getLogger(__name__)


async def check_key(x_review_key: Annotated[
        Optional[str], Header(description="仅在服务配置了 REVIEW_API_KEY 时需要")] = None):
    if settings.REVIEW_API_KEY and not hmac.compare_digest(
            (x_review_key or "").encode(), settings.REVIEW_API_KEY.encode()):
        raise HTTPException(401, "审核密钥不正确")


router = APIRouter(prefix="/api/v1", dependencies=[Depends(check_key)])


def _db(request: Request) -> Database:
    return request.app.state.service.db


# ---------------------------------------------------------------- 不法信息监控

class Filters:
    """列表和统计共用的筛选条件"""
    def __init__(self,
                 type: Annotated[Optional[ContentType], Query(description="只看包含这类内容的记录")] = None,
                 content_id: Annotated[Optional[str], Query(max_length=128, description="内容 ID，支持只填一部分")] = None,
                 start_date: Annotated[Optional[date], Query(description="开始日期（北京时间），含当天，如 2026-12-01")] = None,
                 end_date: Annotated[Optional[date], Query(description="结束日期（北京时间），含当天")] = None):
        if start_date and end_date and start_date > end_date:
            raise HTTPException(422, "开始日期不能晚于结束日期")
        self.type, self.content_id = type, content_id
        self.start_date, self.end_date = start_date, end_date


@router.get("/audits/stats", response_model=AuditStats, summary="检测统计")
async def audit_stats(request: Request, filters: Annotated[Filters, Depends()]):
    """总记录 = 合规 + 不合规 + 不确定 + 检测未完成 + 检测中。筛选条件与检测记录列表相同。"""
    counts = await _db(request).count_by_state(filters)
    return AuditStats(total=sum(counts.values()), compliant=counts.get("合规", 0),
                      non_compliant=counts.get("不合规", 0), uncertain=counts.get("不确定", 0),
                      failed=counts.get("检测未完成", 0), processing=counts.get("检测中", 0))


@router.get("/audits", response_model=AuditList, summary="检测记录列表")
async def list_audits(request: Request, filters: Annotated[Filters, Depends()],
                      state: Annotated[Optional[AuditState], Query(description="按状态筛选")] = None,
                      page: Annotated[int, Query(ge=1, le=100000)] = 1,
                      page_size: Annotated[int, Query(ge=1, le=100)] = 20):
    """按提交时间从新到旧。记录只能查看，不能修改或删除。"""
    total, items = await _db(request).list_tasks(filters, state, page, page_size)
    return AuditList(total=total, page=page, page_size=page_size, items=items)


@router.get("/audits/{task_id}/review", response_model=ReviewResponse, summary="审核详情（含原文、图片和违规截图）")
async def review_audit(task_id: str, request: Request):
    """供审核界面使用。返回的图片链接是临时的，过期后重新调用即可。"""
    service = request.app.state.service
    result = await service.get(task_id)
    if result is None:
        raise HTTPException(404, "任务不存在")
    text, rows = await service.db.get_review_info(task_id)
    files = [ReviewFile(type=r["item_type"], index=r["item_index"], second=r["second"],
                        time=None if r["second"] is None else fmt_time(r["second"]),
                        url=request.app.root_path + service.evidence.link(r["id"]), content_type=r["content_type"],
                        size_bytes=r["size_bytes"], expires_at=r["expires_at"]) for r in rows]
    return ReviewResponse(**result.model_dump(), text=text, files=files,
                          exemptions=await service.db.task_exemptions(task_id))


# ---------------------------------------------------------------- 不法信息监控：人工放行

Admin = Annotated[str, Depends(require_admin)]


@router.post("/audits/{task_id}/exemptions", response_model=Exemption, status_code=201, summary="人工放行（仅管理员）")
async def create_exemption(task_id: str, body: ExemptionCreate, request: Request, admin: Admin):
    """
    对误判的一个素材放行。之后提交内容完全相同的素材，直接判合规，不再送模型；改动过的会重新检测。
    原记录的结论不变，客户需要重新提交才能通过。
    """
    db = _db(request)
    task = await db.get_task(task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    item = next((i for i in task.items if (i.type, i.index) == (body.type, body.index)), None)
    if item is None:
        raise HTTPException(404, "检测还没完成" if task.status == "processing" else "这条记录里没有这个素材")
    if item.result == "合规":
        raise HTTPException(409, "这个素材已经是合规，不需要放行")
    if item.result == "不确定" and item.check_failed:
        raise HTTPException(409, "这个素材没有检测完，请重新提交检测，不能放行")
    sha256 = (await db.item_hashes(task_id)).get((body.type, body.index))
    if not sha256:
        raise HTTPException(409, "这条记录没有保存视频指纹，请重新提交一次这个视频，再对新记录放行")
    if await db.find_exemption(body.type, sha256) is not None:
        raise HTTPException(409, "这份内容已经放行过了")
    row = await db.add_exemption(body.type, sha256, task_id, body.index, body.reason, admin)
    logger.info("人工放行: 编号 %s 任务 %s %s%d 操作人 %s", row["id"], task_id, body.type, body.index, admin)
    return row


@router.get("/exemptions", response_model=ExemptionList, summary="放行记录")
async def list_exemptions(request: Request,
                          active: Annotated[Optional[bool], Query(description="true 只看生效中的，false 只看已撤销的")] = None,
                          page: Annotated[int, Query(ge=1, le=100000)] = 1,
                          page_size: Annotated[int, Query(ge=1, le=100)] = 20):
    """按放行时间从新到旧，撤销的也保留。"""
    total, items = await _db(request).list_exemptions(active, page, page_size)
    return ExemptionList(total=total, page=page, page_size=page_size, items=items)


@router.delete("/exemptions/{exemption_id}", status_code=204, summary="撤销放行（仅管理员）")
async def revoke_exemption(exemption_id: Annotated[int, Path(ge=1, le=2 ** 63 - 1)], request: Request, admin: Admin):
    """撤销后，同样的内容再提交会重新检测。之前已经通过的记录不受影响。"""
    if not await _db(request).revoke_exemption(exemption_id, admin):
        raise HTTPException(404, "放行记录不存在或已撤销")
    logger.info("撤销放行: 编号 %d 操作人 %s", exemption_id, admin)


# ---------------------------------------------------------------- 审核管理：策略关联

@router.get("/strategy-bindings", response_model=List[StrategyBinding], summary="查看策略关联")
async def list_bindings(request: Request, content_type: Annotated[Optional[ContentType], Query()] = None):
    """返回每条关联和策略当前的名称、状态。problem 有值说明这条策略不可用，要尽快处理。"""
    rows = [r for r in await _db(request).list_bindings() if content_type in (None, r["content_type"])]
    ids = sorted({r["strategy_id"] for r in rows})
    found = dict(zip(ids, await asyncio.gather(*[get_strategy(i) for i in ids], return_exceptions=True)))
    out = []
    for r in rows:
        s = found[r["strategy_id"]]
        if isinstance(s, HTTPException):
            out.append(StrategyBinding(**r, problem=str(s.detail)))
        elif isinstance(s, BaseException):
            raise s
        else:
            problem = "策略已在策略库中停用" if s["status"] != "on" else None if s["contents"] else "策略内容为空"
            out.append(StrategyBinding(**r, strategy_name=s["name"], strategy_status=s["status"], problem=problem))
    return out


@router.post("/strategy-bindings", response_model=StrategyBinding, status_code=201, summary="关联策略")
async def create_binding(body: BindingCreate, request: Request):
    """从策略库选一条策略，关联到文字、图片或视频。策略必须已启用，且类型包含这类内容。"""
    s = await get_usable_strategy(body.strategy_id)
    if not supports(s["type"], body.content_type):
        raise HTTPException(400, f"策略“{s['name']}”适用于 {s['type']}，不能关联到{TYPE_NAMES[body.content_type]}")
    try:
        row = await _db(request).add_binding(body.content_type, body.strategy_id, body.enabled)
    except UniqueViolation:
        raise HTTPException(409, f"{TYPE_NAMES[body.content_type]}已经关联了这条策略")
    return StrategyBinding(**row, strategy_name=s["name"], strategy_status=s["status"])


@router.put("/strategy-bindings/{binding_id}", response_model=StrategyBinding, summary="启用或停用关联")
async def update_binding(binding_id: int, body: BindingUpdate, request: Request):
    """只影响内容发布检测，不改变策略库里的策略，也不影响其他业务。"""
    current = await _db(request).get_binding(binding_id)
    if not current:
        raise HTTPException(404, "关联不存在")
    s = {}
    if body.enabled:  # 停用不检查，策略库出问题时也能把有问题的关联停掉
        s = await get_usable_strategy(current["strategy_id"])
    row = await _db(request).set_binding_enabled(binding_id, body.enabled)
    if not row:
        raise HTTPException(404, "关联不存在")
    return StrategyBinding(**row, strategy_name=s.get("name"), strategy_status=s.get("status"))


@router.delete("/strategy-bindings/{binding_id}", status_code=204, summary="取消关联")
async def delete_binding(binding_id: int, request: Request):
    """只取消关联，策略库里的策略不会被删除。"""
    if not await _db(request).delete_binding(binding_id):
        raise HTTPException(404, "关联不存在")
