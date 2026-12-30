"""内容发布检测服务：供内容发布平台在发布前调用"""
import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Body, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from app.admin import router as admin_router
from app.config import settings
from app.database import Database
from app.evidence import EvidenceStore
from app.examples import AUDIT_DESCRIPTION, AUDIT_EXAMPLES
from app.llm import LLMAuditor
from app.schemas import AuditRequest, AuditResponse
from app.service import AuditService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db, llm = Database(), LLMAuditor()
    cleaner = None
    try:
        await db.connect()
        interrupted = await db.fail_interrupted()
        if interrupted:
            logger.warning("有 %d 个任务因上次服务退出而中断，已标为不确定", interrupted)
        evidence = EvidenceStore(db)
        app.state.service = AuditService(db, llm, evidence)
        cleaner = asyncio.create_task(evidence.cleanup_forever())
        yield
    finally:
        if cleaner:
            evidence.stop()
            await cleaner
        await llm.close()
        await db.close()


app = FastAPI(root_path="/api/content-publish-audit", title="内容发布检测 API", version="1.0.0", lifespan=lifespan)
app.include_router(admin_router)  # 要先于 /audits/{task_id} 注册，否则 /audits/stats 会被当成任务 ID


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    # 默认响应会带上原始输入（可能是几十 MB 的 base64），这里只返回位置和原因
    detail = [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


@app.post("/api/v1/audits", response_model=AuditResponse, summary="提交检测", description=AUDIT_DESCRIPTION,
          responses={202: {"model": AuditResponse, "description": "仍在检测，用 task_id 查询结果"}})
async def create_audit(req: Annotated[AuditRequest, Body(openapi_examples=AUDIT_EXAMPLES)],
                       request: Request, response: Response):
    """
    文字、图片、视频可以一起提交。
    - 在等待时间内检测完：返回 200，status=completed，直接带结论
    - 没检测完（含视频时默认立即返回）：返回 202，status=processing，之后用 task_id 查询
    """
    service: AuditService = request.app.state.service
    task_id, task = await service.submit(req)
    wait = req.wait_seconds
    if wait is None:
        wait = 0 if req.video_urls else settings.SYNC_WAIT_SECONDS
    # asyncio.wait 超时或调用方断开都不会取消检测任务
    done, _ = await asyncio.wait({task}, timeout=wait)
    if done:
        return task.result()
    response.status_code = 202
    return AuditResponse(task_id=task_id, content_id=req.content_id, status="processing")


@app.get("/api/v1/audits/{task_id}", response_model=AuditResponse, summary="查询检测结果")
async def get_audit(task_id: str, request: Request):
    result = await request.app.state.service.get(task_id)
    if result is None:
        raise HTTPException(404, "任务不存在")
    return result


@app.get("/api/v1/files/{file_id}", summary="查看留存文件（临时链接）", response_class=FileResponse)
async def get_file(file_id: int, expires: int, sign: str, request: Request):
    found = await request.app.state.service.evidence.open(file_id, expires, sign)
    if not found:
        raise HTTPException(404, "链接已失效或文件已到期")
    path, content_type = found
    return FileResponse(path, media_type=content_type, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'"})


@app.get("/health", summary="健康检查")
async def health(request: Request):
    try:
        await request.app.state.service.db.ping()
    except Exception:
        raise HTTPException(503, "数据库不可用")
    return {"status": "healthy"}
