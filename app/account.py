"""
人工放行的权限校验：把审核人员的登录令牌交给平台的登录服务（account_manager）核实，只有管理员能放行。
本服务不保存登录密钥，也不相信调用方自己填的用户名。
"""
import base64
import json
import logging
from typing import Annotated, Optional

import httpx
from fastapi import Header, HTTPException

from app.config import settings

logger = logging.getLogger(__name__)


def _username(token: str) -> Optional[str]:
    """读出令牌里的用户名。这里不验签，只能在登录服务已经接受这个令牌之后使用"""
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["sub"]
    except (IndexError, ValueError, KeyError, TypeError):
        return None


async def require_admin(authorization: Annotated[
        Optional[str], Header(description="Bearer 登录令牌，与平台其他页面相同，必须是管理员")] = None) -> str:
    """返回管理员的用户名"""
    if not settings.ACCOUNT_API_URL:
        raise HTTPException(503, "未配置 ACCOUNT_API_URL，不能使用人工放行")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "请先登录")
    token = token.strip()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{settings.ACCOUNT_API_URL.rstrip('/')}/users",  # 只有管理员能访问
                                    headers={"Authorization": f"Bearer {token}"})
        if resp.status_code == 401:
            raise HTTPException(401, "登录已失效，请重新登录")
        if resp.status_code == 403:
            raise HTTPException(403, "只有管理员能人工放行")
        resp.raise_for_status()
        # 地址配错时可能返回 200 的网页，所以必须在用户列表里找到本人才算通过
        users = {u["username"]: u for u in resp.json()}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as e:
        logger.error("校验登录令牌失败: %s", type(e).__name__)
        raise HTTPException(502, "登录服务不可用，请稍后重试")
    name = _username(token)
    if not isinstance(name, str) or name not in users:
        raise HTTPException(401, "登录已失效，请重新登录")
    if users[name].get("status") is False:
        raise HTTPException(403, "账号已停用")
    return name
