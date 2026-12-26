"""
Pydantic 配置模型模块

该模块使用 Pydantic 定义了与 `config.toml` 文件结构完全对应的配置模型。
这使得配置的加载、校验和访问都变得类型安全和健壮。
"""
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator

_LOG_LEVELS = ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL")


class NapCatWSModel(BaseModel):
    """
    对应 `config.toml` 中的 `[napcat_ws]` 配置块。
    """
    uri: str
    token: str = ""
    reconnect_interval: int = 5


class BotModel(BaseModel):
    """
    对应 `config.toml` 中的 `[bot]` 配置块。
    """
    command: List[str] = Field(default_factory=lambda: ["/"])
    ignore_self_message: bool = True
    permission_denied_message: str = "权限不足，需要 {permission_name} 权限"
    # 这些名字是别的机器人的指令，看到了保持沉默，不要提示「你是不是想用」
    unknown_command_ignore: List[str] = Field(
        default_factory=lambda: ["今日猪猪", "我的猪圈"]
    )
    # 同一群两次未知指令提示的最小间隔（秒）
    unknown_command_hint_interval: int = 60


class DailyModel(BaseModel):
    """
    对应 `config.toml` 中的 `[daily]` 配置块。

    /今日运势 按用户和日期确定；/今天吃什么 从 foods 里随机。
    foods 留空时使用插件内置菜单。
    """
    salt: str = ""
    foods: List[str] = Field(default_factory=list)


class DiceModel(BaseModel):
    """/r、/骰、/coc 的限制。"""
    cooldown_seconds: int = 3
    max_dice: int = 100
    max_faces: int = 1000


class PokeModel(BaseModel):
    """戳一戳回复。poke_back 为 false 时只回文字，不回戳。"""
    cooldown_seconds: int = 20
    poke_back: bool = False


class PollModel(BaseModel):
    """群投票。未结束的投票会在 ttl_hours 后自动过期。"""
    max_concurrent: int = 3
    ttl_hours: int = 24
    max_options: int = 8


class CaptionModel(BaseModel):
    """/加字 的文字长度上限。"""
    max_chars: int = 36


class SaucenaoModel(BaseModel):
    """
    /搜源。api_key 留空时不调用 SauceNAO，并提示尚未配置。
    ascii2d_fallback 为备用，请求失败时只回复说明，不转发图片。
    """
    api_key: str = ""
    min_similarity: float = 55
    num_results: int = 6
    ascii2d_fallback: bool = True
    timeout: int = 15


class E926Model(BaseModel):
    """
    /兽图 与带标签的 /furry。e926 本身是 SFW 站点。
    username / api_key 可留空，留空时以访客身份请求。
    """
    user_agent: str = "NeoBot/1.0 (QQ furry group bot; contact: local-operator)"
    username: str = ""
    api_key: str = ""
    rate_limit_seconds: int = 8
    max_count: int = 3
    blacklist: List[str] = Field(
        default_factory=lambda: [
            "cub",
            "young",
            "child",
            "loli",
            "shota",
            "toddler",
            "baby",
            "diaper",
            "gore",
            "scat",
            "watersports",
            "urine",
        ]
    )


class MusicModel(BaseModel):
    """
    /点歌。

    base_url 留空时使用 public_base（网易云 API 兼容接口）。
    api_style=ncm 走 /search 与 /song/url；api_style=netease_url 走旧的本地 POST 协议。
    play_url_template 只在 ncm 拿不到直链时使用，{id} 会换成歌曲 ID。留空则不兜底。
    """
    base_url: str = ""
    public_base: str = "https://netease-cloud-music-api-psi-azure.vercel.app"
    api_style: str = "ncm"
    play_url_template: str = "https://api.injahow.cn/meting/?server=netease&type=url&id={id}"
    link_card: bool = True
    timeout: int = 12

    @field_validator("api_style")
    @classmethod
    def _validate_api_style(cls, value):
        if not isinstance(value, str) or value not in ("ncm", "netease_url"):
            raise ValueError("只能是 'ncm' 或 'netease_url'")
        return value


