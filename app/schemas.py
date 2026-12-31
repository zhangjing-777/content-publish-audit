"""接口出入参"""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app.config import settings

Verdict = Literal["合规", "不合规", "不确定"]
ContentType = Literal["text", "image", "video"]
# 检测未完成：结论是“不确定”，但原因是文件或模型出错，应重新提交，不是转人工
AuditState = Literal["合规", "不合规", "不确定", "检测未完成", "检测中"]


class AuditRequest(BaseModel):
    content_id: Optional[str] = Field(None, max_length=128, description="发布平台自己的内容 ID，原样返回，便于对账")
    text: Optional[str] = Field(None, description="用户输入的文字")
    images: List[str] = Field(default_factory=list, description="图片 base64，可带 data:image/...;base64, 前缀")
    video_urls: List[str] = Field(default_factory=list, description="视频的 http/https 下载地址，由本服务下载")

    # ---------- 审核策略：以下三种方式选一种 ----------
    # 1. 按 ID（推荐）：只传 strategy_id，不要再传 strategy_type / strategy_contents（同时传返回 422）。
    #    程序会用 ID 到 strategy-manager 查出类型和内容，需在 .env 配置 STRATEGY_API_URL；
    #    策略不存在、未启用（不是 on）或内容为空时返回 400。
    # 2. 直接写：不传 strategy_id，由调用方传 strategy_type + strategy_contents，不查策略服务，适合临时测试。
    # 3. 都不传：按“审核管理”里给文字、图片、视频各自关联的策略检测；某类没有关联时，用内置的默认规则（涉黄、涉政、暴恐等）。
    # 注意：方式 1、2 只按所给策略判断，不会叠加默认规则。
    strategy_id: Optional[int] = Field(
        None, description="strategy-manager 中的策略 ID。传了它就不要再传 strategy_type / strategy_contents")
    strategy_type: str = Field(
        "", description="策略适用的内容类型，如 text,image,video（与 strategy-manager 中的格式一致）。仅在不用 strategy_id 时填写，与 strategy_contents 一起传")
    strategy_contents: str = Field(
        "", description="策略内容，如“禁止出现二维码”。仅在不用 strategy_id 时填写")

    wait_seconds: Optional[float] = Field(
        None, ge=0, le=600,
        description="最多同步等待多少秒。默认：不含视频时等 SYNC_WAIT_SECONDS，含视频时不等待",
    )

    @model_validator(mode="after")
    def _check(self):
        if self.text is not None and not self.text.strip():
            self.text = None
        if not (self.text or self.images or self.video_urls):
            raise ValueError("text、images、video_urls 至少要有一个")
        if self.text and len(self.text) > settings.TEXT_MAX_CHARS:
            raise ValueError(f"文字超过 {settings.TEXT_MAX_CHARS} 字")
        if len(self.images) > settings.IMAGE_MAX_COUNT:
            raise ValueError(f"图片超过 {settings.IMAGE_MAX_COUNT} 张")
        if len(self.video_urls) > settings.VIDEO_MAX_COUNT:
            raise ValueError(f"视频超过 {settings.VIDEO_MAX_COUNT} 个")
        if any(len(u) > 4096 for u in self.video_urls):
            raise ValueError("视频地址超过 4096 字符")
        if self.strategy_id is not None and (self.strategy_type or self.strategy_contents):
            raise ValueError("strategy_id 与 strategy_type/strategy_contents 只能二选一")
        return self


class Violation(BaseModel):
    """视频中有问题的一段"""
    start_seconds: float
    end_seconds: float
    time: str = Field(description="便于展示的时间，如 00:00:06-00:00:08")
    result: Literal["不合规", "不确定"]
    reason: str


class AuditItem(BaseModel):
    type: Literal["text", "image", "video"]
    index: int = Field(description="同类型内的序号，从 1 开始")
    video_url: Optional[str] = Field(None, description="视频地址（不含 ? 后的参数，避免泄露签名）")
    result: Verdict
    reason: str
    check_failed: bool = Field(False, description="True 表示检测没有全部完成（模型/文件异常），可重新提交")
    violations: List[Violation] = Field(default_factory=list, description="仅视频：有问题的时间段，按时间排序")
    warnings: List[str] = Field(default_factory=list, description="检测范围提示，如视频音频未检测")


