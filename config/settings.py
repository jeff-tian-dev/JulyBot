"""Centralized configuration loaded from environment variables.

Every other module imports the `settings` singleton from this file.
Nothing else in the codebase should call os.getenv or load_dotenv directly.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()


REQUIRED_VARS = ("DISCORD_TOKEN", "COC_API_TOKEN", "DATABASE_URL")


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ValueError(
            f"Required environment variable {name!r} is missing. "
            f"Copy .env.example to .env and fill in values."
        )
    return value


def _optional(name: str, default: str) -> str:
    return os.getenv(name) or default


def _optional_with_legacy(name: str, legacy: str, default: str) -> str:
    return os.getenv(name) or os.getenv(legacy) or default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(f"Environment variable {name!r} must be an int, got {raw!r}") from e


def _int_with_legacy(name: str, legacy: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        raw = os.getenv(legacy)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(
            f"Environment variable {name!r} (or legacy {legacy!r}) must be an int, got {raw!r}"
        ) from e


def _aware_datetime(name: str, default: str) -> str:
    """An ISO-8601 timestamp with an explicit UTC offset, returned as given.

    Validated here so a typo stops startup with a clear message instead of
    silently shifting every billing date. The offset is required: a naive time
    would be read in the machine's zone.
    """
    raw = os.getenv(name) or default
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as e:
        raise ValueError(f"Environment variable {name!r} must be an ISO-8601 time, got {raw!r}") from e
    if parsed.tzinfo is None:
        raise ValueError(
            f"Environment variable {name!r} needs a UTC offset (e.g. +00:00), got {raw!r}"
        )
    return raw


def _csv(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    DISCORD_TOKEN: str
    DISCORD_GUILD_ID: int
    COC_API_TOKEN: str
    COC_API_BASE_URL: str
    DATABASE_URL: str
    BASE_IMAGE_DIR: str
    BASE_CACHE_SIZE: int
    YOUTUBE_CHANNEL_IDS: list[str] = field(default_factory=list)
    LEGEND_POLL_INTERVAL_MINUTES: int = 60
    CACHE_REFRESH_INTERVAL_HOURS: int = 24
    X_COOKIES: str = ""
    X_SESSION_NAME: str = "blossom_x"
    X_POLL_INTERVAL_MINUTES: int = 10
    X_PING_ROLE_ID: int = 0
    X_PING_COOLDOWN_HOURS: int = 3
    # After this many consecutive connection failures the poller alerts once and
    # pauses itself (until the bot restarts) instead of spamming the channel.
    X_MAX_CONSECUTIVE_FAILURES: int = 3
    # Where the "X monitoring stopped" alert is posted. 0 -> fall back to MOD_LOG_CHANNEL_ID.
    X_ALERT_CHANNEL_ID: int = 0
    # X accounts whose posts are saved for seventhmonth.com (its Underground page) and never
    # posted to Discord.
    X_WEBSITE_ACCOUNTS: list[str] = field(default_factory=list)
    YOUTUBE_FEED_POLL_INTERVAL_MINUTES: int = 10
    YOUTUBE_PING_ROLE_ID: int = 0
    YOUTUBE_PING_COOLDOWN_HOURS: int = 3
    # LEGACY single-server values. Channels, ping roles and clan families are per
    # server now (guild_settings / guild_clans, set with /setup). These are only
    # read once, by guild_config.storage.import_legacy_config, to seed the home
    # server (DISCORD_GUILD_ID) — plus MOD_LOG_CHANNEL_ID as the X-down alert
    # fallback, which is an operator alert, not a per-server one.
    MOD_LOG_CHANNEL_ID: int = 0
    COC_CLAN_TAG: str = ""
    COC_FAMILY_CLAN_TAGS: list[str] = field(default_factory=list)
    CLAN_WATCH_CHANNEL_ID: int = 0
    CLAN_WATCH_POLL_INTERVAL_MINUTES: int = 10
    # The daily watchdog board lines up with the CoC legend-day reset, which is
    # 05:00 UTC all year. UTC has no DST, so it lands at midnight Eastern in
    # winter and 1am in summer, tracking the game instead of a wall clock.
    CLAN_WATCH_DAILY_HOUR: int = 5
    CLAN_WATCH_TIMEZONE: str = "UTC"
    RANKED_TRACKING_POLL_INTERVAL_MINUTES: int = 20
    # Mostly read-only (mapping product pages' Payment Links, listing a server's
    # checkouts when an admin confirms, re-checking status). The one exception is
    # Legends: it moves new subscriptions' billing dates and switches upgraders to
    # L1 (modules/subscriptions/legends.py). Deliberately NOT required —
    # a missing key must never stop the Discord bot, only disable these lookups.
    STRIPE_SECRET_KEY: str = ""
    SUBSCRIBER_REFRESH_INTERVAL_MINUTES: int = 60
    # Legends subscriptions (modules/subscriptions/legends.py). Payment Link ids
    # (plink_…) on the operator's Stripe account. L2/L1/upgrade belong to the home
    # server (DISCORD_GUILD_ID); the UG link to LEGENDS_UG_GUILD_ID. All empty =
    # the feature is off. The cycle anchor is the first fixed billing date;
    # every cycle after it is exactly 28 days later (Stripe bills in UTC).
    LEGENDS_L2_PAYMENT_LINK: str = ""
    LEGENDS_L1_PAYMENT_LINK: str = ""
    LEGENDS_UPGRADE_PAYMENT_LINK: str = ""
    # The UG server's single-tier subscription: same cycle, same 7-day rule, no
    # upgrades. Its purchases belong to LEGENDS_UG_GUILD_ID, never the home server.
    LEGENDS_UG_PAYMENT_LINK: str = ""
    LEGENDS_UG_GUILD_ID: int = 0
    LEGENDS_CYCLE_ANCHOR: str = "2026-11-30T05:00:00+00:00"
    LEGENDS_POLL_INTERVAL_MINUTES: int = 1
    # Stripe customer portal login link, shown by /managesub. Empty = not set up.
    STRIPE_PORTAL_URL: str = ""
    # Where ticket panel / ticket type banner images are kept (modules/tickets/images.py).
    # A relative path is resolved against the repo root, not the working directory.
    TICKET_IMAGE_DIR: str = "./data/tickets"


def _load() -> Settings:
    for var in REQUIRED_VARS:
        _require(var)

    guild_raw = os.getenv("DISCORD_GUILD_ID", "0")
    try:
        guild_id = int(guild_raw)
    except ValueError as e:
        raise ValueError(f"DISCORD_GUILD_ID must be an integer, got {guild_raw!r}") from e

    return Settings(
        DISCORD_TOKEN=_require("DISCORD_TOKEN"),
        DISCORD_GUILD_ID=guild_id,
        COC_API_TOKEN=_require("COC_API_TOKEN"),
        COC_API_BASE_URL=_optional("COC_API_BASE_URL", "https://api.clashofclans.com/v1"),
        DATABASE_URL=_require("DATABASE_URL"),
        BASE_IMAGE_DIR=_optional("BASE_IMAGE_DIR", "./data/bases"),
        BASE_CACHE_SIZE=_int("BASE_CACHE_SIZE", 750),
        YOUTUBE_CHANNEL_IDS=_csv("YOUTUBE_CHANNEL_IDS"),
        LEGEND_POLL_INTERVAL_MINUTES=_int("LEGEND_POLL_INTERVAL_MINUTES", 60),
        CACHE_REFRESH_INTERVAL_HOURS=_int("CACHE_REFRESH_INTERVAL_HOURS", 24),
        X_COOKIES=_optional_with_legacy("X_COOKIES", "TWITTER_COOKIES", ""),
        X_SESSION_NAME=_optional_with_legacy("X_SESSION_NAME", "TWITTER_SESSION_NAME", "blossom_x"),
        X_POLL_INTERVAL_MINUTES=_int_with_legacy("X_POLL_INTERVAL_MINUTES", "TWITTER_POLL_INTERVAL_MINUTES", 10),
        X_PING_ROLE_ID=_int_with_legacy("X_PING_ROLE_ID", "TWITTER_PING_ROLE_ID", 0),
        X_PING_COOLDOWN_HOURS=_int("X_PING_COOLDOWN_HOURS", 3),
        X_MAX_CONSECUTIVE_FAILURES=_int("X_MAX_CONSECUTIVE_FAILURES", 3),
        X_ALERT_CHANNEL_ID=_int("X_ALERT_CHANNEL_ID", 0),
        X_WEBSITE_ACCOUNTS=_csv("X_WEBSITE_ACCOUNTS", "yun2k411"),
        YOUTUBE_FEED_POLL_INTERVAL_MINUTES=_int("YOUTUBE_FEED_POLL_INTERVAL_MINUTES", 10),
        YOUTUBE_PING_ROLE_ID=_int("YOUTUBE_PING_ROLE_ID", 0),
        YOUTUBE_PING_COOLDOWN_HOURS=_int("YOUTUBE_PING_COOLDOWN_HOURS", 3),
        MOD_LOG_CHANNEL_ID=_int("MOD_LOG_CHANNEL_ID", 0),
        COC_CLAN_TAG=_optional("COC_CLAN_TAG", ""),
        COC_FAMILY_CLAN_TAGS=_csv("COC_FAMILY_CLAN_TAGS"),
        CLAN_WATCH_CHANNEL_ID=_int("CLAN_WATCH_CHANNEL_ID", 0),
        CLAN_WATCH_POLL_INTERVAL_MINUTES=_int("CLAN_WATCH_POLL_INTERVAL_MINUTES", 10),
        CLAN_WATCH_DAILY_HOUR=_int("CLAN_WATCH_DAILY_HOUR", 5),
        CLAN_WATCH_TIMEZONE=_optional("CLAN_WATCH_TIMEZONE", "UTC"),
        RANKED_TRACKING_POLL_INTERVAL_MINUTES=_int("RANKED_TRACKING_POLL_INTERVAL_MINUTES", 20),
        STRIPE_SECRET_KEY=_optional("STRIPE_SECRET_KEY", ""),
        SUBSCRIBER_REFRESH_INTERVAL_MINUTES=_int("SUBSCRIBER_REFRESH_INTERVAL_MINUTES", 60),
        TICKET_IMAGE_DIR=_optional("TICKET_IMAGE_DIR", "./data/tickets"),
        LEGENDS_L2_PAYMENT_LINK=_optional("LEGENDS_L2_PAYMENT_LINK", ""),
        LEGENDS_L1_PAYMENT_LINK=_optional("LEGENDS_L1_PAYMENT_LINK", ""),
        LEGENDS_UPGRADE_PAYMENT_LINK=_optional("LEGENDS_UPGRADE_PAYMENT_LINK", ""),
        LEGENDS_UG_PAYMENT_LINK=_optional("LEGENDS_UG_PAYMENT_LINK", ""),
        LEGENDS_UG_GUILD_ID=_int("LEGENDS_UG_GUILD_ID", 0),
        LEGENDS_CYCLE_ANCHOR=_aware_datetime("LEGENDS_CYCLE_ANCHOR", "2026-11-30T05:00:00+00:00"),
        LEGENDS_POLL_INTERVAL_MINUTES=_int("LEGENDS_POLL_INTERVAL_MINUTES", 1),
        STRIPE_PORTAL_URL=_optional("STRIPE_PORTAL_URL", ""),
    )


settings: Settings = _load()