class DailyCpModel(BaseModel):
    """/今日CP 的盐。换掉会使同一天的配对改变。不是密钥。"""
    salt: str = ""


class DailyNewsSourceModel(BaseModel):
    """一条早报来源。category 只能是 international 或 domestic。"""
    name: str = ""
    url: str = ""
    category: str = "domestic"

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value):
        if not isinstance(value, str) or value not in ("international", "domestic"):
            raise ValueError("只能是 'international' 或 'domestic'")
        return value


class DailyNewsModel(BaseModel):
    """
    每天早上向指定群推送早报。默认关闭。

    groups 留空表示不发。真实群号只放在服务器的 config.toml。
    sources 留空时，插件使用内置的中新网 RSS。
    """
    enabled: bool = False
    groups: List[int] = Field(default_factory=list)
    time: str = "08:00"
    timezone: str = "Asia/Shanghai"
    max_items_international: int = 8
    max_items_domestic: int = 6
    sources: List[DailyNewsSourceModel] = Field(default_factory=list)
    request_timeout: int = 12
    send_as_forward: bool = True
    manual_cooldown_seconds: int = 600

class ReverseWSModel(BaseModel):
    """
    对应 `config.toml` 中的 `[reverse_ws]` 配置块。
    """
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=3002, ge=1, le=65535)
    token: Optional[str] = None


class RedisModel(BaseModel):
    """
    对应 `config.toml` 中的 `[redis]` 配置块。
    """
    host: str
    port: int = Field(..., ge=1, le=65535)
    db: int
    password: str
    signing_secret: str = ""  # pubsub 消息 HMAC 签名密钥；留空则回退到 password
    ssl: bool = False  # 是否启用 Redis TLS 加密连接
    ssl_ca_certs: Optional[str] = None  # 可选：自定义 CA 证书路径
    allow_unsigned_pubsub: bool = False  # 未配置签名密钥时默认拒绝 pubsub 消息（fail-closed）


class MySQLModel(BaseModel):
    """
    对应 `config.toml` 中的 `[mysql]` 配置块。
    """
    host: str
    port: int = Field(..., ge=1, le=65535)
    user: str
    password: str
    db: str
    charset: str = "utf8mb4"
    ssl: bool = False  # 是否启用 MySQL TLS 加密连接
    ssl_ca: Optional[str] = None  # 可选：自定义 CA 证书路径
    


class DockerModel(BaseModel):
    """
    对应 `config.toml` 中的 `[docker]` 配置块。
    """
    base_url: Optional[str] = None
    sandbox_image: str = "python-sandbox:latest"
    timeout: int = 10
    concurrency_limit: int = 5
    tls_verify: bool = False
    ca_cert_path: Optional[str] = None
    client_cert_path: Optional[str] = None
    client_key_path: Optional[str] = None


class BirthdayModel(BaseModel):
    """生日提醒。只存月-日，不存年份。"""
    hour: int = 9
    window_hours: int = 3
    lookahead_days: int = 30


class ChattyModel(BaseModel):
    """话痨榜只记条数。retain_days 要盖住「本周」。"""
    top_n: int = 10
    retain_days: int = 8


class ReminderModel(BaseModel):
    """/提醒 的上限。时间按 Asia/Shanghai。"""
    max_per_user: int = 8
    max_per_group: int = 40
    min_interval_minutes: int = 30


class LinkCacheModel(BaseModel):
    """
    链接解析缓存。

    ttl_seconds：解析结果保留多久。
    dedupe_seconds：同一群同一链接在这段时间内不重复解析、不重复发送。
    max_items：内存 LRU 上限。Redis 侧靠 TTL 回收。
    """
    ttl_seconds: int = 600
    dedupe_seconds: int = 180
    max_items: int = 256


class CodePyModel(BaseModel):
    """
    对应 `config.toml` 中的 `[code_py]` 配置块。

    生产环境通常没有 Docker 套接字，也没有 python-sandbox 镜像。
    默认关闭，避免启动时去连接 Docker。
    """
    enabled: bool = False


