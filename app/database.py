"""OpenGauss 读写（psycopg v3 连接池，与现有项目一致）。只操作本项目自己的表。"""
import json
import logging
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import settings
from app.llm import Strategy
from app.schemas import AuditItem, AuditRequest, AuditResponse

logger = logging.getLogger(__name__)

BEIJING = timezone(timedelta(hours=8))
STATE_SQL = """CASE WHEN t.status = 'processing' THEN '检测中'
    WHEN t.result = '不确定' AND t.check_failed THEN '检测未完成' ELSE t.result END"""
BINDING_COLUMNS = "id, content_type, strategy_id, enabled"

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "sql" / "create_tables.sql"


def _beijing(row: dict) -> dict:
    """数据库里的时间不带时区、按数据库自己的时区记录；查询时转成带时区的，这里统一成北京时间"""
    return {k: v.astimezone(BEIJING) if isinstance(v, datetime) else v for k, v in row.items()}


class Database:
    def __init__(self):
        self.pool = AsyncConnectionPool(
            kwargs={
                "host": settings.DB_HOST,
                "port": settings.DB_PORT,
                "dbname": settings.DB_NAME,
                "user": settings.DB_USER,
                "password": settings.DB_PASSWORD,
                "row_factory": dict_row,
            },
            min_size=settings.DB_POOL_MIN_SIZE,
            max_size=settings.DB_POOL_MAX_SIZE,
            timeout=30,
            open=False,
        )

    async def connect(self):
        await self.pool.open(wait=True, timeout=30)
        async with self.pool.connection() as conn:
            await conn.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
        logger.info("数据库已连接，表结构就绪")

    async def close(self):
        await self.pool.close()

    async def ping(self):
        async with self.pool.connection(timeout=5) as conn:
            await conn.execute("SELECT 1")

    async def create_task(self, task_id: str, req: AuditRequest, strategy: Strategy):
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO publish_audit_tasks
                    (task_id, content_id, status, text_content, strategy_id, strategy_type, strategy_contents)
                VALUES (%s, %s, 'processing', %s, %s, %s, %s)
                """,
                # PostgreSQL / openGauss 的 TEXT 不能存 NUL 字符
                [v.replace("\x00", "") if isinstance(v, str) else v for v in (
                    task_id, req.content_id, req.text, req.strategy_id, strategy.type, strategy.contents)],
            )

    async def finish_task(self, resp: AuditResponse, image_hashes: Dict[int, str]):
        """在一个事务里写入明细和总结论"""
        async with self.pool.connection() as conn:
            for item in resp.items:
                await conn.execute(
                    """
                    INSERT INTO publish_audit_items
                        (task_id, item_type, item_index, video_url, image_sha256,
                         result, reason, check_failed, violations, warnings)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (resp.task_id, item.type, item.index, (item.video_url or "").replace("\x00", "") or None,
                     image_hashes.get(item.index) if item.type == "image" else None,
                     item.result, item.reason.replace("\x00", ""), item.check_failed,
                     json.dumps([v.model_dump() for v in item.violations], ensure_ascii=False).replace("\\u0000", ""),
                     json.dumps(item.warnings, ensure_ascii=False)),
                )
            await conn.execute(
                """
                UPDATE publish_audit_tasks
                SET status = 'completed', result = %s, reason = %s, check_failed = %s, finished_at = NOW()
                WHERE task_id = %s
                """,
                (resp.result, (resp.reason or "").replace("\x00", ""), resp.check_failed, resp.task_id),
            )

    async def get_task(self, task_id: str) -> Optional[AuditResponse]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT task_id, content_id, status, result, reason, check_failed,
                       CAST(created_at AS TIMESTAMPTZ) AS created_at, CAST(finished_at AS TIMESTAMPTZ) AS finished_at
                FROM publish_audit_tasks WHERE task_id = %s
                """, (task_id,))
            task = await cur.fetchone()
            if not task:
                return None
            cur = await conn.execute(
                """
                SELECT item_type, item_index, video_url, result, reason, check_failed, violations, warnings
                FROM publish_audit_items WHERE task_id = %s ORDER BY id
                """, (task_id,))
            rows: List[dict] = await cur.fetchall()
        items = [
            AuditItem(type=r["item_type"], index=r["item_index"], video_url=r["video_url"], result=r["result"],
                      reason=r["reason"] or "", check_failed=r["check_failed"],
                      violations=json.loads(r["violations"] or "[]"),
                      warnings=json.loads(r["warnings"] or "[]"))
            for r in rows
        ]
        return AuditResponse(**_beijing(task), items=items)

    # ------------------------------------------------------------ 记录列表和统计

    @staticmethod
    def _where(filters, state: Optional[str] = None) -> Tuple[str, List[Any]]:
        parts, args = ["1 = 1"], []
        if filters.start_date:
            parts.append("t.created_at >= %s")  # 带时区的时间，由数据库换算
            args.append(datetime.combine(filters.start_date, time(), BEIJING))
        if filters.end_date:
            parts.append("t.created_at < %s")
            args.append(datetime.combine(filters.end_date, time(), BEIJING) + timedelta(days=1))
        if filters.content_id:
            parts.append("strpos(t.content_id, %s) > 0")
            args.append(filters.content_id.replace("\x00", ""))
        if filters.type:
            parts.append("EXISTS (SELECT 1 FROM publish_audit_items i WHERE i.task_id = t.task_id AND i.item_type = %s)")
            args.append(filters.type)
        if state:
            parts.append(f"{STATE_SQL} = %s")
            args.append(state)
        return " AND ".join(parts), args

    async def count_by_state(self, filters) -> Dict[str, int]:
        where, args = self._where(filters)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {STATE_SQL} AS state, COUNT(*) AS n FROM publish_audit_tasks t WHERE {where} GROUP BY {STATE_SQL}",
                args)
            return {r["state"]: r["n"] for r in await cur.fetchall()}

    async def list_tasks(self, filters, state: Optional[str], page: int, page_size: int) -> Tuple[int, List[dict]]:
        where, args = self._where(filters, state)
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"SELECT COUNT(*) AS n FROM publish_audit_tasks t WHERE {where}", args)
            total = (await cur.fetchone())["n"]
            cur = await conn.execute(
                f"""
                SELECT t.task_id, t.content_id, {STATE_SQL} AS state, SUBSTR(t.reason, 1, 200) AS reason,
                       SUBSTR(t.text_content, 1, 100) AS text,
                       CAST(t.created_at AS TIMESTAMPTZ) AS created_at, CAST(t.finished_at AS TIMESTAMPTZ) AS finished_at
                FROM publish_audit_tasks t WHERE {where}
                ORDER BY t.created_at DESC, t.task_id LIMIT %s OFFSET %s
                """, [*args, page_size, (page - 1) * page_size])
            rows = await cur.fetchall()
            types: Dict[str, set] = {r["task_id"]: {"text"} if r["text"] else set() for r in rows}
            if rows:
                marks = ", ".join(["%s"] * len(rows))
                cur = await conn.execute(
                    f"SELECT DISTINCT task_id, item_type FROM publish_audit_items WHERE task_id IN ({marks})", list(types))
                for r in await cur.fetchall():
                    types[r["task_id"]].add(r["item_type"])
        for r in rows:
            r["types"] = [t for t in ("text", "image", "video") if t in types[r["task_id"]]]
        return total, [_beijing(r) for r in rows]

    # ------------------------------------------------------------ 策略关联

    async def _fetch(self, query: str, *args) -> List[dict]:
        async with self.pool.connection() as conn:
            return await (await conn.execute(query, args)).fetchall()

    async def list_bindings(self) -> List[dict]:
        return await self._fetch(
            f"SELECT {BINDING_COLUMNS} FROM publish_audit_strategy_bindings ORDER BY content_type, id")

    async def get_binding(self, binding_id: int) -> Optional[dict]:
        rows = await self._fetch(
            f"SELECT {BINDING_COLUMNS} FROM publish_audit_strategy_bindings WHERE id = %s", binding_id)
        return rows[0] if rows else None

    async def add_binding(self, content_type: str, strategy_id: int, enabled: bool) -> dict:
        return (await self._fetch(
            f"""INSERT INTO publish_audit_strategy_bindings (content_type, strategy_id, enabled)
                VALUES (%s, %s, %s) RETURNING {BINDING_COLUMNS}""", content_type, strategy_id, enabled))[0]

    async def set_binding_enabled(self, binding_id: int, enabled: bool) -> Optional[dict]:
        rows = await self._fetch(
            f"""UPDATE publish_audit_strategy_bindings SET enabled = %s, updated_at = NOW()
                WHERE id = %s RETURNING {BINDING_COLUMNS}""", enabled, binding_id)
        return rows[0] if rows else None

    async def delete_binding(self, binding_id: int) -> bool:
        return bool(await self._fetch(
            "DELETE FROM publish_audit_strategy_bindings WHERE id = %s RETURNING id", binding_id))

    # ------------------------------------------------------------ 审核留存

    async def get_review_info(self, task_id: str) -> Tuple[Optional[str], List[dict]]:
        """返回 (文字原文, 未到期的留存文件)"""
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT text_content FROM publish_audit_tasks WHERE task_id = %s", (task_id,))
            task = await cur.fetchone()
            cur = await conn.execute(
                """
                SELECT id, item_type, item_index, second, content_type, size_bytes,
                       CAST(expires_at AS TIMESTAMPTZ) AS expires_at
                FROM publish_audit_files WHERE task_id = %s AND expires_at > NOW()
                ORDER BY item_type, item_index, second, id
                """, (task_id,))
            return (task or {}).get("text_content"), [_beijing(r) for r in await cur.fetchall()]

    async def add_file(self, task_id: str, item_type: str, item_index: int, second: Optional[float], path: str,
                       content_type: str, size: int, keep_days: int) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO publish_audit_files
                    (task_id, item_type, item_index, second, path, content_type, size_bytes, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW() + CAST(%s AS INTERVAL))
                RETURNING id
                """, (task_id, item_type, item_index, second, path, content_type, size, f"{keep_days} days"))
            return (await cur.fetchone())["id"]

    async def get_file(self, file_id: int) -> Optional[dict]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT path, content_type FROM publish_audit_files WHERE id = %s AND expires_at > NOW()", (file_id,))
            return await cur.fetchone()

    async def expired_files(self, after_id: int) -> List[dict]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, path FROM publish_audit_files WHERE expires_at <= NOW() AND id > %s ORDER BY id LIMIT 500",
                (after_id,))
            return await cur.fetchall()

    async def delete_file(self, file_id: int):
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM publish_audit_files WHERE id = %s", (file_id,))

    async def fail_interrupted(self) -> int:
        """服务启动时，把上次进程退出时没跑完的任务标为不确定"""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE publish_audit_tasks
                SET status = 'completed', result = '不确定', check_failed = TRUE, finished_at = NOW(),
                    reason = '检测未完成：服务重启导致任务中断，请重新提交'
                WHERE status = 'processing'
                """)
            return cur.rowcount
