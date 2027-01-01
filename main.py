"""Application entry point for the Cricket Player Database & Flex Card Telegram Bot."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from telegram import BotCommand, MenuButtonDefault, MenuButtonWebApp, Update, WebAppInfo
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import Settings, configure_logging, settings
from handlers import CallbackDeduplicator
from handlers.addplayer import build_addplayer_conversation_handler
from handlers.admin import admins_command, demote_command, promote_command
from handlers.collection import (
    givecard_command,
    mycards_command,
    mycards_filter_callback,
)
from handlers.editplayer import build_editplayer_conversation_handler
from handlers.flex import (
    flex_command,
    flex_format_callback,
    flex_suggestion_callback,
)
from handlers.inspect import (
    inspect_command,
    inspect_format_callback,
    inspect_suggestion_callback,
)
from handlers.players import players_command, players_filter_callback
from handlers.spawn import (
    group_message_tracker,
    spawn_option_callback,
    testspawn_command,
    win_command,
)
from handlers.start import start_command
from services.admin_manager import AdminManager
from services.collection_manager import CollectionManager
from services.database import PostgresDatabase
from services.dataset_manager import DatasetManager
from services.github_upload import GitHubUploader
from services.spawn_manager import SpawnManager

logger = logging.getLogger(__name__)


BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("start", "Welcome message and bot guide"),
    BotCommand("flex", "View a flex card you own"),
    BotCommand("mycards", "View all cards in your collection"),
    BotCommand("win", "Claim an active group card drop"),
    BotCommand("players", "Browse registered players and formats"),
    BotCommand("addplayer", "Register a new player (admins only)"),
    BotCommand("editplayer", "Update player image or stats (admins only)"),
    BotCommand("inspect", "Inspect stored player ratings (admins only)"),
    BotCommand("givecard", "Grant a card for testing (admins only)"),
    BotCommand("testspawn", "Trigger a test drop in a group (admins only)"),
    BotCommand("admins", "View bot owner and promoted admins"),
    BotCommand("promote", "Promote a user to admin (owner only)"),
    BotCommand("demote", "Demote a promoted admin (owner only)"),
)


async def _post_init(application: Application) -> None:
    """Publish Telegram bot slash commands and optional Web App menu button."""
    await application.bot.set_my_commands(list(BOT_COMMANDS))
    cfg = application.bot_data.get("settings")
    webapp_url = cfg.webapp_url if isinstance(cfg, Settings) else ""
    try:
        if webapp_url.startswith("https://"):
            await application.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Card Vault", web_app=WebAppInfo(url=webapp_url)
                )
            )
        else:
            await application.bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception as exc:
        logger.warning("Could not update chat menu button: %s", exc)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log uncaught handler errors safely and inform the user when possible."""
    logger.exception("Unhandled exception while processing update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ An unexpected error occurred while processing your request. Please try again."
            )
        except Exception:
            pass