class PluginsModel(BaseModel):
    """
    对应 `config.toml` 中的 `[plugins]` 配置块。

    dirs: 外部独立插件包目录列表（每个插件为独立目录，含 manifest.json），
          相对路径按进程当前工作目录解析；不存在的目录会被跳过。
    state_file: 外部插件启用/禁用/信任状态文件路径，留空时使用
                src/neobot/core/data/plugins_state.json。
    default_isolation: 外部插件默认隔离模式：``inprocess``（进程内能力守卫）
                       或 ``process``（独立子进程）。配置为 ``process`` 时优先于
                       manifest 中的 ``inprocess`` 声明。
    require_trust_approval: 为 True 时 manifest 声明的 ``trust = "high"`` 仅视为
                            申请，需管理员通过 ``/plugin trust`` 审批后才生效。
    process_*: 进程隔离插件的默认资源限制（manifest.limits 可覆盖）。
    """
    dirs: List[str] = Field(default_factory=lambda: ["plugins"])
    state_file: str = ""
    #: 插件独立配置文件目录（<name>.toml），相对 config.toml 所在目录解析
    config_dir: str = "plugins_config"
    default_isolation: str = "inprocess"
    require_trust_approval: bool = False
    process_timeout_seconds: float = 10.0
    process_start_timeout_seconds: float = 15.0
    process_memory_mb: int = 512
    process_cpu_seconds: int = 30
    process_open_files: int = 128

    @field_validator("default_isolation")
    @classmethod
    def _validate_default_isolation(cls, value):
        if not isinstance(value, str) or value not in ("inprocess", "process"):
            raise ValueError("只能是 'inprocess' 或 'process'")
        return value

class ImageManagerModel(BaseModel):
    """
    对应 `config.toml` 中的 `[image_manager]` 配置块。
    """
    image_height: int = 1920
    image_width: int = 1080


class ThreadingModel(BaseModel):
    """
    对应 `config.toml` 中的 `[threading]` 配置块。
    """
    max_workers: int = Field(default=10, ge=1, le=100)
    client_max_workers: int = Field(default=5, ge=1, le=50)
    thread_name_prefix: str = "NeoBot-Thread"


class BilibiliModel(BaseModel):
    """
    对应 `config.toml` 中的 `[bilibili]` 配置块。
    """
    sessdata: Optional[str] = None
    bili_jct: Optional[str] = None
    buvid3: Optional[str] = None
    dedeuserid: Optional[str] = None


class DouyinModel(BaseModel):
    """
    对应 `config.toml` 中的 `[douyin]` 配置块。
    """
    api_key: str = ""  # douyin2api 服务密钥（https://dy-api.d1ck.top），留空则跳过该解析通道
    qzqi_api_key: str = ""  # 远梦API（https://api.qzqi.com）DouYinVideo 接口密钥，留空则跳过该解析通道
    makuo_token: str = ""  # makuo API（https://api.makuo.cc）接口令牌，留空则跳过该解析通道


class JinmanModel(BaseModel):
    """
    对应 `config.toml` 中的 `[jinman]` 配置块。

    禁漫天堂（JMComic）PDF 解析插件使用的自建 JMComic-Api 服务配置。
    服务仓库：https://github.com/FfmpegZZZ/JMComic-Api
    """
    api_base: str = "http://127.0.0.1:8699"  # JMComic-Api 服务地址
    timeout: int = 600  # PDF 生成超时（秒），首本生成需下载全部图片


class EhentaiModel(BaseModel):
    """
    对应 `config.toml` 中的 `[ehentai]` 配置块。

    E-Hentai / ExHentai 画廊解析插件使用的自建 RESTful-ehentai-api 服务配置。
    服务仓库：https://github.com/bandcomic/RESTful-ehentai-api
    """
    api_base: str = "http://127.0.0.1:8677"  # RESTful-ehentai-api 服务地址
    timeout: int = 30  # 画廊详情请求超时（秒）
    cookie: str = ""  # 可选：E-Hentai/ExHentai Cookie（访问 ExHentai 全部内容需要）


