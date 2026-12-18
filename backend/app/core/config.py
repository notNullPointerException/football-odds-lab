import os
import subprocess
from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings

_BACKEND_DIR = Path(__file__).resolve().parents[2]


def _detect_env() -> str:
    """test / master。

    显式 APP_ENV 优先；否则看当前 git 分支：master → master，其他 → test。
    香港服务器没有 .git，由 systemd 固定 APP_ENV=master。
    """
    forced = os.getenv("APP_ENV", "").strip().lower()
    if forced in {"test", "master"}:
        return forced
    try:
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=_BACKEND_DIR,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
    except Exception:
        branch = ""
    return "master" if branch == "master" else "test"


_APP_ENV = _detect_env()
_ENV_FILES = tuple(
    str(path)
    for path in (_BACKEND_DIR / ".env", _BACKEND_DIR / f".env.{_APP_ENV}")
    if path.exists()
)


class Settings(BaseSettings):
    # 当前生效的配置档：test / master
    app_env: str = _APP_ENV

    # 数据库
    db_host: str = "localhost"
    db_port: int = 3306
    db_user: str = "root"
    db_password: str = ""
    db_name: str = "football"
    # DB_HOST=localhost 时走 Unix socket。MySQL 的 host 匹配无法区分
    # 本机 socket 和 127.0.0.1 TCP，只有 socket 才能在 skip_name_resolve
    # 打开后把管理账号和对外只读账号隔离开。
    db_unix_socket: str = "/tmp/mysql.sock"

    # API-Football
    api_football_key: str = ""
    api_football_base_url: str = ""

    # 体彩 webapi 对海外 IP 返 567（EdgeOne WAF），只有大陆出口能取数。
    # 部署到香港时填大陆中转，如 http://1.2.3.4:3128；留空 = 直连（本机/大陆机行为不变）。
    # ⚠️ 只作用于 webapi.sporttery.cn 的请求，别设全局 HTTPS_PROXY ——
    #    那会把 DeepSeek / API-Football 也绕进大陆，平白增加延迟和故障点。
    sporttery_proxy: str = ""

    # 500 欧赔对海外 IP 会超时 / 返 567，和体彩一样走大陆中转。
    # 留空则复用 sporttery_proxy；两者都空 = 直连。
    eu_odds_proxy: str = ""

    # DeepSeek
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-chat"

    # 定时任务总开关：维护/双机并行验证时设 false，避免两套调度同时跑（重复烧 LLM、抢写库）
    scheduler_enabled: bool = True

    # 缓存
    cache_ttl: int = 3600

    # 邮件（找回密码验证码）
    # console = 只把验证码打到日志（本地开发）；resend = 走 Resend API（线上）
    mail_backend: str = "console"
    resend_api_key: str = ""
    mail_from: str = "AI Football <noreply@zq168ai.com>"
    mail_reply_to: str = "contact@zq168ai.com"
    # 全站每天最多发多少封，防止找回接口被刷爆邮件额度
    mail_daily_limit: int = 100

    # Redis
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str = ""

    @property
    def db_url(self) -> str:
        user = quote_plus(self.db_user)
        password = quote_plus(self.db_password)
        if self.db_host == "localhost" and self.db_unix_socket:
            return (
                f"mysql+pymysql://{user}:{password}@/{self.db_name}"
                f"?unix_socket={quote_plus(self.db_unix_socket)}"
            )
        return (
            f"mysql+pymysql://{user}:{password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    class Config:
        # 先读 .env（公共/兜底），再用 .env.test 或 .env.master 覆盖
        env_file = _ENV_FILES
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()
