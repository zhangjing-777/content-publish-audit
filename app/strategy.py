"""调用现有 strategy-manager 的策略查询接口"""
import logging

import httpx
from fastapi import HTTPException

from app.config import settings
from app.llm import Strategy

logger = logging.getLogger(__name__)


async def fetch_strategy(strategy_id: int) -> Strategy:
    """取策略失败时直接报错，不会悄悄退回默认策略"""
    if not settings.STRATEGY_API_URL:
        raise HTTPException(500, "未配置 STRATEGY_API_URL，无法使用 strategy_id")
    url = f"{settings.STRATEGY_API_URL.rstrip('/')}/api/strategies/{strategy_id}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
        if resp.status_code == 404:
            raise HTTPException(400, f"策略 {strategy_id} 不存在")
        resp.raise_for_status()
        data = resp.json()
        status, type_, contents = data["strategy_status"], data["strategy_type"], data["strategy_contents"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        logger.error("查询策略失败: %s: %s", type(e).__name__, e)
        raise HTTPException(502, "策略服务不可用，请稍后重试")
    if status != "on":
        raise HTTPException(400, f"策略 {strategy_id} 未启用")
    if not contents:
        raise HTTPException(400, f"策略 {strategy_id} 内容为空")
    return Strategy(type_, contents)