class DivingFishModel(BaseModel):
    """
    对应 `config.toml` 中的 `[divingfish]` 配置块。

    水鱼查分器（diving-fish.com）OAuth 配置，maimaiDX B50 查分插件使用。
    申请入口：https://auth.diving-fish.com/console
    """
    client_id: str = ""  # 水鱼开发者控制台应用 ID
    client_secret: str = ""  # 机密客户端凭据，仅存服务端
    auth_base: str = "https://auth.diving-fish.com"  # 授权服务器
    api_base: str = "https://www.diving-fish.com/api/maimaidxprober"  # 查分器 API


class LocalFileServerModel(BaseModel):
    """
    对应 `config.toml` 中的 `[local_file_server]` 配置块。
    """
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=3003, ge=1, le=65535)
    # NapCat 等外部服务访问本文件服务器时使用的地址。
    # 留空时默认使用 http://127.0.0.1:{port}（适用于 NapCat 与 NeoBot 同机且 NapCat 为 host 网络）。
    # 若 NapCat 是独立容器，请配置为宿主机可达地址，如 http://<宿主机IP>:3003
    base_url: str = ""


class DiscordModel(BaseModel):
    """
    对应 `config.toml` 中的 `[discord]` 配置块。
    """
    enabled: bool = False
    token: str = ""
    proxy: Optional[str] = None
    proxy_type: str = "http"