class AuditResponse(BaseModel):
    task_id: str
    content_id: Optional[str] = None
    status: Literal["processing", "completed"]
    result: Optional[Verdict] = Field(None, description="总结论，processing 时为 null")
    reason: Optional[str] = None
    check_failed: bool = False
    items: List[AuditItem] = Field(default_factory=list)
    created_at: Optional[datetime] = Field(None, description="提交时间（北京时间，带时区）")
    finished_at: Optional[datetime] = None


class ReviewFile(BaseModel):
    type: Literal["image", "video"]
    index: int = Field(description="对应 items 中同类型的第几个")
    second: Optional[float] = Field(None, description="仅视频截图：在视频中的秒数")
    time: Optional[str] = Field(None, description="仅视频截图：便于展示的时间，如 00:00:06")
    url: str = Field(description="临时查看链接（不含主机名），过期后重新调用本接口获取")
    content_type: str
    size_bytes: int
    expires_at: datetime = Field(description="文件到期删除的时间，不是链接的过期时间")


class ExemptionCreate(BaseModel):
    type: ContentType
    index: int = Field(ge=1, le=1000, description="对应 items 中同类型的第几个，从 1 开始")
    reason: str = Field(max_length=500, description="放行原因，必填")

    @field_validator("reason")
    @classmethod
    def _reason(cls, value):
        value = value.replace("\x00", "").strip()
        if not value:
            raise ValueError("请填写放行原因")
        return value


class Exemption(BaseModel):
    id: int = Field(description="放行编号")
    type: ContentType
    index: int = Field(description="同类型内的序号，从 1 开始")
    task_id: str = Field(description="在哪条检测记录上放行的")
    reason: str
    created_by: str = Field(description="放行人")
    created_at: datetime = Field(description="放行时间（北京时间，带时区）")
    revoked_by: Optional[str] = Field(None, description="撤销人，未撤销为 null")
    revoked_at: Optional[datetime] = None


class ExemptionList(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[Exemption]


class ReviewResponse(AuditResponse):
    text: Optional[str] = Field(None, description="用户提交的文字原文")
    files: List[ReviewFile] = Field(default_factory=list, description="图片和视频违规截图；已到期或未留存时为空")
    exemptions: List[Exemption] = Field(
        default_factory=list, description="本记录中目前处于放行状态的素材，type 和 index 对应 items")


class AuditSummary(BaseModel):
    task_id: str
    content_id: Optional[str] = None
    types: List[ContentType] = Field(description="包含哪些内容；检测中的记录可能只列出文字")
    state: AuditState
    reason: Optional[str] = Field(None, description="理由的前 200 字，完整内容见审核详情")
    text: Optional[str] = Field(None, description="文字原文的前 100 字")
    created_at: datetime = Field(description="提交时间（北京时间，带时区）")
    finished_at: Optional[datetime] = None


class AuditList(BaseModel):
    total: int = Field(description="符合筛选条件的总数")
    page: int
    page_size: int
    items: List[AuditSummary]


class AuditStats(BaseModel):
    total: int = Field(description="总记录")
    compliant: int = Field(description="合规")
    non_compliant: int = Field(description="不合规")
    uncertain: int = Field(description="不确定，需要人工审核")
    failed: int = Field(description="检测未完成，需要重新提交")
    processing: int = Field(description="检测中")


class BindingCreate(BaseModel):
    content_type: ContentType
    strategy_id: int = Field(ge=1, le=2147483647, description="策略库中的策略 ID")
    enabled: bool = True


class BindingUpdate(BaseModel):
    enabled: bool


class StrategyBinding(BaseModel):
    id: int
    content_type: ContentType
    strategy_id: int
    enabled: bool
    strategy_name: Optional[str] = Field(None, description="策略库中的当前名称，查不到时为 null")
    strategy_status: Optional[str] = Field(None, description="策略库中的状态：on / off")
    problem: Optional[str] = Field(None, description="有值表示策略不可用；这条关联仍启用的话，对应内容会无法检测")
