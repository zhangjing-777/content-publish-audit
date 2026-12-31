-- 内容发布检测：本项目专用表，不与其他项目共用。
-- 注意：openGauss 默认（A 兼容）模式下空字符串等同 NULL，所以可能为空的列都不加 NOT NULL。

-- 一、检测任务表：平台每调用一次检测接口，就新增一行。
-- 用途：1) 平台用 task_id 查询进度和总结论；2) 留痕，可追溯某次内容用什么策略检测、结论是什么。
CREATE TABLE IF NOT EXISTS publish_audit_tasks (
    task_id           VARCHAR(32) PRIMARY KEY,
    content_id        VARCHAR(512),
    status            VARCHAR(20) NOT NULL,
    result            VARCHAR(20),
    reason            TEXT,
    check_failed      BOOLEAN DEFAULT FALSE,
    text_content      TEXT,
    strategy_id       INTEGER,
    strategy_type     TEXT,
    strategy_contents TEXT,
    created_at        TIMESTAMP DEFAULT NOW(),
    finished_at       TIMESTAMP
);

-- 二、检测明细表：一次任务里的每个素材（文字、每张图片、每个视频）各一行，通过 task_id 对应任务表。
-- 用途：说明是哪个素材有问题、问题是什么，视频还包括违规的时间段。任务检测完成时才写入。
-- 例：一次提交 1 段文字 + 2 张图片 + 1 个视频 = 任务表 1 行 + 明细表 4 行。
CREATE TABLE IF NOT EXISTS publish_audit_items (
    id           BIGSERIAL PRIMARY KEY,
    task_id      VARCHAR(32) NOT NULL,
    item_type    VARCHAR(10) NOT NULL,
    item_index   INTEGER NOT NULL,
    video_url    TEXT,
    image_sha256 VARCHAR(64),
    result       VARCHAR(20) NOT NULL,
    reason       TEXT,
    check_failed BOOLEAN DEFAULT FALSE,
    violations   TEXT,
    warnings     TEXT,
    created_at   TIMESTAMP DEFAULT NOW()
);

-- 三、留存文件表：审核界面要查看的图片和视频截图，每个文件一行。
-- 文件本身存在服务器目录里，这里只记位置；到期后文件和本行一起删除，前两张表的记录保留。
CREATE TABLE IF NOT EXISTS publish_audit_files (
    id           BIGSERIAL PRIMARY KEY,
    task_id      VARCHAR(32) NOT NULL,
    item_type    VARCHAR(10) NOT NULL,
    item_index   INTEGER NOT NULL,
    second       DOUBLE PRECISION,
    path         TEXT NOT NULL,
    content_type VARCHAR(50) NOT NULL,
    size_bytes   BIGINT NOT NULL,
    expires_at   TIMESTAMP NOT NULL,
    created_at   TIMESTAMP DEFAULT NOW()
);

-- 四、策略关联表：审核管理中给文字、图片、视频各自选了策略库里的哪几条策略，每条关联一行。
-- 只记策略 ID，策略内容始终以策略库为准；取消关联不会删除策略，也不影响其他业务。
CREATE TABLE IF NOT EXISTS publish_audit_strategy_bindings (
    id           BIGSERIAL PRIMARY KEY,
    content_type VARCHAR(10) NOT NULL,
    strategy_id  INTEGER NOT NULL,
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMP DEFAULT NOW(),
    updated_at   TIMESTAMP DEFAULT NOW(),
    UNIQUE (content_type, strategy_id)
);

