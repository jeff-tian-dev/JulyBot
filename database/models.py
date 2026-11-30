"""Schema definitions and create/drop helpers.

Raw SQL by design — the project uses asyncpg directly, not an ORM.
"""
from __future__ import annotations

import logging

import asyncpg

logger = logging.getLogger(__name__)


CREATE_VECTOR_EXTENSION = "CREATE EXTENSION IF NOT EXISTS vector;"

CREATE_USERS = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    discord_id BIGINT NOT NULL,
    coc_tag VARCHAR(20) NOT NULL UNIQUE,
    coc_name VARCHAR(100),
    verified BOOLEAN DEFAULT FALSE,
    linked_at TIMESTAMP DEFAULT NOW()
);
"""

# A Discord user may link several CoC accounts (alts), so discord_id is NOT
# unique — only coc_tag is. Older deploys created the table with a UNIQUE
# constraint on discord_id; drop it idempotently and index for lookups.
MIGRATE_USERS_MULTI_ACCOUNT = """
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_discord_id_key;
CREATE INDEX IF NOT EXISTS idx_users_discord_id ON users (discord_id);
"""

CREATE_LEGEND_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS legend_snapshots (
    id SERIAL PRIMARY KEY,
    coc_tag VARCHAR(20) NOT NULL,
    snapshot_date DATE NOT NULL,
    trophies INT,
    attacks_done INT,
    defenses_done INT,
    attack_wins INT,
    defense_wins INT,
    recorded_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(coc_tag, snapshot_date)
);
"""

CREATE_BASE_CACHE = """
CREATE TABLE IF NOT EXISTS base_cache (
    id SERIAL PRIMARY KEY,
    image_path VARCHAR(500) NOT NULL,
    phash VARCHAR(64) NOT NULL UNIQUE,
    source_url VARCHAR(500),
    source_channel VARCHAR(200),
    town_hall_level INT,
    embedding vector(512),
    captured_at TIMESTAMP DEFAULT NOW()
);
"""

CREATE_WATCHED_CHANNELS = """
CREATE TABLE IF NOT EXISTS watched_channels (
    id SERIAL PRIMARY KEY,
    channel_id VARCHAR(100) NOT NULL UNIQUE,
    channel_name VARCHAR(200),
    last_checked TIMESTAMP,
    added_at TIMESTAMP DEFAULT NOW()
);
"""

CREATE_GUILD_SETTINGS = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id BIGINT PRIMARY KEY,
    ping_channel_id BIGINT,
    pings_enabled BOOLEAN DEFAULT TRUE,
    twitter_channel_id BIGINT,
    twitter_enabled BOOLEAN DEFAULT TRUE,
    updated_at TIMESTAMP DEFAULT NOW()
);
"""

ALTER_GUILD_SETTINGS_TWITTER = """
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS twitter_channel_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS twitter_enabled BOOLEAN DEFAULT TRUE;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS twitter_last_ping_at TIMESTAMP;
"""

ALTER_GUILD_SETTINGS_YOUTUBE = """
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS youtube_channel_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS youtube_enabled BOOLEAN DEFAULT TRUE;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS youtube_last_ping_at TIMESTAMP;
"""

# Per-server settings that used to be single-server .env values (see the 2026-11-02
# entry in CLAUDE.md). NULL means "not set up on this server" — the feature stays
# quiet there rather than falling back to another server's channel or role.
# `legacy_config_imported` makes the one-time copy of the old .env values into the
# home server's row run exactly once, so clearing a value with /setup isn't undone
# by the next restart.
ALTER_GUILD_SETTINGS_MULTI_SERVER = """
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS mod_log_channel_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS clan_watch_channel_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS twitter_ping_role_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS youtube_ping_role_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS legacy_config_imported BOOLEAN NOT NULL DEFAULT FALSE;
"""

# On/testing/off per posting feature (set with /toggle, see
# modules/guild_config/modes.py), the server's test channel that "testing" posts
# to, and roll call's own channel. Existing rows get each feature's default:
# 'on' for X/YouTube/watchdog (what they did before), 'off' for roll call (new).
# The UPDATEs carry a paused X/YouTube feed (enabled = FALSE) over as 'off'.
# They're safe to re-run on every start: modes.set_mode keeps *_enabled in step
# with the mode, so after the first run they match no rows.
ALTER_GUILD_SETTINGS_MODES = """
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS test_channel_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS rollcall_channel_id BIGINT;
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS rollcall_mode VARCHAR(10) NOT NULL DEFAULT 'off'
    CHECK (rollcall_mode IN ('on', 'testing', 'off'));
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS watchdog_mode VARCHAR(10) NOT NULL DEFAULT 'on'
    CHECK (watchdog_mode IN ('on', 'testing', 'off'));
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS twitter_mode VARCHAR(10) NOT NULL DEFAULT 'on'
    CHECK (twitter_mode IN ('on', 'testing', 'off'));
ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS youtube_mode VARCHAR(10) NOT NULL DEFAULT 'on'
    CHECK (youtube_mode IN ('on', 'testing', 'off'));
UPDATE guild_settings SET twitter_mode = 'off' WHERE twitter_enabled IS FALSE AND twitter_mode = 'on';
UPDATE guild_settings SET youtube_mode = 'off' WHERE youtube_enabled IS FALSE AND youtube_mode = 'on';
"""

# A server's clan "family" for the watchdog: a watched member is "in" when they're
# in ANY of their server's clans. Replaces the global COC_CLAN_TAG /
# COC_FAMILY_CLAN_TAGS settings. clan_name is cached for display only.
CREATE_GUILD_CLANS = """
CREATE TABLE IF NOT EXISTS guild_clans (
    guild_id BIGINT NOT NULL,
    clan_tag VARCHAR(20) NOT NULL,
    clan_name VARCHAR(100),
    added_by BIGINT,
    added_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (guild_id, clan_tag)
);
"""

CREATE_YOUTUBE_WATCHED_CHANNELS = """
CREATE TABLE IF NOT EXISTS youtube_watched_channels (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    channel_id VARCHAR(24) NOT NULL,
    channel_name VARCHAR(200),
    last_seen_video_id VARCHAR(11),
    added_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(guild_id, channel_id)
);
"""

ALTER_YOUTUBE_WATCHED_CHANNELS = """
ALTER TABLE youtube_watched_channels ADD COLUMN IF NOT EXISTS channel_name VARCHAR(200);
"""

CREATE_TWITTER_WATCHED_ACCOUNTS = """
CREATE TABLE IF NOT EXISTS twitter_watched_accounts (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    username VARCHAR(50) NOT NULL,
    last_seen_tweet_id BIGINT DEFAULT 0,
    added_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(guild_id, username)
);
"""

CREATE_SEEN_TWEETS = """
CREATE TABLE IF NOT EXISTS seen_tweets (
    tweet_id BIGINT NOT NULL,
    guild_id BIGINT NOT NULL,
    username VARCHAR(50) NOT NULL,
    posted_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (guild_id, tweet_id)
);
"""

# seen_tweets was keyed by tweet_id alone, so when two servers watched the same X
# account the first to claim a tweet stopped the second ever posting it. Dedup is
# per server now. Only fires while the old one-column key is still in place.
MIGRATE_SEEN_TWEETS_PER_GUILD = """
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid
        WHERE c.relname = 'seen_tweets' AND i.indisprimary AND i.indnatts = 1
    ) THEN
        ALTER TABLE seen_tweets DROP CONSTRAINT seen_tweets_pkey;
        ALTER TABLE seen_tweets ADD PRIMARY KEY (guild_id, tweet_id);
    END IF;
