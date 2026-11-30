"""APScheduler wiring for recurring jobs."""
from __future__ import annotations

import asyncio
import logging

import asyncpg
import disnake
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config.settings import settings
from database.connection import terminate_stuck_sessions
from modules.base_finder.pipeline import run_pipeline
from modules.legend_tracker.poller import poll_all_legend_players
from modules.legend_tracker.snapshots import save_snapshot
from modules.ranked_tracker.tracking import poll_ranked_tracking
from modules.roster.rollcall import run_rollcall
from modules.roster.watcher import poll_watchdog, run_daily_watchlist
from modules.subscriptions import legends
from modules.subscriptions.legends_alerts import post_events as post_legends_events
from modules.subscriptions.refresh import refresh_subscribers
from modules.x_monitor.poller import poll_website_accounts, poll_x_accounts
from modules.youtube_feed.poller import poll_youtube_channels

logger = logging.getLogger(__name__)

# Cap wall-clock time so a hung HTTP/Discord/yt-dlp call cannot hold max_instances=1
# forever and stall every later run (see logs 2026-10-24: poll_clan_watch, now poll_watchdog, never finished).
_JOB_TIMEOUT_BUFFER_SECONDS = 60
_REFRESH_BASE_CACHE_MAX_SECONDS = 2 * 3600
_STUCK_SESSION_CHECK_INTERVAL_MINUTES = 10


async def _run_with_timeout(coro, *, job_id: str, timeout_seconds: float) -> None:
    """Bound job wall time without waiting on coroutines that ignore CancelledError.

    asyncio.wait_for keeps waiting if cancellation fails (e.g. tweety HTTP). asyncio.wait
    returns when the deadline hits so APScheduler can release max_instances=1.
    """
    task = asyncio.create_task(coro)
    done, pending = await asyncio.wait({task}, timeout=timeout_seconds)
    if pending:
        logger.error(
            "Scheduled job %s exceeded %ss; abandoning stuck run so future runs can proceed",
            job_id,
            int(timeout_seconds),
        )
        task.cancel()
        return
    task.result()


def _interval_job_timeout(minutes: int) -> float:
    return max(120.0, minutes * 60 - _JOB_TIMEOUT_BUFFER_SECONDS)