class TelegramModel(BaseModel):
    """
    对应 `config.toml` 中的 `[telegram]` 配置块。
    """
    enabled: bool = False
    token: str = ""
    proxy: Optional[str] = None
    api_base_url: str = "https://api.telegram.org"
    poll_timeout: int = Field(default=30, ge=1)

    @field_validator("api_base_url")
    @classmethod
    def _validate_api_base_url(cls, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("不能为空，需为 http(s) URL")
        lowered = value.strip().lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            raise ValueError("必须以 http:// 或 https:// 开头")
        return value.strip().rstrip("/")


class CrossPlatformMapping(BaseModel):
    """
    跨平台映射配置
    """
    qq_group_id: int
    name: str


class TranslationModel(BaseModel):
    """
    翻译配置
    """
    enabled: bool = True
    api_key: str = ""
    api_url: str = ""
    model: str = "deepseek-chat"


class CrossPlatformModel(BaseModel):
    """
    对应 `config.toml` 中的 `[cross_platform]` 配置块。
    """
    enabled: bool = False
    mappings: Optional[dict[int, CrossPlatformMapping]] = None
    translation: TranslationModel = Field(default_factory=TranslationModel)


class LoggingModel(BaseModel):
    """
    对应 `config.toml` 中的 `[logging]` 配置块。
    """
    level: str = "INFO"
    file_level: str = "INFO"
    console_level: str = "INFO"
    # 日志文件保留天数，超过后由 loguru 自动删除
    retention_days: int = 7

    @field_validator("level", "file_level", "console_level")
    @classmethod
    def _validate_level(cls, value):
        if not isinstance(value, str) or value.strip().upper() not in _LOG_LEVELS:
            raise ValueError("日志级别只能是: " + " / ".join(_LOG_LEVELS))
        return value.strip().upper()


class McCInstanceModel(BaseModel):
    """
    对应 `[mcc_adapter.instances]` 中的单个 MCC 实例配置。

    每个 MCC 机器人一个实例：角色名、MCP 端点、鉴权、可用群与触发词。
    """
    name: str = "default"
    role_name: str = ""
    enabled: bool = True
    url: str = "http://127.0.0.1:33333/mcp"
    auth_token: str = ""
    timeout_ms: int = 10000
    groups: List[int] = Field(default_factory=list)
    trigger_words: List[str] = Field(default_factory=lambda: ["luoxiaolei"])
    # 是否开放挂机点菜单/传送（挂机点为部分组织私有资源）
    afk_enabled: bool = True


class McCWikiModel(BaseModel):
    """
    对应 `[mcc_adapter.wiki]`：MCC Agent 的 DokuWiki 知识库（JSON-RPC API）。

    鉴权二选一：
    - token：Bearer token（优先）
    - username/password：先尝试 core.login 会话，失败时回退 HTTP Basic
    """
    enabled: bool = False
    base_url: str = "https://mcnnyy2.yyrain.cn/lib/exe/jsonrpc.php"
    username: str = ""
    password: str = ""
    token: str = ""
    timeout_ms: int = 10000


class McCMapModel(BaseModel):
    """
    对应 `[mcc_adapter.map]`：实时地图（BlueMap）数据源。

    - players.json：在线玩家列表（含坐标）
    - markers.json：服务器标记；folia-regions 的 detail 内含每个已加载区域的
      TPS / MSPT / 区块数 / 实体数 / 玩家数
    """
    enabled: bool = False
    base_url: str = "https://map.mgcraft.net"
    world: str = "world"
    cache_seconds: int = 30
    timeout_ms: int = 10000


class McCAdapterModel(BaseModel):
    """
    对应 `config.toml` 中的 `[mcc_adapter]` 配置块。

    MCC 能力已解耦到独立程序 mcc-service：本配置只包含服务端点与鉴权，
    实例列表由 mcc-service 的 /api/instances 提供。

    neobot 仅保留两项职责：
    1. 签发登录密钥（私聊"登录" → POST /api/auth/issue，走 panel_token 鉴权）
    2. 只读 agent 查询服务器消息（/ag，走 service_token 鉴权，固定 public 实例）
    """
    enabled: bool = False
    service_url: str = "http://127.0.0.1:8800"
    # agent 查询用（管理员 token）
    service_token: str = ""
    # 签发登录密钥用（面板 token，POST /api/auth/issue）
    panel_token: str = ""
    timeout_ms: int = 10000
    listener_ignore_senders: List[str] = Field(default_factory=list)


class ConfigModel(BaseModel):
    """
    顶层配置模型，整合了所有子配置块。
    """
    napcat_ws: NapCatWSModel
    bot: BotModel
    redis: RedisModel
    mysql: MySQLModel
    docker: DockerModel
    code_py: CodePyModel = Field(default_factory=CodePyModel)
    plugins: PluginsModel = Field(default_factory=PluginsModel)
    link_cache: LinkCacheModel = Field(default_factory=LinkCacheModel)
    reminder: ReminderModel = Field(default_factory=ReminderModel)
    chatty: ChattyModel = Field(default_factory=ChattyModel)
    birthday: BirthdayModel = Field(default_factory=BirthdayModel)
    image_manager: ImageManagerModel
    reverse_ws: ReverseWSModel
    threading: ThreadingModel = Field(default_factory=ThreadingModel)
    bilibili: BilibiliModel = Field(default_factory=BilibiliModel)
    douyin: DouyinModel = Field(default_factory=DouyinModel)
    jinman: JinmanModel = Field(default_factory=JinmanModel)
    ehentai: EhentaiModel = Field(default_factory=EhentaiModel)
    divingfish: DivingFishModel = Field(default_factory=DivingFishModel)
    local_file_server: LocalFileServerModel = Field(default_factory=LocalFileServerModel)
    discord: DiscordModel = Field(default_factory=DiscordModel)
    telegram: TelegramModel = Field(default_factory=TelegramModel)
    cross_platform: CrossPlatformModel = Field(default_factory=CrossPlatformModel)
    logging: LoggingModel = Field(default_factory=LoggingModel)
    mcc_adapter: McCAdapterModel = Field(default_factory=McCAdapterModel)
    daily: DailyModel = Field(default_factory=DailyModel)
    dice: DiceModel = Field(default_factory=DiceModel)
    poke: PokeModel = Field(default_factory=PokeModel)
    poll: PollModel = Field(default_factory=PollModel)
    caption: CaptionModel = Field(default_factory=CaptionModel)
    saucenao: SaucenaoModel = Field(default_factory=SaucenaoModel)
    e926: E926Model = Field(default_factory=E926Model)
    music: MusicModel = Field(default_factory=MusicModel)
    daily_cp: DailyCpModel = Field(default_factory=DailyCpModel)
    daily_news: DailyNewsModel = Field(default_factory=DailyNewsModel)
