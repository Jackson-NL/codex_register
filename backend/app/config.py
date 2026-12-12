from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(BASE_DIR / ".env"), env_file_encoding="utf-8", extra="ignore")

    db_path: str = str(BASE_DIR / "data" / "openai_register.db")
    profiles_dir: str = str(BASE_DIR / "profiles")

    smsbower_api_key: str = ""
    # 多 Key 池：逗号 / 分号 / 换行分隔；非空时优先于 smsbower_api_key。
    # 取值粒度为「订单」：新建订单（取号 / 租 Gmail）时按策略领一批 Key，
    # 同一订单的后续查码 / 改状态强制复用该 Key（SMSBower 订单与 Key 绑定）。
    smsbower_api_keys: str = ""
    # round_robin=顺序轮询（默认，任务均匀分摊）；random=每次随机领取
    smsbower_key_strategy: str = "round_robin"
    smsbower_base_url: str = "https://smsbower.app/stubs/handler_api.php"
    smsbower_service: str = "dr"
    smsbower_country: int = 73
    smsbower_max_price: float = 0.034
    # 同一个 Gmail 订单允许复用几轮（每轮注册一个号）。这是"一个 base 邮箱最多出几个号"
    # 的风控上限，不是防失控兜底：真实可收码次数由 SMSBower 决定（getStatus
    # .available_to_get_next_code / setStatus=5 的耗尽报错），本地值更低时以本地为准。
    # 注意是软上限：邮箱验证前失败的轮次会被 extend_for_pre_verification_failure 回补
    # 一位（15 变 18 就是这么来的），实际可能略高于此值。
    smsbower_gmail_alias_ceiling: int = 5
    smsbower_timeout: int = 20
    smsbower_poll_interval: int = 4
    smsbower_poll_timeout: int = 120
    smsbower_mail_ttl_minutes: int = 20
    # 上游无货（no_activations 等）时最长等多久再放弃整批；0 = 无限等。
    # 断货是常态，以前直接杀批次要人工重开，所以走退避等待（5/15/30/60/120/300 秒）。
    gmail_stock_wait_max_minutes: int = 60

    registration_country_iso: str = "BR"
    registration_country_dialing_code: str = "55"

    concurrency_limit: int = 3
    task_poll_interval: int = 3
    # 批量注册调度参数：首个任务立即提交，后续任务保留短随机间隔。
    batch_submit_delay_min_seconds: float = 0.2
    batch_submit_delay_max_seconds: float = 1.2
    batch_poll_interval_seconds: float = 1.0
    batch_idle_poll_interval_seconds: float = 1.0
    default_proxy: str = "http://127.0.0.1:7890"
    clash_rotate_enabled: bool = True
    clash_controller_url: str = "http://127.0.0.1:9097"
    clash_controller_secret: str = "set-your-secret"
    clash_selector_name: str = "良心云"
    clash_rotate_settle_seconds: float = 1.5
    clash_rotate_max_attempts: int = 12    # 节点选择策略：round_robin=按订阅列表顺序依次后移（可预测、便于复现）；
    # random=每次在候选池里随机挑，出口 IP 序列没有固定周期。
    clash_rotation_order: str = "round_robin"
    # 与主组一起切到同一节点的其它代理组（逗号分隔组名）。用于"整台机器出口一致换 IP"。
    clash_rotate_extra_groups: str = ""
    # 轮换时在「良心云」Selector 下只切换名称含这些关键词的节点（逗号分隔，留空=不限制）。
    # 当前节点命名为 emoji+中文，如 🇯🇵日本高速01 / 🇸🇬新加坡高速01，故用 日本,新加坡。
    clash_allowed_region_keywords: str = ""
    # 节点名关键词白名单（逗号分隔，留空=不限制）：把轮换候选池锁到名称含这些词的节点，
    # 例如 高速 表示只在 🇺🇸美国高速01~05 之间轮换，不再随机到慢速/不可用节点。
    clash_allowed_node_keywords: str = ""
    # 节点延迟上限(ms)：主动测速或历史延迟超过该值视为不可用，跳过并切换下一个节点。0=不限制。
    clash_max_delay_ms: int = 3000
    # Codex OAuth 独立 Mihomo 实例（与注册工作台隔离，避免轮换互相打断）：
    # 代理端点 / 控制器 / Selector。留空则与注册工作台共用 settings.clash_*。
    oauth_proxy: str = ""
    oauth_clash_controller_url: str = ""
    oauth_clash_selector_name: str = ""
    # OAuth 独立地区过滤（逗号分隔，留空=跟随 clash_allowed_region_keywords）。
    # 例：注册用日本，OAuth 用美国时，这里填 🇺🇸,美国,US
    oauth_clash_allowed_region_keywords: str = ""
    # OAuth 独立节点白名单（逗号分隔，留空=跟随 clash_allowed_node_keywords）。
    # 例：美国高速01|bgp|cucm,美国高速02|bgp|cucm,…  OAuth 只在这些节点间轮换。
    oauth_clash_allowed_node_keywords: str = ""
    # OAuth 启动前的 Clash 轮换最多等待多久，避免任务永久停在准备阶段。
    oauth_clash_rotate_timeout_seconds: float = 30.0
    # 空闲期定时轮换：OAuth job 只在启动时换一次节点，之后长时间钉在同一出口 IP。
    # 开启后由后台调度器每 min~max 分钟随机换一次，OAuth job 在途时自动跳过。
    idle_proxy_rotation_enabled: bool = False
    idle_proxy_rotation_min_minutes: float = 5.0
    idle_proxy_rotation_max_minutes: float = 30.0
    # OAuth job 在途时是否仍然换节点。True = 跑任务的过程中持续换出口 IP；
    # False = 只在 job 空闲期换（同一次授权绝不跨出口 IP）。
    idle_proxy_rotation_during_oauth: bool = True
    # 空闲轮换的独立超时：整池随机可能要连测多个节点，复用 OAuth job 的 30s 会被掐断。
    idle_proxy_rotation_timeout_seconds: float = 120.0
    # 长时间运行负载控制：OAuth 日志批量写库，避免每行日志创建线程和 SQLite 写事务。
    oauth_log_flush_interval_seconds: float = 1.0
    oauth_log_flush_batch_size: int = 50
    # Codex OAuth 后台 job 只保留有限终态历史，防止内存字典无限增长。
    oauth_job_ttl_seconds: int = 6 * 60 * 60
    oauth_job_max_history: int = 100
    # 失败账号自动重建下一轮 job 前的冷却间隔：给 IP/账号状态留出换节点降温时间。
    oauth_rebuild_cooldown_seconds: float = 30.0
    # 浏览器/Playwright 孤儿进程 watchdog：只清理本项目 profiles 下的陈旧进程。
    process_watchdog_enabled: bool = True
    process_watchdog_interval_seconds: int = 5 * 60
    browser_process_stale_minutes: int = 45
    playwright_driver_stale_minutes: int = 45

    # ---------- 异常账号自动重登 ----------
    # 状态为「异常」的账号自动进重登队列（口径见 services/account_status.py）。
    # 需要本地已存 password 才能自动登录；无密码的账号会被跳过而不是反复失败。
    abnormal_relogin_enabled: bool = True
    # 扫描间隔：太短会频繁登录触发上游风控，默认 5 分钟一轮。
    abnormal_relogin_interval_seconds: int = 300
    # 每轮最多提交几个账号（受重登服务 max_jobs=20 与并发 3 共同约束）。
    abnormal_relogin_batch_size: int = 3
    # 单个 job 内部并发（重登服务上限 3）。
    abnormal_relogin_concurrency: int = 1
    # 单账号失败达到上限后进入长冷却，避免注定失败的账号持续消耗出口 IP。
    abnormal_relogin_max_attempts: int = 3
    abnormal_relogin_retry_cooldown_minutes: int = 60
    # 单批等待结果的上限；超时不改状态，留给下一轮重扫。
    abnormal_relogin_timeout_seconds: int = 120
    # 提交前是否轮换 Clash 出口 IP：协议登录在 auth.openai.com 易被判 challenge_required
    # （硬阻塞），轮换是提高成功率的关键项；失败不影响本轮提交。
    abnormal_relogin_rotate_proxy: bool = True

    new_account_cooldown_minutes: int = 120
    registration_bind_totp: bool = False
    # 注册批次标签：自动写入新账号 accounts.tag，用于区分不同批次/风控策略下注册的账号
    registration_tag: str = ""
    debug_har_dir: str = ""
    debug_screenshot_interval_ms: int = 2000
    debug_trace_enabled: bool = True
    oauth_authorize_url: str = "https://auth.openai.com/api/accounts/authorize"
    oauth_client_id: str = "app_X8zY6vW2pQ9tR3dE7nK1jL5gH"

    # ---------- 下游来源标识 ----------
    # 上传到 Sub2API / ChatGPT2API 时写进远端记录的来源名。
    # 目的：远端可用该字段区分批次来源，但绝不能暴露内部仓名。
    # 默认 "web"（与原生网页注册号同值，混同于正常来源）；
    # 留空字符串则该字段完全不发送（不是发空串）。
    # 需要区分批次时，在 .env 里改成任意中性名即可，不必改代码。
    upstream_source_name: str = "web"

    # ---------- Sub2API 管理端上传 ----------
    sub2api_base_url: str = ""
    sub2api_admin_api_key: str = ""
    sub2api_jwt: str = ""
    sub2api_timeout: float = 30
    sub2api_group_ids: str = ""
    # Sub2API 部署侧按出口 IP 地区做准入（REGION_NOT_SUPPORTED → HTTP 403），
    # 本机直连会被拒。留空时回退 default_proxy；填 direct/none 强制直连。
    sub2api_proxy: str = ""

    # ---------- ChatGPT2API（gptGrok2api）账号导入 ----------
    # 远端 /api/accounts/import-api、/api/accounts 列表与删除统一用 Admin Key
    # 认证（X-API-Key 头），一个凭据覆盖全部接口。
    chatgpt2api_base_url: str = ""
    chatgpt2api_admin_key: str = ""
    chatgpt2api_timeout: float = 30
    # gptGrok2api 无地区准入，默认直连即可；填代理地址走代理，
    # direct/none 等哨兵与 Sub2API 同义（强制直连）。留空=直连，不回退 default_proxy。
    chatgpt2api_proxy: str = ""

    # ---------- 管理员入口 ----------
    # 只从 backend/.env 或运行环境读取，不回传到前端。
    admin_auth_enabled: bool = False
    admin_access_key: str = ""
    admin_session_ttl_seconds: int = 8 * 60 * 60
    admin_cookie_secure: bool = False
    admin_login_window_seconds: int = 300
    admin_login_max_attempts: int = 8

    # ---------- 邮箱 Provider 配置（独立邮箱配置模块） ----------
    # 当前启用 Provider：cf_temp_email | icloud
    mail_provider: str = "cf_temp_email"

    # Cloudflare 临时邮箱（cf_temp_email）
    cf_temp_email_enabled: bool = True
    cf_temp_email_base_url: str = "https://temp-api.708651.xyz"
    cf_temp_email_domain: str = "708651.xyz"
    cf_temp_email_site_password: str = ""
    # generated: 通过 CF API 创建新地址；custom_pool: 使用预配置地址池，统一从 inbox_address 收信。
    cf_temp_email_address_mode: str = "generated"
    cf_temp_email_custom_pool: str = ""
    cf_temp_email_inbox_address: str = ""
    cf_temp_email_inbox_jwt: str = ""
    cf_temp_email_name_prefix: str = "reg"
    cf_temp_email_random_length: int = 10
    cf_temp_email_poll_interval: int = 4
    cf_temp_email_poll_timeout: int = 180
    cf_temp_email_max_retries: int = 3
    cf_temp_email_rate_limit_backoff: int = 10
    # 收件箱查询专用超时（秒），区别于 http_client 默认的 20s。
    # 2026-11-10 实测：temp-api.708651.xyz 的 /api/parsed_mails 在
    # limit=60（wait_for_code 用的值）时响应波动 1.7s~30s，20s 默认值
    # 会周期性打爆，报错 curl: (28) Connection timed out after 20010
    # milliseconds，直接废掉整次注册。放宽到 60s 并配合重试。
    cf_temp_email_inbox_timeout: float = 60.0

    # ---------- 自定义邮箱池生命周期（v2） ----------
    # 分配租约：超过该时长仍未释放的 in_use 视为泄漏，由收敛器保守回收。
    custom_pool_lease_minutes: int = 60
    # 后台收敛间隔：清理过期租约、刷新凭据快照、检查低水位。
    custom_pool_reconcile_interval_seconds: int = 60
    # 低水位：可用地址数低于 max(绝对值, 总数*比例) 时在 UI 告警。
    custom_pool_low_water_min: int = 5
    custom_pool_low_water_ratio: float = 0.1
    # 同一地址因「可证明未消费」被自动回收的最大次数，超过转 failed 防止死循环。
    custom_pool_max_recycle: int = 3

    # iCloud（wdmail 网页取件）邮箱池：注册用预置 @icloud.com 地址，
    # 收信走每行「邮箱----API」里给出的 API（wdmail /m?f=json&e=xxx 返回验证码）。
    icloud_enabled: bool = False
    icloud_mode: str = "manual_pool"
    # 每行一个账号：邮箱----收信API（API 为完整地址，如 https://api.wdmail.top/m?）
    icloud_accounts_pool: str = ""
    icloud_poll_interval: int = 4
    icloud_poll_timeout: int = 180
    # 分裂模式（纯别名）：打开后只注册「原邮箱+tag@域」的派生地址（池中每行
    # 即原邮箱，含其自带的 + 段，如 salvo.swarm6l+ba67+xxx@icloud.com），
    # 原邮箱本身不再分配；关闭时原样取池中的邮箱注册。
    # 是否生效取决于收信服务是否做 + 别名归一(tongsheep 实测支持；yunapi 待验证)。
    icloud_split_enabled: bool = False
    icloud_split_prefix: str = ""
    icloud_split_tag_length: int = 6
    # 每个基础邮箱的最大产出数(基础地址+派生地址合计)；0=不限。
    icloud_split_max_per_base: int = 0
    # 「账号已注册」是否持久化标记（DB 拉黑该地址/root）。
    # 登录页落地是真实信号，但共享邮箱池环境下判定归因存疑，默认关闭：
    # 关闭时仍会秒级失败并跳过进入下一轮，仅不做永久拉黑。
    icloud_persist_registered_marks: bool = False


settings = Settings()