async def poll_legend_players(pool: asyncpg.Pool) -> None:
    """Scheduled job: poll legend stats and save snapshots."""
    timeout = _interval_job_timeout(settings.LEGEND_POLL_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            results = await poll_all_legend_players(pool)
        except Exception:
            logger.exception("poll_all_legend_players raised")
            return

        inserted = 0
        for stats in results:
            try:
                if await save_snapshot(pool, stats):
                    inserted += 1
            except Exception:
                logger.exception("save_snapshot failed for %s", stats.get("coc_tag"))
        logger.info("Legend poll complete: %d players, %d new snapshots", len(results), inserted)

    await _run_with_timeout(_body(), job_id="poll_legend_players", timeout_seconds=timeout)


async def refresh_base_cache(pool: asyncpg.Pool) -> None:
    """Scheduled job: ingest new YouTube VODs into the base cache."""

    async def _body() -> None:
        try:
            summary = await run_pipeline(pool)
            logger.info("Base finder pipeline summary: %s", summary)
        except Exception:
            logger.exception("run_pipeline raised")

    await _run_with_timeout(
        _body(),
        job_id="refresh_base_cache",
        timeout_seconds=_REFRESH_BASE_CACHE_MAX_SECONDS,
    )


async def send_legend_ping(bot, discord_id: int, message: str) -> None:
    """Send a Discord notification to a user. Stub until Discord layer wires it up."""
    # TODO: implement once discord_bot exposes a way to look up the user.
    logger.info("send_legend_ping stub: discord_id=%s message=%r", discord_id, message)


# Circuit breaker: count consecutive systemic (connection) failures so a broken
# X session — expired cookies or an X site change — alerts once and stops polling
# instead of erroring every interval forever.
_x_consecutive_connect_failures = 0
_x_polling_disabled = False


async def _alert_x_polling_stopped(bot: disnake.Client, failures: int) -> None:
    """Post a one-time operator alert that X polling has been paused."""
    channel_id = settings.X_ALERT_CHANNEL_ID or settings.MOD_LOG_CHANNEL_ID
    if not channel_id:
        logger.error(
            "X polling paused after %d consecutive connection failures, but no "
            "alert channel is configured (set X_ALERT_CHANNEL_ID or MOD_LOG_CHANNEL_ID)",
            failures,
        )
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        logger.error("X alert channel_id=%s not found; cannot post X-down alert", channel_id)
        return

    try:
        await channel.send(
            "⚠️ **X monitoring stopped.** The X poller failed to connect "
            f"{failures} times in a row (likely expired cookies or an X site "
            "change). Polling has been paused to avoid spamming this channel. "
            "Fix the cookies / tweety patch, then restart the bot "
            "(`./deploy/install-service.sh`) to resume.",
            allowed_mentions=disnake.AllowedMentions.none(),
        )
    except Exception:
        logger.exception("Failed to send X-down alert to channel_id=%s", channel_id)


async def poll_x(
    pool: asyncpg.Pool, bot: disnake.Client, scheduler: AsyncIOScheduler | None = None
) -> None:
    """Scheduled job: poll watched X accounts and post new posts to Discord, then save
    website accounts' posts for seventhmonth.com."""
    timeout = _interval_job_timeout(settings.X_POLL_INTERVAL_MINUTES)

    async def _body() -> None:
        global _x_consecutive_connect_failures, _x_polling_disabled
        try:
            summary = await poll_x_accounts(pool, bot)
        except Exception:
            logger.exception("poll_x_accounts raised")
            return

        if summary.get("connect_failed"):
            _x_consecutive_connect_failures += 1
            logger.warning(
                "X poll connection failure %d/%d",
                _x_consecutive_connect_failures,
                settings.X_MAX_CONSECUTIVE_FAILURES,
            )
            if (
                not _x_polling_disabled
                and _x_consecutive_connect_failures >= settings.X_MAX_CONSECUTIVE_FAILURES
            ):
                _x_polling_disabled = True
                await _alert_x_polling_stopped(bot, _x_consecutive_connect_failures)
                if scheduler is not None:
                    try:
                        scheduler.pause_job("poll_x_accounts")
                        logger.error(
                            "X polling paused after %d consecutive connection failures",
                            _x_consecutive_connect_failures,
                        )
                    except Exception:
                        logger.exception("Failed to pause poll_x_accounts job")
            return

        if _x_consecutive_connect_failures:
            logger.info(
                "X poll recovered after %d consecutive connection failure(s)",
                _x_consecutive_connect_failures,
            )
        _x_consecutive_connect_failures = 0

        if summary["accounts_polled"] or summary["tweets_posted"] or summary["errors"]:
            logger.info("X poll summary: %s", summary)

        try:
            await poll_website_accounts(pool)
        except Exception:
            logger.exception("poll_website_accounts raised")

    await _run_with_timeout(_body(), job_id="poll_x_accounts", timeout_seconds=timeout)


async def poll_youtube(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job: poll watched YouTube channels and post new videos to Discord."""
    timeout = _interval_job_timeout(settings.YOUTUBE_FEED_POLL_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            summary = await poll_youtube_channels(pool, bot)
            if summary["channels_polled"] or summary["videos_posted"] or summary["errors"]:
                logger.info("YouTube poll summary: %s", summary)
        except Exception:
            logger.exception("poll_youtube_channels raised")

    await _run_with_timeout(_body(), job_id="poll_youtube_feed", timeout_seconds=timeout)


async def poll_watchdog_job(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job: alert on watched-roster members leaving/rejoining the family."""
    timeout = _interval_job_timeout(settings.CLAN_WATCH_POLL_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            summary = await poll_watchdog(pool, bot)
            if summary.get("alerts") or summary.get("error"):
                logger.info("Watchdog summary: %s", summary)
        except Exception:
            logger.exception("poll_watchdog raised")

    await _run_with_timeout(_body(), job_id="poll_watchdog", timeout_seconds=timeout)


async def daily_watchlist_job(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job (05:00 UTC, the CoC legend-day reset): post each watched roster's daily leaderboard, then reset."""

    async def _body() -> None:
        try:
            summary = await run_daily_watchlist(pool, bot)
            logger.info("Daily watchlist summary: %s", summary)
        except Exception:
            logger.exception("run_daily_watchlist raised")

    await _run_with_timeout(_body(), job_id="daily_watchlist", timeout_seconds=1800)


async def daily_rollcall_job(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job (05:00 UTC): report watched members who weren't in the family at reset."""

    async def _body() -> None:
        try:
            summary = await run_rollcall(pool, bot)
            logger.info("Roll call summary: %s", summary)
        except Exception:
            logger.exception("run_rollcall raised")

    await _run_with_timeout(_body(), job_id="daily_rollcall", timeout_seconds=1800)


async def ranked_tracking_job(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job: DM subscribers on a likely-to-be-hit status change."""
    timeout = _interval_job_timeout(settings.RANKED_TRACKING_POLL_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            summary = await poll_ranked_tracking(pool, bot)
            if summary["notified"] or summary["errors"]:
                logger.info("Ranked tracking summary: %s", summary)
        except Exception:
            logger.exception("poll_ranked_tracking raised")

    await _run_with_timeout(_body(), job_id="poll_ranked_tracking", timeout_seconds=timeout)


async def subscriber_refresh_job(pool: asyncpg.Pool) -> None:
    """Scheduled job: re-check stored subscriptions against Stripe."""
    timeout = _interval_job_timeout(settings.SUBSCRIBER_REFRESH_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            summary = await refresh_subscribers(pool)
            if summary["changed"] or summary["errors"]:
                logger.info("Subscriber refresh summary: %s", summary)
        except Exception:
            logger.exception("refresh_subscribers raised")

    await _run_with_timeout(_body(), job_id="refresh_subscribers", timeout_seconds=timeout)


async def legends_poll_job(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job: pick up new Legends purchases, put them on the cycle, alert staff."""
    timeout = _interval_job_timeout(settings.LEGENDS_POLL_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            events = await legends.poll_legends(pool)
            if events:
                summary = await post_legends_events(pool, bot, events)
                # Events wait (and recur) while no alert channel is set; don't log those every run.
                if summary["posted"] or summary["errors"]:
                    logger.info("Legends poll summary: %s", summary)
        except Exception:
            logger.exception("legends poll raised")

    await _run_with_timeout(_body(), job_id="poll_legends", timeout_seconds=timeout)


async def legends_refresh_job(pool: asyncpg.Pool, bot: disnake.Client) -> None:
    """Scheduled job: re-read Legends subscriptions for failed renewals and cancellations."""
    timeout = _interval_job_timeout(settings.SUBSCRIBER_REFRESH_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            events = await legends.refresh_legends(pool)
            if events:
                summary = await post_legends_events(pool, bot, events)
                # Events wait (and recur) while no alert channel is set; don't log those every run.
                if summary["posted"] or summary["errors"]:
                    logger.info("Legends refresh summary: %s", summary)
        except Exception:
            logger.exception("legends refresh raised")

    await _run_with_timeout(_body(), job_id="refresh_legends", timeout_seconds=timeout)


async def stuck_session_job(pool: asyncpg.Pool) -> None:
    """Scheduled job: end DB sessions left stuck mid-query by dead connections."""
    timeout = _interval_job_timeout(_STUCK_SESSION_CHECK_INTERVAL_MINUTES)

    async def _body() -> None:
        try:
            await terminate_stuck_sessions(pool)
        except Exception:
            logger.exception("terminate_stuck_sessions raised")

    await _run_with_timeout(_body(), job_id="terminate_stuck_sessions", timeout_seconds=timeout)


def create_scheduler(pool: asyncpg.Pool, bot: disnake.Client) -> AsyncIOScheduler:
    """Build (but do not start) an AsyncIOScheduler with all recurring jobs."""
    scheduler = AsyncIOScheduler(
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 120,
        }
    )

    scheduler.add_job(
        poll_legend_players,
        trigger=IntervalTrigger(minutes=settings.LEGEND_POLL_INTERVAL_MINUTES),
        kwargs={"pool": pool},
        id="poll_legend_players",
        replace_existing=True,
    )

    scheduler.add_job(
        stuck_session_job,
        trigger=IntervalTrigger(minutes=_STUCK_SESSION_CHECK_INTERVAL_MINUTES),
        kwargs={"pool": pool},
        id="terminate_stuck_sessions",
        replace_existing=True,
    )

    scheduler.add_job(
        refresh_base_cache,
        trigger=IntervalTrigger(hours=settings.CACHE_REFRESH_INTERVAL_HOURS),
        kwargs={"pool": pool},
        id="refresh_base_cache",
        replace_existing=True,
    )

    if settings.X_COOKIES:
        scheduler.add_job(
            poll_x,
            trigger=IntervalTrigger(minutes=settings.X_POLL_INTERVAL_MINUTES),
            kwargs={"pool": pool, "bot": bot, "scheduler": scheduler},
            id="poll_x_accounts",
            replace_existing=True,
        )

    scheduler.add_job(
        poll_youtube,
        trigger=IntervalTrigger(minutes=settings.YOUTUBE_FEED_POLL_INTERVAL_MINUTES),
        kwargs={"pool": pool, "bot": bot},
        id="poll_youtube_feed",
        replace_existing=True,
    )

    # Always registered: clan families are per server now (/setup clan add), so
    # there's no single config value to gate on. Servers with no clans are skipped
    # inside the poll.
    scheduler.add_job(
        poll_watchdog_job,
        trigger=IntervalTrigger(minutes=settings.CLAN_WATCH_POLL_INTERVAL_MINUTES),
        kwargs={"pool": pool, "bot": bot},
        id="poll_watchdog",
        replace_existing=True,
    )
    scheduler.add_job(
        daily_watchlist_job,
        trigger=CronTrigger(
            hour=settings.CLAN_WATCH_DAILY_HOUR,
            minute=0,
            timezone=settings.CLAN_WATCH_TIMEZONE,
        ),
        kwargs={"pool": pool, "bot": bot},
        id="daily_watchlist",
        replace_existing=True,
    )
    # Same moment as the daily board: the legend reset. Always registered; each
    # server's /toggle mode (default off) decides whether it posts.
    scheduler.add_job(
        daily_rollcall_job,
        trigger=CronTrigger(
            hour=settings.CLAN_WATCH_DAILY_HOUR,
            minute=0,
            timezone=settings.CLAN_WATCH_TIMEZONE,
        ),
        kwargs={"pool": pool, "bot": bot},
        id="daily_rollcall",
        replace_existing=True,
    )

    scheduler.add_job(
        ranked_tracking_job,
        trigger=IntervalTrigger(minutes=settings.RANKED_TRACKING_POLL_INTERVAL_MINUTES),
        kwargs={"pool": pool, "bot": bot},
        id="poll_ranked_tracking",
        replace_existing=True,
    )

    # Gated on the Stripe key like the X poller is on cookies: without it every
    # lookup would fail, so the job would just log errors on a timer.
    if settings.STRIPE_SECRET_KEY:
        scheduler.add_job(
            subscriber_refresh_job,
            trigger=IntervalTrigger(minutes=settings.SUBSCRIBER_REFRESH_INTERVAL_MINUTES),
            kwargs={"pool": pool},
            id="refresh_subscribers",
            replace_existing=True,
        )
    else:
        logger.info("STRIPE_SECRET_KEY not set; subscriber refresh job not registered")

    # Legends needs the key AND at least one Legends Payment Link.
    if legends.is_configured():
        scheduler.add_job(
            legends_poll_job,
            trigger=IntervalTrigger(minutes=settings.LEGENDS_POLL_INTERVAL_MINUTES),
            kwargs={"pool": pool, "bot": bot},
            id="poll_legends",
            replace_existing=True,
        )
        scheduler.add_job(
            legends_refresh_job,
            trigger=IntervalTrigger(minutes=settings.SUBSCRIBER_REFRESH_INTERVAL_MINUTES),
            kwargs={"pool": pool, "bot": bot},
            id="refresh_legends",
            replace_existing=True,
        )
    else:
        logger.info("Legends Payment Links not configured; Legends jobs not registered")

    return scheduler
