"""
审核策略：内容来自策略库（strategy-manager，各业务共用），本服务只读取，不修改。

不指定策略的请求，按“审核管理”里给文字、图片、视频各自关联的策略检测；某类没有关联时用内置默认规则。
"""
import asyncio
import logging
import re
from typing import Dict, List, Tuple

import httpx
from fastapi import HTTPException

from app.config import settings
from app.llm import Strategy

logger = logging.getLogger(__name__)

TYPE_NAMES = {"text": "文字", "image": "图片", "video": "视频"}


async def get_strategy(strategy_id: int) -> dict:
    """从策略库读取一条策略，不检查是否启用。不存在返回 400，策略库不可用返回 502"""
    if not settings.STRATEGY_API_URL:
        raise HTTPException(500, "未配置 STRATEGY_API_URL，无法使用策略库")
    url = f"{settings.STRATEGY_API_URL.rstrip('/')}/api/strategies/{strategy_id}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
        if resp.status_code == 404:
            raise HTTPException(400, f"策略 {strategy_id} 不存在")
        resp.raise_for_status()
        data = resp.json()
        return {"name": data.get("strategy_name") or f"策略{strategy_id}", "status": data["strategy_status"],
                "type": data["strategy_type"], "contents": data["strategy_contents"]}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        logger.error("查询策略失败: %s: %s", type(e).__name__, e)
        raise HTTPException(502, "策略服务不可用，请稍后重试")


async def get_usable_strategy(strategy_id: int) -> dict:
    """取策略失败时直接报错，不会悄悄退回默认策略"""
    data = await get_strategy(strategy_id)
    if data["status"] != "on":
        raise HTTPException(400, f"策略 {strategy_id} 未启用")
    if not data["contents"]:
        raise HTTPException(400, f"策略 {strategy_id} 内容为空")
    return data


async def fetch_strategy(strategy_id: int) -> Strategy:
    data = await get_usable_strategy(strategy_id)
    return Strategy(data["type"], data["contents"])


def supports(strategy_type: str, content_type: str) -> bool:
    """策略库里的类型形如 text,image,video"""
    return content_type in re.split(r"[,，、\s]+", (strategy_type or "").lower())


def merge(content_type: str, found: List[dict]) -> Strategy:
    """把同一类内容关联的多条策略合成一条，只检测一次"""
    if len(found) == 1:
        return Strategy(content_type, found[0]["contents"])
    parts = [f"共 {len(found)} 条策略，违反其中任意一条即为不合规，并在理由中写明违反了哪条策略的名称。"]
    parts += [f"策略{i}【{s['name']}】：\n{s['contents']}" for i, s in enumerate(found, 1)]
    return Strategy(content_type, "\n\n".join(parts))


async def resolve_bindings(bindings: List[dict], content_types: List[str]) -> Tuple[Dict[str, Strategy], Strategy]:
    """
    按关联关系得到每类内容使用的策略。返回 (各类策略, 入库留痕用的快照)。
    关联的策略被停用或删除时报错，不会悄悄少检测一条。
    """
    ids = sorted({b["strategy_id"] for b in bindings if b["content_type"] in content_types})
    try:
        found = dict(zip(ids, await asyncio.gather(*[get_usable_strategy(i) for i in ids])))
    except HTTPException as e:
        if e.status_code == 400:
            raise HTTPException(503, f"审核管理中关联的策略不可用：{e.detail}，请到审核管理中处理")
        raise
    result, snapshot = {}, []
    for t in content_types:
        used = [found[b["strategy_id"]] for b in bindings if b["content_type"] == t]
        result[t] = merge(t, used) if used else Strategy("", "")
        if used:
            snapshot.append((t, f"[{TYPE_NAMES[t]}]\n{result[t].contents}"))
    return result, Strategy(",".join(t for t, _ in snapshot), "\n\n".join(c for _, c in snapshot))