END $$;
"""

# Posts saved for seventhmonth.com from X_WEBSITE_ACCOUNTS. They never reach a server, so
# they stay out of seen_tweets (a server's "already posted" list). The website reads this
# table with its own read-only login (RLS, role and policy were set up by hand; see CLAUDE.md).
CREATE_WEBSITE_X_POSTS = """
CREATE TABLE IF NOT EXISTS website_x_posts (
    tweet_id BIGINT PRIMARY KEY,
    username VARCHAR(50) NOT NULL,
    saved_at TIMESTAMP DEFAULT NOW()
);
"""

CREATE_ROSTERS = """
CREATE TABLE IF NOT EXISTS rosters (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    name VARCHAR(100) NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rosters_guild_lower_name
    ON rosters (guild_id, lower(name));
"""

# A roster member is EITHER a Discord user (added by /roster add) OR a raw CoC
# tag (added by /roster addtag); the CHECK enforces at least one. The two
# partial unique indexes stop the same user/tag being added to one roster twice
# while allowing many rows where the other column is NULL.
CREATE_ROSTER_MEMBERS = """
CREATE TABLE IF NOT EXISTS roster_members (
    id SERIAL PRIMARY KEY,
    roster_id INTEGER NOT NULL REFERENCES rosters(id) ON DELETE CASCADE,
    discord_id BIGINT,
    coc_tag VARCHAR(20),
    added_at TIMESTAMP DEFAULT NOW(),
    CHECK (discord_id IS NOT NULL OR coc_tag IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_roster_members_discord
    ON roster_members (roster_id, discord_id) WHERE discord_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_roster_members_tag
    ON roster_members (roster_id, coc_tag) WHERE coc_tag IS NOT NULL;
"""

# A watched roster gets clan leave/rejoin alerts and absence tracking.
# watch_message_id is the id of the auto-refreshed watchlist board the watchdog
# poller keeps in the alert channel (deleted + reposted each poll).
ALTER_ROSTERS_WATCHED = """
ALTER TABLE rosters ADD COLUMN IF NOT EXISTS watched BOOLEAN DEFAULT FALSE;
ALTER TABLE rosters ADD COLUMN IF NOT EXISTS watch_message_id BIGINT;
"""

# Per-tag main-clan membership state, maintained by the watchdog poller.
# `left_at` is when the current absence began (NULL when in clan, or unknown if
# the tag was already out when first seen). `total_absent_seconds` accumulates
# completed absences; the current open stint is added on the fly when displayed.
#
# Keyed per server: each server has its own clan family, so the same player can be
# "in" for one server and "out" for another, with separate absence totals.
CREATE_CLAN_MEMBERSHIP = """
CREATE TABLE IF NOT EXISTS clan_membership (
    guild_id BIGINT NOT NULL,
    coc_tag VARCHAR(20) NOT NULL,
    coc_name VARCHAR(100),
    in_clan BOOLEAN NOT NULL,
    left_at TIMESTAMP,
    total_absent_seconds BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (guild_id, coc_tag)
);
"""

# Older tables are keyed by coc_tag alone. Every existing row belongs to the home
# server (the only server before multi-server support), so the backfill uses its
# id — passed in as $1 by create_tables, since models.py doesn't read settings.
MIGRATE_CLAN_MEMBERSHIP_ADD_GUILD = """
ALTER TABLE clan_membership ADD COLUMN IF NOT EXISTS guild_id BIGINT;
"""

BACKFILL_CLAN_MEMBERSHIP_GUILD = """
UPDATE clan_membership SET guild_id = $1 WHERE guild_id IS NULL;
"""

MIGRATE_CLAN_MEMBERSHIP_GUILD_KEY = """
ALTER TABLE clan_membership ALTER COLUMN guild_id SET NOT NULL;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid
        WHERE c.relname = 'clan_membership' AND i.indisprimary AND i.indnatts = 1
    ) THEN
        ALTER TABLE clan_membership DROP CONSTRAINT clan_membership_pkey;
        ALTER TABLE clan_membership ADD PRIMARY KEY (guild_id, coc_tag);
    END IF;
END $$;
"""

# The clan the tag is currently in: a family clan's name while in_clan, or the
# external clan they left to while out (NULL if clanless/unknown). Powers the
# "from → to" clan movement shown in leave/rejoin alerts.
ALTER_CLAN_MEMBERSHIP_CLAN_NAME = """
ALTER TABLE clan_membership ADD COLUMN IF NOT EXISTS clan_name VARCHAR(100);
"""

# Out-of-family time accumulated during the current day; the daily board (05:00 UTC)
# reports it and then resets it to 0.
ALTER_CLAN_MEMBERSHIP_DAILY = """
ALTER TABLE clan_membership ADD COLUMN IF NOT EXISTS daily_absent_seconds BIGINT NOT NULL DEFAULT 0;
"""

# Short-TTL cache of live CoC player data (name + current clan), keyed by tag
# and shared across all rosters. /roster view reads a row if it's fresh enough
# and only calls the CoC API when it's stale or missing.
CREATE_COC_PLAYER_CACHE = """
CREATE TABLE IF NOT EXISTS coc_player_cache (
    coc_tag VARCHAR(20) PRIMARY KEY,
    coc_name VARCHAR(100),
    clan_name VARCHAR(100),
    trophies INT,
    fetched_at TIMESTAMP DEFAULT NOW()
);
"""

ALTER_COC_PLAYER_CACHE_TROPHIES = """
ALTER TABLE coc_player_cache ADD COLUMN IF NOT EXISTS trophies INT;
"""

# A base post made by /postbase. The layout `link` is deliberately NOT shown in
# the message — it's handed out only through the "Fetch Link" button, and every
# press is recorded in base_post_downloads so the button can show a unique-user
# count. `message_id` is the posted message and doubles as the key the persistent
# view's custom_ids carry, so the buttons keep working across bot restarts.
CREATE_BASE_POSTS = """
CREATE TABLE IF NOT EXISTS base_posts (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    channel_id BIGINT NOT NULL,
    message_id BIGINT UNIQUE,
    author_id BIGINT NOT NULL,
    title VARCHAR(256),
    cc TEXT,
    description TEXT,
    link TEXT NOT NULL,
    image_url TEXT,
    image_filename VARCHAR(256),
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
"""

# One row per (post, user) — the PK makes repeat fetches by the same user a
# no-op, so COUNT(*) is the unique-downloader count shown on the button.
# When TRUE, only admins/Manage Messages can see the download count and the
# downloader list; everyone else gets a refusal. Set per-post at /postbase time.
ALTER_BASE_POSTS_STATS_ADMIN_ONLY = """
ALTER TABLE base_posts ADD COLUMN IF NOT EXISTS stats_admin_only BOOLEAN NOT NULL DEFAULT FALSE;
"""

CREATE_BASE_POST_DOWNLOADS = """
CREATE TABLE IF NOT EXISTS base_post_downloads (
    base_post_id INTEGER NOT NULL REFERENCES base_posts(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL,
    fetched_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (base_post_id, user_id)
);
"""

# A signed purchase agreement. `agreement_text` is copied from the module's constant AT
# SIGN TIME (not a pointer to it), so a later wording change never retroactively alters
# what a past buyer is shown to have agreed to. A signed row is otherwise immutable —
# voiding only stamps the voided_* columns alongside it, never touches the signed fields.
#
# TWO ROW SHAPES live here, and readers (validation.receipt_text / lookup_embed) must
# render both:
#   1. Historical rows from the retired moderator-driven `/agreement send` flow, where a
#      mod typed payer_name / payment_method / payment_contact for a PayPal/Venmo/Wise
#      payment, posted the agreement to a channel, and the buyer signed it there. These
#      carry real dispute evidence, which is why the columns are kept rather than dropped.
#   2. Rows written by `/subscribe`, where an admin opens the flow for a buyer in a ticket
#      and the buyer accepts the terms before being shown the Stripe payment links. Stripe
#      already knows who paid, so payment_method / payment_contact are NULL — the payment
#      is a Stripe subscription, and calling it "PayPal" on a receipt would be wrong. See
#      the DROP DEFAULT in MIGRATE_AGREEMENTS_SELF_SERVE, which is what keeps them NULL.
#      payer_name IS populated on these, from the Stripe customer record at confirmation.
#
# A `/subscribe` row moves through two states: pending (created when the message is
# posted, so the persistent button has an id to carry) -> confirmed (an admin matched it
# to a Stripe subscription). It can be voided from either.
#
# There was previously a `signed` state between them, where the buyer clicked I Agree on a
# T&C PDF. That was removed once Stripe Checkout was configured to collect the same
# consent, so `signed_at` and `agreement_text` are NULL/empty on rows written since. Older
# rows still carry both and remain dispute evidence — readers must handle both shapes.
#
# `confirmed_at` / `confirmed_by` record WHO linked this agreement to a live Stripe
# subscription, which the bot fetches from Stripe's API at confirmation time — so the
# subscription's existence and status are verified, not attested. What remains human
# judgement is WHICH Stripe subscription belongs to WHICH Discord user: Stripe has no
# idea who its customers are on Discord. `subscribers.linked_by` records that call too.
#
# order_ref is NULL on self-serve rows. It is tempting to record the chosen tier there,
# but the buyer signs BEFORE picking a tier and the payment buttons are Stripe-hosted
# link buttons — the bot never observes which one was clicked, so any tier stored would
# be a guess. Don't assume this field is populated.
CREATE_AGREEMENTS = """
CREATE TABLE IF NOT EXISTS agreements (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    channel_id BIGINT,
    message_id BIGINT UNIQUE,
    buyer_id BIGINT NOT NULL,
    sent_by BIGINT,
    payer_name VARCHAR(200),
    payment_method VARCHAR(20),
    payment_contact VARCHAR(320),
    amount_cents INTEGER,
    order_ref VARCHAR(200),
    agreement_text TEXT NOT NULL,
    signed_at TIMESTAMP,
    voided_at TIMESTAMP,
    voided_by BIGINT,
    void_reason VARCHAR(512),
    confirmed_at TIMESTAMP,
    confirmed_by BIGINT,
    created_at TIMESTAMP DEFAULT NOW()
);
"""

# The moderator-driven flow required payer_name / payment_contact / sent_by / channel_id;
# self-serve `/subscribe` signatures have none of them. Relax the constraints on tables
# created before that change. Idempotent: DROP NOT NULL on an already-nullable column is
# a no-op, so this is safe to re-run.
#
# DROP DEFAULT on payment_method is load-bearing, not tidy-up. MIGRATE_AGREEMENTS_PAYMENT_FIELDS
# adds that column with DEFAULT 'PayPal' to backfill pre-existing rows, which was accurate
# when PayPal was the only option. Payment now runs through Stripe and `/subscribe` inserts
# no payment_method at all — but the default silently filled it in anyway, so every new
# receipt printed "Payment Method: PayPal" for a Stripe purchase. The column must actually
# be NULL for receipt_text/lookup_embed to omit the line, which is what they already do.
# Historical rows keep their stored value; only the default for new inserts goes away.
MIGRATE_AGREEMENTS_SELF_SERVE = """
ALTER TABLE agreements ALTER COLUMN payer_name DROP NOT NULL;
ALTER TABLE agreements ALTER COLUMN payment_contact DROP NOT NULL;
ALTER TABLE agreements ALTER COLUMN payment_method DROP NOT NULL;
ALTER TABLE agreements ALTER COLUMN payment_method DROP DEFAULT;
ALTER TABLE agreements ALTER COLUMN sent_by DROP NOT NULL;
ALTER TABLE agreements ALTER COLUMN channel_id DROP NOT NULL;
"""

# Clear the 'PayPal' the DEFAULT above wrote onto `/subscribe` rows before it was dropped.
#
# Targets only rows with NO payment_contact: the retired moderator flow required one
# (payment_contact was NOT NULL until MIGRATE_AGREEMENTS_SELF_SERVE), so its rows always
# have it and are left untouched — their 'PayPal' is real dispute evidence. A `/subscribe`
# row never sets it. That makes the split reliable without guessing from timestamps.
#
# Also skips rows WITH an amount: `/agreement record` (a manual purchase) stores a real
# 'PayPal' with no payment_contact, and is the only writer of agreements.amount_cents.
# Without that clause every restart erased the method from manual PayPal purchases, and
# their receipts then described them as Stripe purchases.
CLEAR_DEFAULTED_PAYMENT_METHOD = """
UPDATE agreements
   SET payment_method = NULL
 WHERE payment_method = 'PayPal'
   AND payment_contact IS NULL
   AND amount_cents IS NULL;
"""

# Records who linked this agreement to a live Stripe subscription — see the table comment.
MIGRATE_AGREEMENTS_CONFIRMATION = """
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMP;
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS confirmed_by BIGINT;
"""

# /trackingon subscribes a Discord user to DM alerts on a CoC player tag when
# is_likely_to_be_hit_next()'s status crosses between LIKELY_TARGET and
# NOT_FLAGGED (never on UNKNOWN or a same-status poll). last_status stores the
# last-seen status string so the poller can diff it against the current
# result each cycle; NULL means "never successfully checked yet" (distinct
# from a real status), so the first successful check seeds it silently
# without sending a spurious "changed" DM.
CREATE_RANKED_TRACKING = """
CREATE TABLE IF NOT EXISTS ranked_tracking (
    id SERIAL PRIMARY KEY,
    discord_id BIGINT NOT NULL,
    coc_tag VARCHAR(20) NOT NULL,
    last_status VARCHAR(20),
    updated_at TIMESTAMP DEFAULT NOW(),
    created_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(discord_id, coc_tag)
);
"""

# paypal_email was renamed to paypal_contact, which is now further renamed (with
# payer_name) to the processor-agnostic payment_contact/payer_name so Venmo and Wise
# can be recorded alongside PayPal. RENAME COLUMN has no IF EXISTS form, and a fresh
# install's CREATE TABLE above already uses the new names, so each rename is guarded to
# only fire when the old column name is still present. Existing rows predate
# payment_method entirely (it didn't exist), so ADD COLUMN backfills 'PayPal' for them
# via DEFAULT — accurate, since PayPal was the only option before this change.
MIGRATE_AGREEMENTS_PAYMENT_FIELDS = """
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'agreements' AND column_name = 'paypal_email'
    ) THEN
        ALTER TABLE agreements RENAME COLUMN paypal_email TO payment_contact;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'agreements' AND column_name = 'paypal_contact'
    ) THEN
        ALTER TABLE agreements RENAME COLUMN paypal_contact TO payment_contact;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'agreements' AND column_name = 'paypal_name'
    ) THEN
        ALTER TABLE agreements RENAME COLUMN paypal_name TO payer_name;
    END IF;
END $$;
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20) NOT NULL DEFAULT 'PayPal';
"""

# One row per subscription period bought through /subscribe, created when an admin
# confirms a payment and picks the matching subscription out of Stripe.
#
# A RESUB CREATES A NEW ROW — the table is a history, not current state per person.
# Ask "is this user subscribed?" by looking for any row of theirs whose status is
# still live, not by expecting one row per Discord user.
#
# `status` and `current_period_end` mirror Stripe's own subscription fields verbatim
# (active, past_due, canceled, unpaid, incomplete, ...) so the refresh job copies them
# across with no translation table. They are refreshed on a schedule rather than pushed:
# there is no Stripe webhook, so a status here is only as fresh as the last poll.
#
# The unique index on stripe_subscription_id is what stops one Stripe subscription
# being attributed to two different Discord users. `linked_by` records the admin who
# made that match — Stripe has no idea who its customers are on Discord, so the
# mapping is human judgement, and this is the audit trail for it.
CREATE_SUBSCRIBERS = """
CREATE TABLE IF NOT EXISTS subscribers (
    id SERIAL PRIMARY KEY,
    discord_id BIGINT NOT NULL,
    guild_id BIGINT NOT NULL,
    agreement_id INTEGER REFERENCES agreements(id) ON DELETE SET NULL,
    stripe_subscription_id VARCHAR(255),
    stripe_customer_id VARCHAR(255),
    payer_name VARCHAR(200),
    email VARCHAR(320),
    tier VARCHAR(50),
    status VARCHAR(30) NOT NULL,
    current_period_end TIMESTAMP,
    payment_method VARCHAR(30),
    amount_cents INTEGER,
    linked_by BIGINT NOT NULL,
    relinked_by BIGINT,
    relinked_at TIMESTAMP,
    archived_at TIMESTAMP,
    archived_by BIGINT,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_subscribers_stripe_sub
    ON subscribers (stripe_subscription_id) WHERE stripe_subscription_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_subscribers_discord ON subscribers (discord_id);
"""

# `/purchases relink` corrects an admin picking the wrong payment out of the Stripe
# dropdown. Kept alongside linked_by rather than overwriting it: a correction is exactly
# when you want to see who touched the row and when. NULL means never relinked.
MIGRATE_SUBSCRIBERS_RELINK = """
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS relinked_by BIGINT;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS relinked_at TIMESTAMP;
"""

# `/purchases archive` closes out a month: last month's purchases stop counting as
# current access so the active list is only this month's, WITHOUT deleting anything.
# These rows are the purchase log and dispute evidence — nothing here ever removes a
# row, and a resub still creates a new one.
#
# Archiving is a separate flag rather than a `status` value on purpose: `status`
# mirrors Stripe's own string verbatim (see the table comment), and inventing a local
# value for it would break that correspondence and confuse the refresh job.
# Not every buyer pays through Stripe — some still use PayPal/Venmo/Wise/cash, recorded
# by `/agreement record`. Those rows have no Stripe objects at all, so the two Stripe
# columns become nullable and the unique index becomes PARTIAL: without the WHERE clause
# a second manual row would collide with the first on NULL in some engines, and it also
# stops NULL being treated as a linkable value.
#
# `payment_method` NULL means Stripe; anything else names how they actually paid. A
# manual row is identified by stripe_subscription_id IS NULL, never by a sentinel id.
# `/agreement record` captures how much a non-Stripe buyer paid. Stripe rows get this
# from the Stripe API; for a manual row nothing else knows it, and a receipt without an
# amount is weak dispute evidence.
MIGRATE_AGREEMENTS_AMOUNT = """
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS amount_cents INTEGER;
"""

MIGRATE_SUBSCRIBERS_MANUAL = """
ALTER TABLE subscribers ALTER COLUMN stripe_subscription_id DROP NOT NULL;
ALTER TABLE subscribers ALTER COLUMN stripe_customer_id DROP NOT NULL;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30);
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS amount_cents INTEGER;
DROP INDEX IF EXISTS idx_subscribers_stripe_sub;
CREATE UNIQUE INDEX IF NOT EXISTS idx_subscribers_stripe_sub
    ON subscribers (stripe_subscription_id) WHERE stripe_subscription_id IS NOT NULL;
