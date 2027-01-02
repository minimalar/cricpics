"""Application entry point for the Cricket Player Database & Flex Card Telegram Bot."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import asyncio
import logging
import signal
import sys

from telegram import Bot, BotCommand, MenuButtonDefault, MenuButtonWebApp, Update, WebAppInfo
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import Settings, configure_logging, settings
from handlers import CallbackDeduplicator
from handlers.addplayer import build_addplayer_conversation_handler
from handlers.admin import (
    ADMIN_ONLY_BOT_COMMANDS,
    OWNER_ONLY_BOT_COMMANDS,
    PUBLIC_BOT_COMMANDS,
    admins_command,
    cben_command,
    demote_command,
    promote_command,
    sync_all_command_menus,
)
from handlers.collection import (
    givecard_command,
    mycards_command,
    mycards_filter_callback,
)
from handlers.clubhouse import clubhouse_callback, clubhouse_command
from handlers.contracts import (
    addcontract_command,
    contracted_callback,
    contracted_command,
    settle_ended_auctions_and_notify,
)
from handlers.draft import draft_callback, draftduel_challenge_callback, draftduel_command
from handlers.economy import (
    addcash_command,
    bal_command,
    market_command,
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
from handlers.league import league_callback, league_command, tord_callback
from handlers.players import players_command, players_filter_callback
from handlers.pvp import pord_callback, pvp_callback, vs_command
from handlers.removeplayer import removeplayer_callback, removeplayer_command
from handlers.search import (
    process_due_searches,
    search_choice_callback,
    search_command,
    search_duel_callback,
)
from handlers.spawn import (
    group_message_tracker,
    spawn_option_callback,
    testspawn_command,
    win_command,
)
from handlers.start import (
    ONBOARD_CLUBHOUSE_NAME,
    onboard_cancel_command,
    onboard_clubhouse_name_handler,
    setclub_command,
    start_command,
)
from services.admin_manager import AdminManager
from services.auction_manager import AuctionManager
from services.clubhouse_manager import ClubhouseManager
from services.collection_manager import CollectionManager
from services.currency_manager import CurrencyManager
from services.database import PostgresDatabase
from services.dataset_manager import DatasetManager
from services.github_upload import GitHubUploader
from services.league_manager import LeagueManager
from services.market_manager import MarketManager
from services.players_registry import load_master_players
from services.pvp_draft_manager import DraftManager, PvPManager
from services.search_manager import SearchManager
from services.spawn_manager import SpawnManager
from services.user_store import UserStateStore

logger = logging.getLogger(__name__)


BOT_COMMANDS: tuple[BotCommand, ...] = PUBLIC_BOT_COMMANDS


async def _search_worker_loop(
    app_or_getter: Application | Callable[[], Awaitable[Application]],
    stop_event: asyncio.Event | None = None,
) -> None:
    """Periodically check due 1-hour `/search` jobs and settled weekly auctions."""
    await asyncio.sleep(3.0)
    while stop_event is None or not stop_event.is_set():
        try:
            target_app = (
                await app_or_getter() if callable(app_or_getter) else app_or_getter
            )
            await process_due_searches(target_app)
            await settle_ended_auctions_and_notify(target_app)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background search worker iteration failed: %s", exc)
        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(20.0)


async def _post_init(application: Application) -> None:
    """Load `MASTER_PLAYERS` into RAM, publish scoped commands, and start background loops."""
    dm = application.bot_data.get("dataset_manager")
    cfg = application.bot_data.get("settings")
    if isinstance(dm, DatasetManager):
        try:
            datasets = await dm.read_all_formats()
            load_master_players(
                datasets, thresholds=cfg.thresholds if isinstance(cfg, Settings) else None
            )
            logger.info("Loaded MASTER_PLAYERS static registry into RAM.")
        except Exception as exc:
            logger.warning("Failed loading MASTER_PLAYERS on startup: %s", exc)

    admin_manager = application.bot_data.get("admin_manager")
    if isinstance(admin_manager, AdminManager):
        await sync_all_command_menus(application.bot, admin_manager)
    else:
        await application.bot.set_my_commands(list(BOT_COMMANDS))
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

    if "search_worker_task" not in application.bot_data:
        application.bot_data["search_worker_task"] = asyncio.create_task(
            _search_worker_loop(application)
        )
    user_store = application.bot_data.get("user_store")
    if isinstance(user_store, UserStateStore) and "user_sync_task" not in application.bot_data:
        application.bot_data["user_sync_task"] = asyncio.create_task(
            user_store.start_sync_loop()
        )


async def _post_shutdown(application: Application) -> None:
    """Cancel background tasks and force-flush dirty users before shutdown."""
    for key in ("search_worker_task", "user_sync_task"):
        task = application.bot_data.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    user_store = application.bot_data.get("user_store")
    if isinstance(user_store, UserStateStore):
        await user_store.shutdown()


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
    user_store: UserStateStore | None = None,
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

    active_user_store = user_store or UserStateStore(
        store_file=cfg.user_store_file, db=active_db
    )
    active_user_store.ensure_initialized()

    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=active_db)
    dataset_manager.ensure_datasets_exist()

    admin_manager = AdminManager(
        owner_id=cfg.owner_id, admins_file=cfg.admins_file, db=active_db
    )
    admin_manager.ensure_initialized()

    collection_manager = CollectionManager(
        cards_file=cfg.user_cards_file, db=active_db, user_store=active_user_store
    )
    collection_manager.ensure_initialized()

    spawn_manager = SpawnManager(
        user_threshold=cfg.user_spawn_threshold,
        gc_threshold=cfg.gc_spawn_threshold,
        options_count=cfg.spawn_options_count,
        spawn_timeout_seconds=cfg.spawn_timeout_seconds,
        db=active_db,
    )

    search_manager = SearchManager(
        duration_seconds=cfg.search_duration_seconds,
        db=active_db,
    )
    search_manager.ensure_initialized()

    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=active_db, user_store=active_user_store
    )
    currency_manager.ensure_initialized()

    market_manager = MarketManager(market_file=cfg.market_file, db=active_db)
    market_manager.ensure_initialized()

    auction_manager = AuctionManager(auctions_file=cfg.auctions_file, db=active_db)
    auction_manager.ensure_initialized()

    clubhouse_manager = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
        db=active_db,
        user_store=active_user_store,
    )
    clubhouse_manager.ensure_initialized()

    league_manager = LeagueManager(leagues_file=cfg.leagues_file, db=active_db)
    league_manager.ensure_initialized()

    pvp_manager = PvPManager(pvp_file=cfg.pvp_matches_file, db=active_db)
    pvp_manager.ensure_initialized()

    draft_manager = DraftManager(drafts_file=cfg.draft_sessions_file, db=active_db)
    draft_manager.ensure_initialized()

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
        builder = builder.post_init(_post_init).post_shutdown(_post_shutdown)

    application = builder.build()

    application.bot_data["settings"] = cfg
    if active_db is not None:
        application.bot_data["database"] = active_db
    application.bot_data["user_store"] = active_user_store
    application.bot_data["dataset_manager"] = dataset_manager
    application.bot_data["admin_manager"] = admin_manager
    application.bot_data["collection_manager"] = collection_manager
    application.bot_data["spawn_manager"] = spawn_manager
    application.bot_data["search_manager"] = search_manager
    application.bot_data["currency_manager"] = currency_manager
    application.bot_data["market_manager"] = market_manager
    application.bot_data["auction_manager"] = auction_manager
    application.bot_data["clubhouse_manager"] = clubhouse_manager
    application.bot_data["league_manager"] = league_manager
    application.bot_data["pvp_manager"] = pvp_manager
    application.bot_data["draft_manager"] = draft_manager
    application.bot_data["github_uploader"] = github_uploader
    application.bot_data["callback_dedup"] = CallbackDeduplicator()

    # Register command and callback handlers before ConversationHandler so normal
    # commands like /flex or /players remain accessible at any time.
    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("start", start_command)],
            states={
                ONBOARD_CLUBHOUSE_NAME: [
                    MessageHandler(
                        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
                        onboard_clubhouse_name_handler,
                    )
                ]
            },
            fallbacks=[CommandHandler("cancel", onboard_cancel_command)],
            per_user=True,
            per_chat=True,
            allow_reentry=True,
        )
    )
    application.add_handler(CommandHandler("setclub", setclub_command))
    application.add_handler(CommandHandler("flex", flex_command))
    application.add_handler(CommandHandler("mycards", mycards_command))
    application.add_handler(CommandHandler("search", search_command))
    application.add_handler(CommandHandler(["market", "marketplace"], market_command))
    application.add_handler(CommandHandler(["bal", "balance"], bal_command))
    application.add_handler(CommandHandler("clubhouse", clubhouse_command))
    application.add_handler(CommandHandler(["league", "tournament"], league_command))
    application.add_handler(CommandHandler(["vs", "duel"], vs_command))
    application.add_handler(CommandHandler("draftduel", draftduel_command))
    application.add_handler(CommandHandler("contracted", contracted_command))
    application.add_handler(CommandHandler("win", win_command))
    application.add_handler(CommandHandler("players", players_command))
    application.add_handler(CommandHandler("cben", cben_command))
    application.add_handler(CommandHandler("addcash", addcash_command))
    application.add_handler(CommandHandler("addcontract", addcontract_command))
    application.add_handler(CommandHandler("removeplayer", removeplayer_command))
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
            mycards_filter_callback,
            pattern=r"^myc:\d+:(all|odi|test|t20|ipl|dup|noop)(:-?\d+)?$",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            spawn_option_callback, pattern=r"^spn:[0-9a-f]{10}:\d+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            removeplayer_callback,
            pattern=r"^rmp:\d+:(odi|test|t20|ipl|all|cancel):[0-9a-f]{12}$",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            search_choice_callback, pattern=r"^srch:[0-9a-f]{12}:[01]$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            search_duel_callback, pattern=r"^sduel:[0-9a-f]{12}:[0-2]:[0-2]$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            contracted_callback, pattern=r"^ctr:\d+:[0-9a-f]{12}$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            clubhouse_callback, pattern=r"^ch:\d+:.+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            league_callback, pattern=r"^lg:[0-9a-f]{10}:(join|leave|force|launch)$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            tord_callback, pattern=r"^tord:[0-9a-f]{10}:.+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            pvp_callback, pattern=r"^pvp:[0-9a-f]{10}:.+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            pord_callback, pattern=r"^pord:[0-9a-f]{10}:.+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            draftduel_challenge_callback, pattern=r"^ddch:[0-9a-f]{10}:(acc|dec)$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            draft_callback, pattern=r"^drft:[0-9a-f]{10}:.+$"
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
    from api.index import set_shared_db, set_shared_user_store

    assert cfg.web_port is not None
    active_db = application.bot_data.get("database")
    if isinstance(active_db, PostgresDatabase):
        set_shared_db(active_db)
    shared_store = application.bot_data.get("user_store")
    if isinstance(shared_store, UserStateStore):
        set_shared_user_store(shared_store)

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
            await _post_shutdown(application)
            if application.running:
                await application.stop()


async def _configure_webhook_on_boot(
    cfg: Settings, db: PostgresDatabase | None = None
) -> None:
    """Register Telegram webhook, slash commands, and Card Vault button once server starts."""
    await asyncio.sleep(1.0)
    base_url = cfg.render_external_url.rstrip("/")
    if not base_url and cfg.webapp_url.endswith("/webapp"):
        base_url = cfg.webapp_url[: -len("/webapp")].rstrip("/")

    if not base_url:
        logger.warning(
            "BOT_MODE=webhook active without RENDER_EXTERNAL_URL or WEBAPP_URL; "
            "skipping automatic set_webhook."
        )
        return

    webhook_url = f"{base_url}/api/webhook"
    for attempt in range(3):
        try:
            async with Bot(token=cfg.telegram_bot_token) as bot:
                await bot.set_webhook(
                    url=webhook_url,
                    secret_token=cfg.telegram_webhook_secret or None,
                    drop_pending_updates=False,
                )
                admin_manager = AdminManager(
                    owner_id=cfg.owner_id, admins_file=cfg.admins_file, db=db
                )
                admin_manager.ensure_initialized()
                await sync_all_command_menus(bot, admin_manager)
                if cfg.webapp_url.startswith("https://"):
                    await bot.set_chat_menu_button(
                        menu_button=MenuButtonWebApp(
                            text="Card Vault", web_app=WebAppInfo(url=cfg.webapp_url)
                        )
                    )
            logger.info(
                "Registered Telegram webhook=%s, webapp=%s",
                webhook_url,
                cfg.webapp_url or "disabled",
            )
            return
        except Exception as exc:
            logger.warning(
                "Webhook auto-registration attempt %d/3 failed: %s",
                attempt + 1,
                exc,
            )
            await asyncio.sleep(3.0)


async def _run_render_webhook_server(cfg: Settings) -> None:
    """Run FastAPI/Uvicorn on Render serving both `/api/webhook` and `/webapp`."""
    import uvicorn

    from api.index import _get_initialized_app, set_shared_db, set_shared_user_store
    from api.index import app as fastapi_app

    port = cfg.web_port or 10000
    active_db: PostgresDatabase | None = None
    if cfg.database_url:
        active_db = PostgresDatabase(cfg.database_url)
        active_db.ensure_schema()
        set_shared_db(active_db)

    shared_user_store = UserStateStore(store_file=cfg.user_store_file, db=active_db)
    shared_user_store.ensure_initialized()
    set_shared_user_store(shared_user_store)
    try:
        init_ds = await DatasetManager(datasets_dir=cfg.datasets_dir, db=active_db).read_all_formats()
        load_master_players(init_ds, thresholds=cfg.thresholds)
    except Exception as exc:
        logger.warning("Preloading MASTER_PLAYERS on webhook boot failed: %s", exc)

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
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uvi_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    async def _boot_telegram_webhook() -> None:
        try:
            tg_app = await _get_initialized_app(cfg, active_db)
            application_ref["app"] = tg_app
        except Exception as exc:
            logger.warning("Pre-warming webhook bot app failed: %s", exc)
        await _configure_webhook_on_boot(cfg, db=active_db)

    application_ref: dict[str, Application] = {}

    async def _get_webhook_app() -> Application:
        cached_app = application_ref.get("app")
        if cached_app is None:
            cached_app = await _get_initialized_app(cfg, active_db)
            application_ref["app"] = cached_app
        return cached_app

    stop_task = asyncio.create_task(stop_event.wait())
    web_task = asyncio.create_task(server.serve())
    hook_task = asyncio.create_task(_boot_telegram_webhook())
    search_task = asyncio.create_task(
        _search_worker_loop(_get_webhook_app, stop_event=stop_event)
    )
    user_sync_task = asyncio.create_task(
        shared_user_store.start_sync_loop(stop_event=stop_event)
    )
    logger.info(
        "Render webhook & WebApp server listening on 0.0.0.0:%d (/api/webhook, /webapp, /api/health)",
        port,
    )

    try:
        done, _ = await asyncio.wait(
            {stop_task, web_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if web_task in done and web_task.exception() is not None:
            raise web_task.exception()  # type: ignore[misc]
    except asyncio.CancelledError:
        pass
    finally:
        stop_task.cancel()
        hook_task.cancel()
        search_task.cancel()
        user_sync_task.cancel()
        await shared_user_store.shutdown()
        server.should_exit = True
        try:
            await asyncio.wait_for(web_task, timeout=5.0)
        except (asyncio.TimeoutError, Exception):
            web_task.cancel()
        if active_db is not None:
            active_db.close()


def main() -> int:
    """Initialize logging and run in Render webhook mode or polling (+ optional web UI) mode."""
    configure_logging(settings)

    if not settings.telegram_bot_token:
        logger.error(
            "TELEGRAM_BOT_TOKEN is not set. Configure it in .env or environment variables."
        )
        return 1

    if settings.owner_id is None:
        logger.warning(
            "OWNER_ID is not set; /promote, /demote, and /addplayer will deny access until configured."
        )
    if not settings.github_token:
        logger.warning(
            "GITHUB_TOKEN is empty; /addplayer image uploads will fail until configured."
        )

    mode = settings.effective_bot_mode
    storage_label = "postgresql" if settings.database_url else str(settings.datasets_dir)
    logger.info(
        "Starting Cricket Player Database Bot (mode=%s, storage=%s, repo=%s/%s@%s, web_port=%s)",
        mode,
        storage_label,
        settings.github_owner,
        settings.github_repo,
        settings.github_branch,
        settings.web_port,
    )

    if mode == "webhook":
        try:
            asyncio.run(_run_render_webhook_server(settings))
        except KeyboardInterrupt:
            logger.info("Webhook server stopped by interrupt signal.")
        return 0

    try:
        application = build_application(settings)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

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