-- 五、人工放行表：审核人员对误判的素材放行一次记一行。以后提交内容完全相同的素材时，不再送模型，直接判合规。
-- 按内容指纹（SHA-256）匹配，内容改动后会重新检测。撤销只填撤销信息，不删除，便于追溯。
CREATE TABLE IF NOT EXISTS publish_audit_exemptions (
    id         BIGSERIAL PRIMARY KEY,
    item_type  VARCHAR(10) NOT NULL,
    sha256     VARCHAR(64) NOT NULL,
    task_id    VARCHAR(32) NOT NULL,
    item_index INTEGER NOT NULL,
    reason     TEXT NOT NULL,
    created_by VARCHAR(64) NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    revoked_by VARCHAR(64),
    revoked_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_publish_audit_exemptions_sha ON publish_audit_exemptions(sha256);
CREATE INDEX IF NOT EXISTS idx_publish_audit_tasks_created ON publish_audit_tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_publish_audit_files_task ON publish_audit_files(task_id);
CREATE INDEX IF NOT EXISTS idx_publish_audit_files_expires ON publish_audit_files(expires_at);
CREATE INDEX IF NOT EXISTS idx_publish_audit_tasks_content ON publish_audit_tasks(content_id);
CREATE INDEX IF NOT EXISTS idx_publish_audit_tasks_status ON publish_audit_tasks(status);
CREATE INDEX IF NOT EXISTS idx_publish_audit_items_task ON publish_audit_items(task_id);

-- 表和字段注释（写入数据库，用数据库工具查看表结构时可见）
COMMENT ON TABLE publish_audit_tasks IS '内容发布检测-任务表：每次调用检测接口一行，保存状态和总结论';
COMMENT ON COLUMN publish_audit_tasks.task_id IS '任务ID，提交检测时生成，平台用它查询结果';
COMMENT ON COLUMN publish_audit_tasks.content_id IS '发布平台自己的内容ID，由平台传入，可为空，用于对账';
COMMENT ON COLUMN publish_audit_tasks.status IS '任务状态：processing 检测中 / completed 已完成';
COMMENT ON COLUMN publish_audit_tasks.result IS '总结论：合规 / 不合规 / 不确定，检测中为空';
COMMENT ON COLUMN publish_audit_tasks.reason IS '总结论的理由，由各素材的理由汇总而成';
COMMENT ON COLUMN publish_audit_tasks.check_failed IS '是否有内容没检测完（模型异常、文件损坏、超时、服务重启等），为真时可重新提交';
COMMENT ON COLUMN publish_audit_tasks.text_content IS '用户提交的文字原文';
COMMENT ON COLUMN publish_audit_tasks.strategy_id IS '使用的策略ID，来自 strategy-manager；请求中没有指定策略ID时为空';
COMMENT ON COLUMN publish_audit_tasks.strategy_type IS '检测时使用的策略类型；使用默认审核规则时为空';
COMMENT ON COLUMN publish_audit_tasks.strategy_contents IS '检测时使用的策略内容快照，之后策略被修改也不影响追溯；按审核管理的关联检测时，分文字、图片、视频记录；使用默认审核规则时为空';
COMMENT ON COLUMN publish_audit_tasks.created_at IS '任务提交时间';
COMMENT ON COLUMN publish_audit_tasks.finished_at IS '任务完成时间，检测中为空';

COMMENT ON TABLE publish_audit_items IS '内容发布检测-明细表：任务中每个素材一行，保存单项结论';
COMMENT ON COLUMN publish_audit_items.id IS '主键ID，自增';
COMMENT ON COLUMN publish_audit_items.task_id IS '所属任务ID，对应 publish_audit_tasks.task_id';
COMMENT ON COLUMN publish_audit_items.item_type IS '素材类型：text 文字 / image 图片 / video 视频';
COMMENT ON COLUMN publish_audit_items.item_index IS '同类素材中的序号，从1开始，如第2张图片为2';
COMMENT ON COLUMN publish_audit_items.video_url IS '视频地址，仅视频有值；不含问号后的参数，避免保存签名';
COMMENT ON COLUMN publish_audit_items.image_sha256 IS '图片或视频文件的SHA-256，文字为空；用于核对是否同一个文件和人工放行，不保存文件本身';
COMMENT ON COLUMN publish_audit_items.result IS '该素材的结论：合规 / 不合规 / 不确定';
COMMENT ON COLUMN publish_audit_items.reason IS '该素材的结论理由';
COMMENT ON COLUMN publish_audit_items.check_failed IS '该素材是否没检测完，含义同任务表';
COMMENT ON COLUMN publish_audit_items.violations IS '视频的问题时间段，JSON数组，含起止秒数、结论和理由；非视频为空数组';
COMMENT ON COLUMN publish_audit_items.warnings IS '检测范围提示，JSON数组，如抽帧间隔、音频未检测';
COMMENT ON COLUMN publish_audit_items.created_at IS '明细写入时间';

COMMENT ON TABLE publish_audit_files IS '内容发布检测-留存文件表：审核界面查看的图片和视频截图，每个文件一行，到期删除';
COMMENT ON COLUMN publish_audit_files.id IS '主键ID，自增';
COMMENT ON COLUMN publish_audit_files.task_id IS '所属任务ID，对应 publish_audit_tasks.task_id';
COMMENT ON COLUMN publish_audit_files.item_type IS '素材类型：image 图片 / video 视频截图';
COMMENT ON COLUMN publish_audit_files.item_index IS '同类素材中的序号，与明细表的 item_index 一致';
COMMENT ON COLUMN publish_audit_files.second IS '截图在视频中的秒数，仅视频有值';
COMMENT ON COLUMN publish_audit_files.path IS '相对留存目录的路径，换磁盘时不用改';
COMMENT ON COLUMN publish_audit_files.content_type IS '文件类型，如 image/jpeg';
COMMENT ON COLUMN publish_audit_files.size_bytes IS '文件大小（字节）';
COMMENT ON COLUMN publish_audit_files.expires_at IS '到期时间：有问题的默认 180 天，合规的默认 7 天';
COMMENT ON COLUMN publish_audit_files.created_at IS '写入时间';

COMMENT ON TABLE publish_audit_strategy_bindings IS '内容发布检测-策略关联表：文字、图片、视频各自使用策略库中的哪些策略';
COMMENT ON COLUMN publish_audit_strategy_bindings.id IS '主键ID，自增';
COMMENT ON COLUMN publish_audit_strategy_bindings.content_type IS '内容类型：text 文字 / image 图片 / video 视频';
COMMENT ON COLUMN publish_audit_strategy_bindings.strategy_id IS '策略库（strategy-manager）中的策略ID';
COMMENT ON COLUMN publish_audit_strategy_bindings.enabled IS '是否启用这条关联；停用只影响内容发布检测';
COMMENT ON COLUMN publish_audit_strategy_bindings.created_at IS '关联时间';
COMMENT ON COLUMN publish_audit_strategy_bindings.updated_at IS '最近一次启用或停用的时间';

COMMENT ON TABLE publish_audit_exemptions IS '内容发布检测-人工放行表：误判的素材放行后，内容完全相同的再次提交直接判合规';
COMMENT ON COLUMN publish_audit_exemptions.id IS '放行编号，自增';
COMMENT ON COLUMN publish_audit_exemptions.item_type IS '素材类型：text 文字 / image 图片 / video 视频';
COMMENT ON COLUMN publish_audit_exemptions.sha256 IS '素材内容的SHA-256，用于匹配再次提交的内容';
COMMENT ON COLUMN publish_audit_exemptions.task_id IS '在哪条检测记录上放行的';
COMMENT ON COLUMN publish_audit_exemptions.item_index IS '该记录中同类素材的序号';
COMMENT ON COLUMN publish_audit_exemptions.reason IS '放行原因，由审核人员填写';
COMMENT ON COLUMN publish_audit_exemptions.created_by IS '放行人的登录用户名';
COMMENT ON COLUMN publish_audit_exemptions.created_at IS '放行时间';
COMMENT ON COLUMN publish_audit_exemptions.revoked_by IS '撤销人的登录用户名，未撤销为空';
COMMENT ON COLUMN publish_audit_exemptions.revoked_at IS '撤销时间，未撤销为空';