def build_application(
    app_settings: Settings | None = None,
    *,
    serverless: bool = False,
    db: PostgresDatabase | None = None,
) -> Application:
    """Build and wire the `python-telegram-bot` Application for polling or serverless webhook."""
    cfg = app_settings or settings
    if not cfg.telegram_bot_token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set. Configure it in .env or environment variables."
        )

    active_db = db
    if active_db is None and cfg.database_url:
        active_db = PostgresDatabase(cfg.database_url)
        active_db.ensure_schema()

    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=active_db)
    dataset_manager.ensure_datasets_exist()

    admin_manager = AdminManager(
        owner_id=cfg.owner_id, admins_file=cfg.admins_file, db=active_db
    )
    admin_manager.ensure_initialized()

    collection_manager = CollectionManager(
        cards_file=cfg.user_cards_file, db=active_db
    )
    collection_manager.ensure_initialized()

    spawn_manager = SpawnManager(
        user_threshold=cfg.user_spawn_threshold,
        gc_threshold=cfg.gc_spawn_threshold,
        options_count=cfg.spawn_options_count,
        spawn_timeout_seconds=cfg.spawn_timeout_seconds,
        db=active_db,
    )

    github_uploader = GitHubUploader(app_settings=cfg)

    builder = (
        Application.builder()
        .token(cfg.telegram_bot_token)
        .connect_timeout(20.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .media_write_timeout(30.0)
    )
    if serverless:
        builder = builder.updater(None)
    else:
        builder = builder.post_init(_post_init)

    application = builder.build()

    application.bot_data["settings"] = cfg
    if active_db is not None:
        application.bot_data["database"] = active_db
    application.bot_data["dataset_manager"] = dataset_manager
    application.bot_data["admin_manager"] = admin_manager
    application.bot_data["collection_manager"] = collection_manager
    application.bot_data["spawn_manager"] = spawn_manager
    application.bot_data["github_uploader"] = github_uploader
    application.bot_data["callback_dedup"] = CallbackDeduplicator()

    # Register command and callback handlers before ConversationHandler so normal
    # commands like /flex or /players remain accessible at any time.
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("flex", flex_command))
    application.add_handler(CommandHandler("mycards", mycards_command))
    application.add_handler(CommandHandler("win", win_command))
    application.add_handler(CommandHandler("players", players_command))
    application.add_handler(CommandHandler("inspect", inspect_command))
    application.add_handler(CommandHandler("givecard", givecard_command))
    application.add_handler(CommandHandler("testspawn", testspawn_command))
    application.add_handler(CommandHandler("promote", promote_command))
    application.add_handler(CommandHandler("demote", demote_command))
    application.add_handler(CommandHandler("admins", admins_command))
    application.add_handler(
        CallbackQueryHandler(
            flex_format_callback, pattern=r"^flx:(odi|test|t20|ipl):[0-9a-f]{12}$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            flex_suggestion_callback, pattern=r"^sug:[0-9a-f]{12}$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            inspect_format_callback, pattern=r"^ins:(odi|test|t20|ipl):[0-9a-f]{12}$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            inspect_suggestion_callback, pattern=r"^ins_sug:[0-9a-f]{12}$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            players_filter_callback, pattern=r"^plr:(all|odi|test|t20|ipl)$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            mycards_filter_callback, pattern=r"^myc:\d+:(all|odi|test|t20|ipl)$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            spawn_option_callback, pattern=r"^spn:[0-9a-f]{10}:\d+$"
        )
    )
    application.add_handler(build_addplayer_conversation_handler())
    application.add_handler(build_editplayer_conversation_handler())
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & ~filters.COMMAND
            & ~filters.StatusUpdate.ALL
            & ~filters.CaptionRegex(r"^/"),
            group_message_tracker,
        ),
        group=1,
    )
    application.add_error_handler(error_handler)

    return application


async def _run_polling_and_web(application: Application, cfg: Settings) -> None:
    """Run Telegram long polling and the FastAPI Web App server together in one process."""
    import uvicorn

    from api.index import app as fastapi_app
    from api.index import set_shared_db

    assert cfg.web_port is not None
    active_db = application.bot_data.get("database")
    if isinstance(active_db, PostgresDatabase):
        set_shared_db(active_db)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    uvi_config = uvicorn.Config(
        fastapi_app,
        host="0.0.0.0",
        port=cfg.web_port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uvi_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    async def _serve_web() -> None:
        try:
            await server.serve()
        except (OSError, SystemExit) as exc:
            logger.warning(
                "Web server could not bind port %d (%s); bot polling continues normally.",
                cfg.web_port,
                exc,
            )

    web_task: asyncio.Task[None] | None = None
    async with application:
        await _post_init(application)
        await application.start()
        try:
            assert application.updater is not None
            await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)

            web_task = asyncio.create_task(_serve_web())
            logger.info(
                "Web server active on 0.0.0.0:%d (/webapp, /api/health)",
                cfg.web_port,
            )

            try:
                await stop_event.wait()
            except asyncio.CancelledError:
                pass
        finally:
            server.should_exit = True
            if web_task is not None:
                try:
                    await asyncio.wait_for(web_task, timeout=5.0)
                except (asyncio.TimeoutError, Exception):
                    web_task.cancel()
            if application.updater is not None and application.updater.running:
                await application.updater.stop()
            if application.running:
                await application.stop()


def main() -> int:
    """Initialize logging, build the bot application, and start polling (+ optional web UI)."""
    configure_logging(settings)

    try:
        application = build_application(settings)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    if settings.owner_id is None:
        logger.warning(
            "OWNER_ID is not set; /promote, /demote, and /addplayer will deny access until configured."
        )
    if not settings.github_token:
        logger.warning(
            "GITHUB_TOKEN is empty; /addplayer image uploads will fail until configured."
        )

    storage_label = "postgresql" if settings.database_url else str(settings.datasets_dir)
    logger.info(
        "Starting Cricket Player Database Bot (storage=%s, repo=%s/%s@%s, web_port=%s)",
        storage_label,
        settings.github_owner,
        settings.github_repo,
        settings.github_branch,
        settings.web_port,
    )
    try:
        if settings.web_port is not None:
            try:
                asyncio.run(_run_polling_and_web(application, settings))
            except KeyboardInterrupt:
                logger.info("Bot stopped by interrupt signal.")
        else:
            application.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        active_db = application.bot_data.get("database")
        if isinstance(active_db, PostgresDatabase):
            active_db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
