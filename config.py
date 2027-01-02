"""Application configuration and logging setup for the Cricket Player Database bot."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

SUPPORTED_FORMATS: tuple[str, ...] = ("odi", "test", "t20", "ipl")

FORMAT_LABELS: dict[str, str] = {
    "odi": "ODI",
    "test": "TEST",
    "t20": "T20",
    "ipl": "IPL",
}

FORMAT_FILES: dict[str, str] = {
    fmt: f"{fmt}_players.json" for fmt in SUPPORTED_FORMATS
}

BATTING_POSITIONS: tuple[str, ...] = ("1", "2", "3", "4", "5", "6", "7", "8")

BOWLING_ARMS: tuple[str, ...] = ("right-arm", "left-arm")

BOWLING_STYLE_KEYS: tuple[str, ...] = (
    "fast",
    "fast-medium",
    "medium",
    "medium-fast",
    "off-spin",
    "leg-spin",
    "left-arm orthodox",
    "chinaman",
)


def _parse_int_env(name: str, default: int, *, min_value: int = 0, max_value: int = 100) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logging.getLogger(__name__).warning(
            "Invalid integer for %s=%r; falling back to %d", name, raw, default
        )
        return default
    if not (min_value <= value <= max_value):
        logging.getLogger(__name__).warning(
            "%s=%d outside [%d, %d]; falling back to %d",
            name,
            value,
            min_value,
            max_value,
            default,
        )
        return default
    return value


def _parse_float_env(
    name: str, default: float, *, min_value: float = 0.0, max_value: float = 1.0
) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        logging.getLogger(__name__).warning(
            "Invalid float for %s=%r; falling back to %.2f", name, raw, default
        )
        return default
    if not (min_value <= value <= max_value):
        logging.getLogger(__name__).warning(
            "%s=%.2f outside [%.2f, %.2f]; falling back to %.2f",
            name,
            value,
            min_value,
            max_value,
            default,
        )
        return default
    return value


def _parse_optional_int_env(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        logging.getLogger(__name__).warning(
            "Ignoring non-numeric value for %s=%r", name, raw
        )
        return None


@dataclass(frozen=True)
class ThresholdConfig:
    """Configurable suitability & role thresholds (0-100) for capability detection."""

    batting_suitability: int = 60
    bowling_suitability: int = 60
    wicketkeeping_suitability: int = 60
    fielding_suitability: int = 60
    allrounder_threshold: int = 80
    allrounder_balance_tolerance: int = 0


@dataclass(frozen=True)
class Settings:
    """Runtime configuration loaded from environment variables."""

    telegram_bot_token: str = ""
    owner_id: int | None = None
    telegram_webhook_secret: str = ""
    webapp_url: str = ""
    render_external_url: str = ""
    bot_mode: str = "auto"
    web_port: int | None = None
    database_url: str = ""
    admins_file: Path = BASE_DIR / "admins.json"
    user_cards_file: Path = BASE_DIR / "user_cards.json"
    user_balances_file: Path = BASE_DIR / "user_balances.json"
    market_file: Path = BASE_DIR / "daily_market.json"
    auctions_file: Path = BASE_DIR / "auctions.json"
    user_clubhouse_file: Path = BASE_DIR / "user_clubhouse.json"
    user_profiles_file: Path = BASE_DIR / "user_profiles.json"
    leagues_file: Path = BASE_DIR / "league_lobbies.json"
    pvp_matches_file: Path = BASE_DIR / "pvp_matches.json"
    draft_sessions_file: Path = BASE_DIR / "draft_sessions.json"
    user_store_file: Path = BASE_DIR / "user_store.json"
    github_token: str = ""
    github_owner: str = "minimalar"
    github_repo: str = "cricpics"
    github_branch: str = "main"
    github_image_dir: str = "players"
    datasets_dir: Path = BASE_DIR / "datasets"
    thresholds: ThresholdConfig = field(default_factory=ThresholdConfig)
    fuzzy_match_threshold: float = 0.62
    max_search_suggestions: int = 5
    user_spawn_threshold: int = 30
    gc_spawn_threshold: int = 100
    spawn_options_count: int = 4
    spawn_timeout_seconds: int = 300
    search_duration_seconds: int = 3600
    league_prize_counters: int = 200
    draft_gauntlet_counters: int = 50
    min_draft_cards: int = 15
    log_level: str = "INFO"

    @property
    def effective_bot_mode(self) -> str:
        """Resolve whether the bot should run in `'webhook'` or `'polling'` mode."""
        mode = self.bot_mode.strip().casefold()
        if mode in {"webhook", "polling"}:
            return mode
        if self.render_external_url and self.web_port is not None:
            return "webhook"
        return "polling"

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "Settings":
        """Load settings from `.env` (if present) and process environment variables."""
        target_env = env_path or (BASE_DIR / ".env")
        if target_env.exists():
            load_dotenv(dotenv_path=target_env, override=False)

        image_dir = os.getenv("GITHUB_IMAGE_DIR", "players").strip().strip("/")
        datasets_raw = os.getenv("DATASETS_DIR", "").strip()
        datasets_dir = Path(datasets_raw) if datasets_raw else (BASE_DIR / "datasets")
        admins_raw = os.getenv("ADMINS_FILE", "").strip()
        admins_file = Path(admins_raw) if admins_raw else (BASE_DIR / "admins.json")
        cards_raw = os.getenv("USER_CARDS_FILE", "").strip()
        user_cards_file = Path(cards_raw) if cards_raw else (BASE_DIR / "user_cards.json")
        balances_raw = os.getenv("USER_BALANCES_FILE", "").strip()
        user_balances_file = (
            Path(balances_raw) if balances_raw else (BASE_DIR / "user_balances.json")
        )
        market_raw = os.getenv("MARKET_FILE", "").strip()
        market_file = Path(market_raw) if market_raw else (BASE_DIR / "daily_market.json")
        auctions_raw = os.getenv("AUCTIONS_FILE", "").strip()
        auctions_file = Path(auctions_raw) if auctions_raw else (BASE_DIR / "auctions.json")
        club_raw = os.getenv("USER_CLUBHOUSE_FILE", "").strip()
        user_clubhouse_file = (
            Path(club_raw) if club_raw else (BASE_DIR / "user_clubhouse.json")
        )
        profiles_raw = os.getenv("USER_PROFILES_FILE", "").strip()
        user_profiles_file = (
            Path(profiles_raw) if profiles_raw else (BASE_DIR / "user_profiles.json")
        )
        leagues_raw = os.getenv("LEAGUES_FILE", "").strip()
        leagues_file = (
            Path(leagues_raw) if leagues_raw else (BASE_DIR / "league_lobbies.json")
        )
        pvp_raw = os.getenv("PVP_MATCHES_FILE", "").strip()
        pvp_matches_file = (
            Path(pvp_raw) if pvp_raw else (BASE_DIR / "pvp_matches.json")
        )
        draft_raw = os.getenv("DRAFT_SESSIONS_FILE", "").strip()
        draft_sessions_file = (
            Path(draft_raw) if draft_raw else (BASE_DIR / "draft_sessions.json")
        )
        store_raw = os.getenv("USER_STORE_FILE", "").strip()
        user_store_file = (
            Path(store_raw) if store_raw else (BASE_DIR / "user_store.json")
        )

        thresholds = ThresholdConfig(
            batting_suitability=_parse_int_env("BATTING_SUITABILITY_THRESHOLD", 60),
            bowling_suitability=_parse_int_env("BOWLING_SUITABILITY_THRESHOLD", 60),
            wicketkeeping_suitability=_parse_int_env("WICKETKEEPING_SUITABILITY_THRESHOLD", 60),
            fielding_suitability=_parse_int_env("FIELDING_SUITABILITY_THRESHOLD", 60),
            allrounder_threshold=_parse_int_env("ALLROUNDER_THRESHOLD", 80),
            allrounder_balance_tolerance=_parse_int_env(
                "ALLROUNDER_BALANCE_TOLERANCE", 0, min_value=0, max_value=50
            ),
        )

        render_external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        raw_webapp = os.getenv("WEBAPP_URL", "").strip()
        if not raw_webapp:
            if render_external_url:
                raw_webapp = f"{render_external_url}/webapp"
            else:
                vercel_host = (
                    os.getenv("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
                    or os.getenv("VERCEL_URL", "").strip()
                )
                if vercel_host:
                    host_clean = (
                        vercel_host.removeprefix("https://")
                        .removeprefix("http://")
                        .rstrip("/")
                    )
                    raw_webapp = f"https://{host_clean}/webapp"

        raw_mode = os.getenv("BOT_MODE", "auto").strip().casefold()
        bot_mode = raw_mode if raw_mode in {"auto", "polling", "webhook"} else "auto"

        raw_port = (
            os.getenv("WEB_PORT", "").strip()
            or os.getenv("SERVER_PORT", "").strip()
            or os.getenv("PORT", "").strip()
        )
        web_port: int | None = None
        if raw_port:
            try:
                parsed_port = int(raw_port)
                if 1 <= parsed_port <= 65535:
                    web_port = parsed_port
            except ValueError:
                logging.getLogger(__name__).warning(
                    "Ignoring invalid port env value: %r", raw_port
                )

        return cls(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            owner_id=_parse_optional_int_env("OWNER_ID"),
            telegram_webhook_secret=os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip(),
            webapp_url=raw_webapp,
            render_external_url=render_external_url,
            bot_mode=bot_mode,
            web_port=web_port,
            database_url=(
                os.getenv("AIVEN_DATABASE_URL", "").strip()
                or os.getenv("DATABASE_URL", "").strip()
            ),
            admins_file=admins_file,
            user_cards_file=user_cards_file,
            user_balances_file=user_balances_file,
            market_file=market_file,
            auctions_file=auctions_file,
            user_clubhouse_file=user_clubhouse_file,
            user_profiles_file=user_profiles_file,
            leagues_file=leagues_file,
            pvp_matches_file=pvp_matches_file,
            draft_sessions_file=draft_sessions_file,
            user_store_file=user_store_file,
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            github_owner=os.getenv("GITHUB_OWNER", "minimalar").strip() or "minimalar",
            github_repo=os.getenv("GITHUB_REPO", "cricpics").strip() or "cricpics",
            github_branch=os.getenv("GITHUB_BRANCH", "main").strip() or "main",
            github_image_dir=image_dir,
            datasets_dir=datasets_dir,
            thresholds=thresholds,
            fuzzy_match_threshold=_parse_float_env("FUZZY_MATCH_THRESHOLD", 0.62),
            max_search_suggestions=_parse_int_env(
                "MAX_SEARCH_SUGGESTIONS", 5, min_value=1, max_value=15
            ),
            user_spawn_threshold=_parse_int_env(
                "USER_SPAWN_MESSAGE_THRESHOLD", 30, min_value=1, max_value=10000
            ),
            gc_spawn_threshold=_parse_int_env(
                "GC_SPAWN_MESSAGE_THRESHOLD", 100, min_value=1, max_value=100000
            ),
            spawn_options_count=_parse_int_env(
                "SPAWN_OPTIONS_COUNT", 4, min_value=2, max_value=6
            ),
            spawn_timeout_seconds=_parse_int_env(
                "SPAWN_TIMEOUT_SECONDS", 300, min_value=30, max_value=86400
            ),
            search_duration_seconds=_parse_int_env(
                "SEARCH_DURATION_SECONDS", 3600, min_value=0, max_value=86400
            ),
            league_prize_counters=_parse_int_env(
                "LEAGUE_PRIZE_COUNTERS", 200, min_value=1, max_value=100000
            ),
            draft_gauntlet_counters=_parse_int_env(
                "DRAFT_GAUNTLET_COUNTERS", 50, min_value=1, max_value=100000
            ),
            min_draft_cards=_parse_int_env(
                "MIN_DRAFT_CARDS", 15, min_value=11, max_value=100
            ),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )


class SecretRedactingFilter(logging.Filter):
    """Ensure configured secret tokens are never emitted in log records."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        if isinstance(record.msg, str):
            for secret in self._secrets:
                if secret in record.msg:
                    record.msg = record.msg.replace(secret, "[REDACTED]")
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._redact_value(v) for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(self._redact_value(v) for v in record.args)
        return True

    def _redact_value(self, value: object) -> object:
        if isinstance(value, str):
            for secret in self._secrets:
                if secret in value:
                    value = value.replace(secret, "[REDACTED]")
        return value


def configure_logging(app_settings: Settings | None = None) -> None:
    """Configure application logging with secret redaction and quiet HTTP client logs."""
    cfg = app_settings or settings
    level = getattr(logging, cfg.log_level, logging.INFO)

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    secret_filter = SecretRedactingFilter(
        (
            cfg.telegram_bot_token,
            cfg.github_token,
            cfg.database_url,
            cfg.telegram_webhook_secret,
        )
    )
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        handler.addFilter(secret_filter)

    # Prevent httpx/httpcore from logging Telegram Bot API URLs containing the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


settings = Settings.from_env()
