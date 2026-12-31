"""配置管理：全部从环境变量 / .env 读取"""
from typing import List, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ---------- OpenGauss ----------
    DB_HOST: str
    DB_PORT: int = 5432
    DB_NAME: str = "postgres"
    DB_USER: str
    DB_PASSWORD: str
    DB_POOL_MIN_SIZE: int = 1
    DB_POOL_MAX_SIZE: int = 5

    # ---------- 大模型（与 cds-url-audit-img -hx 相同） ----------
    LLM_API_KEY: str
    LLM_BASE_URL: str
    LLM_MODEL: str
    LLM_MAX_CONCURRENCY: int = 3
    LLM_TEMPERATURE: float = 0.5
    LLM_TIMEOUT: float = 180
    LLM_MAX_RETRIES: int = 5
    LLM_RETRY_BASE_DELAY: float = 2
    # Qwen3.6 默认会先思考再回答，设为 false 关闭；留空表示不传该参数（不支持的模型用）
    LLM_ENABLE_THINKING: Optional[bool] = None
    # 单次请求体的上限（KB）。模型网关实测 0.9MB 能过、1.1MB 返回 413；网关调大后把它一起调大，
    # 视频每次就能送更多画面，图片也不用压得那么小
    LLM_MAX_REQUEST_KB: int = Field(900, ge=300)
    LLM_REQUEST_DELAY: float = 0.6  # 两次请求的最小间隔（秒）

    # ---------- 策略服务（strategy-manager） ----------
    STRATEGY_API_URL: str = ""  # 如 http://172.18.0.130:8203，不使用 strategy_id 时可不填

    # ---------- 登录服务（account_manager） ----------
    ACCOUNT_API_URL: str = ""  # 如 http://172.18.0.130:8200。人工放行时用来核实管理员身份，不填则不能放行

    # ---------- 图片 ----------
    IMAGE_MAX_LONG_SIDE: int = 1920
    IMAGE_JPEG_QUALITY: int = 85
    IMAGE_MAX_BYTES: int = 1024 * 1024  # 压缩后的目标上限
    IMAGE_MAX_UPLOAD_MB: int = 20       # 单张图片上传上限
    IMAGE_MAX_COUNT: int = 30           # 单次最多图片数

    # ---------- 文字 ----------
    TEXT_MAX_CHARS: int = 100_000
    TEXT_CHUNK_CHARS: int = 4000
    TEXT_CHUNK_OVERLAP: int = 200

    # ---------- 视频 ----------
    # 允许下载视频的主机，逗号分隔，可带端口。防止有人借本服务访问其他内网地址；留空则不接受视频
    VIDEO_ALLOWED_HOSTS: str = ""
    VIDEO_DOWNLOAD_TIMEOUT: float = 600  # 单个视频下载的总时限（秒）
    VIDEO_MAX_CONCURRENCY: int = 2       # 同时处理的视频数，避免占满磁盘和带宽
    VIDEO_MAX_MB: int = 2048
    VIDEO_MAX_COUNT: int = 5
    VIDEO_FRAME_INTERVAL: float = 1  # 抽帧间隔（秒）
    VIDEO_MAX_FRAMES: int = 300      # 单个视频最多抽帧数，超长视频会自动拉大间隔
    VIDEO_FRAMES_PER_REQUEST: int = 16  # 每次最多把多少张连续画面一起送给模型（还受 LLM_MAX_REQUEST_KB 限制）
    VIDEO_FRAMES_OVERLAP: int = 2       # 相邻两次重叠的画面数，避免动作被切断
    VIDEO_FRAME_LONG_SIDE: int = 1280   # 视频画面的长边上限

    # ---------- 审核留存（图片和视频违规截图） ----------
    # 服务器上的存放目录由 .env 的 EVIDENCE_DIR 指定（见 docker-compose.yml），挂载到容器内的这个目录
    EVIDENCE_ENABLED: bool = True
    EVIDENCE_PATH: str = "evidence"
    EVIDENCE_KEEP_DAYS_BAD: int = Field(180, ge=1)  # 不合规、不确定的保留天数
    EVIDENCE_KEEP_DAYS_OK: int = Field(7, ge=1)     # 合规的保留天数
    EVIDENCE_MIN_FREE_GB: float = 5                 # 磁盘剩余低于它就暂停留存，检测照常
    EVIDENCE_LINK_SECONDS: int = Field(600, ge=10)  # 查看链接的有效时间
    REVIEW_API_KEY: str = ""  # 可选。填了（至少 16 位），查看审核详情就要带它；留空则不校验

    # ---------- 任务 ----------
    SYNC_WAIT_SECONDS: float = 50      # 不含视频时，接口默认最多同步等待多久
    TASK_TIMEOUT_SECONDS: float = 1800
    MAX_RUNNING_TASKS: int = 100

    @field_validator("LLM_ENABLE_THINKING", mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        return None if value == "" else value

    @model_validator(mode="after")
    def _check(self):
        if self.REVIEW_API_KEY and len(self.REVIEW_API_KEY) < 16:
            raise ValueError("REVIEW_API_KEY 至少 16 位")
        if not 0 <= self.TEXT_CHUNK_OVERLAP < self.TEXT_CHUNK_CHARS:
            raise ValueError("TEXT_CHUNK_OVERLAP 必须小于 TEXT_CHUNK_CHARS")
        if self.VIDEO_FRAME_INTERVAL <= 0 or self.VIDEO_MAX_FRAMES < 2 \
                or self.LLM_MAX_CONCURRENCY < 1 or self.VIDEO_MAX_CONCURRENCY < 1:
            raise ValueError("抽帧间隔、最大帧数或并发数配置不合法")
        if not 0 <= self.VIDEO_FRAMES_OVERLAP < self.VIDEO_FRAMES_PER_REQUEST:
            raise ValueError("VIDEO_FRAMES_OVERLAP 必须小于 VIDEO_FRAMES_PER_REQUEST")
        return self

    @property
    def video_allowed_hosts(self) -> List[str]:
        return [h.strip().lower() for h in self.VIDEO_ALLOWED_HOSTS.split(",") if h.strip()]


settings = Settings()