"""

MIGRATE_SUBSCRIBERS_ARCHIVE = """
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS archived_by BIGINT;
CREATE INDEX IF NOT EXISTS idx_subscribers_archived ON subscribers (guild_id, archived_at);
"""

# The old `subscriptions` table was shaped for the deleted FastAPI checkout site's
# webhook (keyed on a checkout session id). That site is gone and the table never held
# a real row; `subscribers` replaces it. Dropping it keeps one purchase table, not two.
DROP_LEGACY_SUBSCRIPTIONS = """
DROP TABLE IF EXISTS subscriptions;
"""

# Admin-managed one-time products sold alongside the L1/L2 tiers — any name an admin enters.
# Each is a name plus a Stripe Payment Link, per guild. A sale runs through exactly the
# same agreements -> subscribers pipeline as a tier purchase; `product_id` on both of
# those tables is what tells the two apart.
#
# Removal is a SOFT delete (`removed_at`), never a DELETE: past purchases reference the
# row, and the purchase log must keep saying what was bought. The unique name index is
# partial on `removed_at IS NULL`, so a removed product's name can be reused.
CREATE_PRODUCTS = """
CREATE TABLE IF NOT EXISTS products (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    name VARCHAR(100) NOT NULL,
    payment_link TEXT NOT NULL,
    description VARCHAR(300),
    created_by BIGINT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    removed_at TIMESTAMP,
    removed_by BIGINT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_products_guild_name
    ON products (guild_id, lower(name)) WHERE removed_at IS NULL;
"""

# Ties a purchase to the product it sold. NULL on both tables means a tier purchase
# (/subscribe) or a manual one (/agreement record) — every row that existed before
# products did. `agreements.product_name` is a SNAPSHOT of the name at sale time: the
# agreement is dispute evidence, so it must say what was sold without depending on a
# join to a row an admin could later remove.
MIGRATE_PURCHASE_PRODUCTS = """
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS product_id INTEGER REFERENCES products(id) ON DELETE SET NULL;
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS product_name VARCHAR(100);
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS product_id INTEGER REFERENCES products(id) ON DELETE SET NULL;
"""

# The products a /subscribe purchase was limited to (`/subscribe <member> product:`).
# NULL means every product of the server. Confirm lists only payments made through
# these products' Payment Links. No FK: it's an array, and a product removed later
# simply has no links left to list.
MIGRATE_AGREEMENTS_OFFERED_PRODUCTS = """
ALTER TABLE agreements ADD COLUMN IF NOT EXISTS offered_product_ids INTEGER[];
"""

# Which server owns each Stripe Payment Link. Products are website pages (the
# buttons under /subscribe); the buy.stripe.com links found on a product's page are
# claimed here by the first server to add it, and Confirm only ever lists payments
# made through a server's own links — so one server's admins never see another
# server's buyers, even though every server shares one Stripe account.
#
# plink_id is the PRIMARY KEY on purpose: that is what makes ownership first-come,
# one server per link. Releasing happens only through /product remove. product_id
# is the product whose page the link was found on, which is how a confirmed
# payment learns what was bought.
CREATE_STRIPE_PAYMENT_LINKS = """
CREATE TABLE IF NOT EXISTS stripe_payment_links (
    plink_id VARCHAR(64) PRIMARY KEY,
    url TEXT NOT NULL,
    guild_id BIGINT NOT NULL,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    claimed_at TIMESTAMP DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_stripe_payment_links_guild ON stripe_payment_links (guild_id);
"""

# --- tickets ------------------------------------------------------------------
# Per-server ticket system (modules/tickets). These are their own tables rather
# than more guild_settings columns on purpose: every poller reads guild_settings,
# and an ALTER TABLE on it at startup waits on any session holding it (the
# 2026-10-29 `ALTER TABLE rosters` hang). CREATE TABLE IF NOT EXISTS never does.

# Where the panel sits, where ticket channels are created, where transcripts go,
# and what the panel says. panel_image is a filename under TICKET_IMAGE_DIR.
CREATE_TICKET_CONFIG = """
CREATE TABLE IF NOT EXISTS ticket_config (
    guild_id BIGINT PRIMARY KEY,
    panel_channel_id BIGINT,
    category_id BIGINT,
    log_channel_id BIGINT,
    panel_message_id BIGINT,
    panel_title VARCHAR(256),
    panel_body TEXT,
    panel_image VARCHAR(100),
    panel_thumbnail VARCHAR(100),
    updated_at TIMESTAMP DEFAULT NOW()
);
"""

# One row per ticket type = one button on the panel, plus the message posted at
# the top of every ticket of that type. Removal is a SOFT delete so open tickets
# of a removed type can still be closed; the unique name index is partial on
# `removed_at IS NULL`, so a removed type's name can be reused.
CREATE_TICKET_TYPES = """
CREATE TABLE IF NOT EXISTS ticket_types (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    name VARCHAR(80) NOT NULL,
    emoji VARCHAR(100),
    title VARCHAR(256),
    body TEXT,
    image VARCHAR(100),
    thumbnail VARCHAR(100),
    created_by BIGINT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    removed_at TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ticket_types_guild_name
    ON ticket_types (guild_id, lower(name)) WHERE removed_at IS NULL;
"""

# The small top-right picture (a components-v2 section thumbnail), added after
# the ticket tables shipped. Each ALTER is guarded by an information_schema check,
# so once the column exists startup never takes the table lock again (an
# unguarded ADD COLUMN IF NOT EXISTS still locks — the 2026-10-29 hang).
MIGRATE_TICKET_THUMBNAILS = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'ticket_config' AND column_name = 'panel_thumbnail'
    ) THEN
        ALTER TABLE ticket_config ADD COLUMN panel_thumbnail VARCHAR(100);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'ticket_types' AND column_name = 'thumbnail'
    ) THEN
        ALTER TABLE ticket_types ADD COLUMN thumbnail VARCHAR(100);
    END IF;
END $$;
"""

# Roles that can see every ticket and close them (admins always can).
CREATE_TICKET_STAFF_ROLES = """
CREATE TABLE IF NOT EXISTS ticket_staff_roles (
    guild_id BIGINT NOT NULL,
    role_id BIGINT NOT NULL,
    added_by BIGINT,
    added_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (guild_id, role_id)
);
"""

# One row per ticket ever opened. The row is inserted BEFORE the channel exists
# (the Close button's custom_id needs the id), so channel_id is NULL for a
# moment. The partial unique index is what enforces "one open ticket per member
# per type" and makes a double-click lose the insert. type_name is a snapshot
# for the transcript, since the type can be renamed or removed later. number is
# the per-server ticket number shown to people (channel `ticket-sup-1000`),
# assigned by storage.create_ticket; it's NULL on tickets opened before it existed.
CREATE_TICKETS = """
CREATE TABLE IF NOT EXISTS tickets (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    type_id INTEGER REFERENCES ticket_types(id) ON DELETE SET NULL,
    type_name VARCHAR(80) NOT NULL,
    channel_id BIGINT,
    opener_id BIGINT NOT NULL,
    opened_at TIMESTAMP DEFAULT NOW(),
    closed_at TIMESTAMP,
    closed_by BIGINT,
    number INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_one_open
    ON tickets (guild_id, opener_id, type_id) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_tickets_channel ON tickets (channel_id);
"""

# Per-server ticket numbers, added after the tickets table shipped. Guarded like
# MIGRATE_TICKET_THUMBNAILS so startup never takes the table lock once it's done.
MIGRATE_TICKET_NUMBERS = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'tickets' AND column_name = 'number'
    ) THEN
        ALTER TABLE tickets ADD COLUMN number INTEGER;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes WHERE indexname = 'idx_tickets_guild_number'
    ) THEN
        CREATE UNIQUE INDEX idx_tickets_guild_number ON tickets (guild_id, number);
    END IF;
END $$;
"""

# --- event tickets ------------------------------------------------------------
# A second, separate ticket system (modules/tickets/systems.py EVENT_TICKETS,
# /eventticket). Same shape as the four ticket tables above, column for column,
# so the shared storage code runs on either set; only the table and index names
# differ. Created with every column up front, so no migration is needed. Keep
# these in step with the ticket tables: a column added there must be added here
# too (guarded the same way), or storage queries on event tickets will fail.
CREATE_EVENT_TICKET_CONFIG = """
CREATE TABLE IF NOT EXISTS event_ticket_config (
    guild_id BIGINT PRIMARY KEY,
    panel_channel_id BIGINT,
    category_id BIGINT,
    log_channel_id BIGINT,
    panel_message_id BIGINT,
    panel_title VARCHAR(256),
    panel_body TEXT,
    panel_image VARCHAR(100),
    panel_thumbnail VARCHAR(100),
    updated_at TIMESTAMP DEFAULT NOW()
);
"""

CREATE_EVENT_TICKET_TYPES = """
CREATE TABLE IF NOT EXISTS event_ticket_types (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    name VARCHAR(80) NOT NULL,
    emoji VARCHAR(100),
    title VARCHAR(256),
    body TEXT,
    image VARCHAR(100),
    thumbnail VARCHAR(100),
    created_by BIGINT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    removed_at TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_event_ticket_types_guild_name
    ON event_ticket_types (guild_id, lower(name)) WHERE removed_at IS NULL;
"""

CREATE_EVENT_TICKET_STAFF_ROLES = """
CREATE TABLE IF NOT EXISTS event_ticket_staff_roles (
    guild_id BIGINT NOT NULL,
    role_id BIGINT NOT NULL,
    added_by BIGINT,
    added_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (guild_id, role_id)
);
"""

CREATE_EVENT_TICKETS = """
CREATE TABLE IF NOT EXISTS event_tickets (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    type_id INTEGER REFERENCES event_ticket_types(id) ON DELETE SET NULL,
    type_name VARCHAR(80) NOT NULL,
    channel_id BIGINT,
    opener_id BIGINT NOT NULL,
    opened_at TIMESTAMP DEFAULT NOW(),
    closed_at TIMESTAMP,
    closed_by BIGINT,
    number INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_event_tickets_one_open
    ON event_tickets (guild_id, opener_id, type_id) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_event_tickets_channel ON event_tickets (channel_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_event_tickets_guild_number
    ON event_tickets (guild_id, number);
"""

# Info buttons on a ticket panel: pressing one shows its message to the clicker
# only (an ephemeral reply) and opens nothing. One table per ticket system, like
# the others. Hard-deleted on remove: nothing references a row, and a click on a
# removed button just says it's gone. Added after the ticket tables shipped, but
# as new tables, so CREATE TABLE IF NOT EXISTS needs no lock on anything live.
CREATE_TICKET_PANEL_BUTTONS = """
CREATE TABLE IF NOT EXISTS ticket_panel_buttons (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    label VARCHAR(80) NOT NULL,
    emoji VARCHAR(100),
    title VARCHAR(256),
    body TEXT,
    created_by BIGINT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ticket_panel_buttons_guild_label
    ON ticket_panel_buttons (guild_id, lower(label));
"""

CREATE_EVENT_TICKET_PANEL_BUTTONS = """
CREATE TABLE IF NOT EXISTS event_ticket_panel_buttons (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    label VARCHAR(80) NOT NULL,
    emoji VARCHAR(100),
    title VARCHAR(256),
    body TEXT,
    created_by BIGINT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_event_ticket_panel_buttons_guild_label
    ON event_ticket_panel_buttons (guild_id, lower(label));
"""

# One row per server: where /welcome posts and what it says. Its own table, not
# guild_settings columns, so no startup ALTER ever locks a table every poller
# reads (the 2026-10-29 hang). NULL title and body = the built-in default text.
# `mode` is on/testing/off (see modules/guild_config/modes.py); NULL falls back
# to `enabled`, which set_mode keeps in step (enabled = mode != 'off').
CREATE_WELCOME_CONFIG = """
CREATE TABLE IF NOT EXISTS welcome_config (
    guild_id BIGINT PRIMARY KEY,
    channel_id BIGINT,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    mode VARCHAR(10),
    title VARCHAR(256),
    body TEXT,
    image VARCHAR(100),
    updated_at TIMESTAMP DEFAULT NOW()
);
"""

# welcome_config shipped without `mode` (2026-11-26). Guarded so the ALTER, and
# its table lock, only ever runs once.
MIGRATE_WELCOME_MODE = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'welcome_config' AND column_name = 'mode'
    ) THEN
        ALTER TABLE welcome_config ADD COLUMN mode VARCHAR(10);
    END IF;
END $$;
"""

# --- Legends subscriptions ----------------------------------------------------
# One row per completed checkout on the Legends Payment Links (modules/subscriptions/
# legends.py), found by polling Stripe — there is no webhook. Its own table rather
# than `subscribers` rows: the buyer's Discord identity is only a typed username, so
# there's no discord_id to put in subscribers' NOT NULL column. The checkout session
# id is the primary key, so a session seen on two polls is stored once.
#
# kind 'subscribe' = a new L2/3 or L1 subscription; 'upgrade' = the one-time upgrade
# link, whose stripe_subscription_id is the subscription it switched to L1 (if any).
# All times are naive UTC, like every other TIMESTAMP column here.
CREATE_LEGENDS_PURCHASES = """
CREATE TABLE IF NOT EXISTS legends_purchases (
    checkout_session_id VARCHAR(255) PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    kind VARCHAR(20) NOT NULL,
    tier VARCHAR(10),
    stripe_subscription_id VARCHAR(255),
    customer_id VARCHAR(255),
    payer_name VARCHAR(200),
    email VARCHAR(320),
    discord_username VARCHAR(100),
    discord_username_norm VARCHAR(100),
    amount_cents INTEGER,
    paid_at TIMESTAMP NOT NULL,
    align_state VARCHAR(20),
    cycle_target TIMESTAMP,
    align_error TEXT,
    upgrade_result VARCHAR(20),
    status VARCHAR(30),
    cancel_at_period_end BOOLEAN NOT NULL DEFAULT FALSE,
    current_period_end TIMESTAMP,
    notified_at TIMESTAMP,
    lapse_notified_status VARCHAR(30),
    cancel_notified_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_legends_purchases_sub
    ON legends_purchases (stripe_subscription_id) WHERE kind = 'subscribe';
CREATE INDEX IF NOT EXISTS idx_legends_purchases_guild ON legends_purchases (guild_id);
"""

# Where a server's purchase alerts post and which roles they ping (/setup
# purchasealerts). Own table, not guild_settings columns: a startup ALTER on
# guild_settings waits on any session reading it (the 2026-10-29 hang).
CREATE_PURCHASE_ALERT_CONFIG = """
CREATE TABLE IF NOT EXISTS purchase_alert_config (
    guild_id BIGINT PRIMARY KEY,
    channel_id BIGINT,
    role_ids BIGINT[] NOT NULL DEFAULT '{}',
    updated_at TIMESTAMP DEFAULT NOW()
);
"""


ALL_TABLES = (
    "legends_purchases",
    "purchase_alert_config",
    "stripe_payment_links",
    "event_ticket_panel_buttons",
    "ticket_panel_buttons",
    "event_tickets",
    "event_ticket_staff_roles",
    "event_ticket_types",
    "event_ticket_config",
    "tickets",
    "ticket_staff_roles",
    "ticket_types",
    "ticket_config",
    "subscribers",
    "ranked_tracking",
    "agreements",
    "products",
    "base_post_downloads",
    "base_posts",
    "website_x_posts",
    "seen_tweets",
    "twitter_watched_accounts",
    "youtube_watched_channels",
    "coc_player_cache",
    "clan_membership",
    "roster_members",
    "rosters",
    "guild_clans",
    "users",
    "legend_snapshots",
    "base_cache",
    "watched_channels",
    "guild_settings",
    "welcome_config",  # no foreign keys; order doesn't matter
)


async def create_tables(pool: asyncpg.Pool, home_guild_id: int = 0) -> None:
    """Create tables if they do not exist.

    `home_guild_id` is the server that owned all data before multi-server
    support; pre-existing clan_membership rows are assigned to it.
    """
    async with pool.acquire() as conn:
        logger.info("Ensuring pgvector extension is installed")
        await conn.execute(CREATE_VECTOR_EXTENSION)
        table_ddls = (
            (CREATE_USERS, "users"),
            (CREATE_LEGEND_SNAPSHOTS, "legend_snapshots"),
            (CREATE_BASE_CACHE, "base_cache"),
            (CREATE_WATCHED_CHANNELS, "watched_channels"),
            (CREATE_GUILD_SETTINGS, "guild_settings"),
        )

        for ddl, name in table_ddls:
            logger.info("Creating table %s if not exists", name)
            await conn.execute(ddl)
            if name == "users":
                logger.info("Applying multi-account migration to users")
                await conn.execute(MIGRATE_USERS_MULTI_ACCOUNT)

        logger.info("Applying guild_settings X column migrations if needed")
        await conn.execute(ALTER_GUILD_SETTINGS_TWITTER)

        x_ddls = (
            (CREATE_TWITTER_WATCHED_ACCOUNTS, "twitter_watched_accounts"),
            (CREATE_SEEN_TWEETS, "seen_tweets"),
            (CREATE_WEBSITE_X_POSTS, "website_x_posts"),
        )
        for ddl, name in x_ddls:
            logger.info("Creating table %s if not exists", name)
            await conn.execute(ddl)
        logger.info("Applying seen_tweets per-server key migration if needed")
        await conn.execute(MIGRATE_SEEN_TWEETS_PER_GUILD)

        logger.info("Applying guild_settings youtube column migrations if needed")
        await conn.execute(ALTER_GUILD_SETTINGS_YOUTUBE)

        logger.info("Creating table youtube_watched_channels if not exists")
        await conn.execute(CREATE_YOUTUBE_WATCHED_CHANNELS)
        logger.info("Applying youtube_watched_channels column migrations if needed")
        await conn.execute(ALTER_YOUTUBE_WATCHED_CHANNELS)

        logger.info("Creating table rosters if not exists")
        await conn.execute(CREATE_ROSTERS)
        logger.info("Creating table roster_members if not exists")
        await conn.execute(CREATE_ROSTER_MEMBERS)
        logger.info("Applying rosters watched column migration if needed")
        await conn.execute(ALTER_ROSTERS_WATCHED)
        logger.info("Creating table coc_player_cache if not exists")
        await conn.execute(CREATE_COC_PLAYER_CACHE)
        logger.info("Applying coc_player_cache trophies column migration if needed")
        await conn.execute(ALTER_COC_PLAYER_CACHE_TROPHIES)
        logger.info("Creating table clan_membership if not exists")
        await conn.execute(CREATE_CLAN_MEMBERSHIP)
        logger.info("Applying clan_membership clan_name column migration if needed")
        await conn.execute(ALTER_CLAN_MEMBERSHIP_CLAN_NAME)
        logger.info("Applying clan_membership daily_absent_seconds column migration if needed")
        await conn.execute(ALTER_CLAN_MEMBERSHIP_DAILY)
        logger.info("Applying clan_membership per-server migration if needed")
        await conn.execute(MIGRATE_CLAN_MEMBERSHIP_ADD_GUILD)
        await conn.execute(BACKFILL_CLAN_MEMBERSHIP_GUILD, home_guild_id)
        await conn.execute(MIGRATE_CLAN_MEMBERSHIP_GUILD_KEY)

        logger.info("Applying guild_settings multi-server columns if needed")
        await conn.execute(ALTER_GUILD_SETTINGS_MULTI_SERVER)
        logger.info("Applying guild_settings feature-mode columns if needed")
        await conn.execute(ALTER_GUILD_SETTINGS_MODES)
        logger.info("Creating table guild_clans if not exists")
        await conn.execute(CREATE_GUILD_CLANS)

        logger.info("Creating table base_posts if not exists")
        await conn.execute(CREATE_BASE_POSTS)
        logger.info("Applying base_posts stats_admin_only column migration if needed")
        await conn.execute(ALTER_BASE_POSTS_STATS_ADMIN_ONLY)
        logger.info("Creating table base_post_downloads if not exists")
        await conn.execute(CREATE_BASE_POST_DOWNLOADS)

        logger.info("Creating table agreements if not exists")
        await conn.execute(CREATE_AGREEMENTS)
        logger.info("Applying agreements payment field migrations if needed")
        await conn.execute(MIGRATE_AGREEMENTS_PAYMENT_FIELDS)
        # Must run AFTER the line above, which re-adds payment_method as NOT NULL.
        logger.info("Applying agreements self-serve migration if needed")
        await conn.execute(MIGRATE_AGREEMENTS_SELF_SERVE)
        logger.info("Applying agreements confirmation migration if needed")
        await conn.execute(MIGRATE_AGREEMENTS_CONFIRMATION)
        logger.info("Applying agreements amount migration if needed")
        await conn.execute(MIGRATE_AGREEMENTS_AMOUNT)
        # Must run AFTER the self-serve migration, which drops the DEFAULT that wrote these,
        # and after the amount migration, since it reads amount_cents.
        logger.info("Clearing defaulted PayPal payment_method from self-serve rows")
        await conn.execute(CLEAR_DEFAULTED_PAYMENT_METHOD)

        logger.info("Creating table ranked_tracking if not exists")
        await conn.execute(CREATE_RANKED_TRACKING)

        logger.info("Creating table subscribers if not exists")
        await conn.execute(CREATE_SUBSCRIBERS)
        logger.info("Dropping legacy subscriptions table if present")
        await conn.execute(DROP_LEGACY_SUBSCRIPTIONS)
        logger.info("Applying subscribers relink migration if needed")
        await conn.execute(MIGRATE_SUBSCRIBERS_RELINK)
        logger.info("Applying subscribers archive migration if needed")
        await conn.execute(MIGRATE_SUBSCRIBERS_ARCHIVE)
        logger.info("Applying subscribers manual-payment migration if needed")
        await conn.execute(MIGRATE_SUBSCRIBERS_MANUAL)

        # After agreements + subscribers: the migration adds FKs from both to products.
        logger.info("Creating table products if not exists")
        await conn.execute(CREATE_PRODUCTS)
        logger.info("Applying purchase product migration if needed")
        await conn.execute(MIGRATE_PURCHASE_PRODUCTS)
        logger.info("Applying agreements offered-products migration if needed")
        await conn.execute(MIGRATE_AGREEMENTS_OFFERED_PRODUCTS)
        # After products: it references them.
        logger.info("Creating table stripe_payment_links if not exists")
        await conn.execute(CREATE_STRIPE_PAYMENT_LINKS)

        logger.info("Creating ticket tables if not exist")
        await conn.execute(CREATE_TICKET_CONFIG)
        await conn.execute(CREATE_TICKET_TYPES)
        await conn.execute(MIGRATE_TICKET_THUMBNAILS)
        await conn.execute(CREATE_TICKET_STAFF_ROLES)
        # After ticket_types: it references them.
        await conn.execute(CREATE_TICKETS)
        await conn.execute(MIGRATE_TICKET_NUMBERS)

        logger.info("Creating event ticket tables if not exist")
        await conn.execute(CREATE_EVENT_TICKET_CONFIG)
        await conn.execute(CREATE_EVENT_TICKET_TYPES)
        await conn.execute(CREATE_EVENT_TICKET_STAFF_ROLES)
        # After event_ticket_types: it references them.
        await conn.execute(CREATE_EVENT_TICKETS)

        logger.info("Creating table welcome_config if not exists")
        await conn.execute(CREATE_WELCOME_CONFIG)
        await conn.execute(MIGRATE_WELCOME_MODE)

        logger.info("Creating ticket panel button tables if not exist")
        await conn.execute(CREATE_TICKET_PANEL_BUTTONS)
        await conn.execute(CREATE_EVENT_TICKET_PANEL_BUTTONS)

        logger.info("Creating Legends subscription tables if not exist")
        await conn.execute(CREATE_LEGENDS_PURCHASES)
        await conn.execute(CREATE_PURCHASE_ALERT_CONFIG)


async def drop_tables(pool: asyncpg.Pool) -> None:
    """Drop all tables. Intended for test teardown only."""
    async with pool.acquire() as conn:
        for name in ALL_TABLES:
            logger.warning("Dropping table %s", name)
            await conn.execute(f"DROP TABLE IF EXISTS {name} CASCADE;")
