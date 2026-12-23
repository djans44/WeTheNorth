import contextvars
import datetime
import decimal
import hmac
import logging
import os
import pathlib
import secrets
import threading
import time
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from starlette.middleware.sessions import SessionMiddleware

from app import adp as adprules
from app import crests as crestrules
from app import honours
from app import yahoo as yahooapi
from app import rosterpaste
from app import rosters as rosterrules
from app import standings
from app import summaries
from app import draft as draftboard
from app import transactions as txn
from app.keeperrules import next_free_round

load_dotenv()

# Uvicorn's logger, so anything reported here lands in the Render log beside
# the request that caused it.
log = logging.getLogger("uvicorn.error")

# The league runs on Eastern time and every keeper window closes at
# 11:59:59pm Eastern on its last day. Timestamps are stored as UTC, so a
# window closing at the end of Sep 10 is 03:59 UTC on Sep 11 -- printed raw it
# names the wrong day. Anything shown as a league date converts through here
# first. ZoneInfo, not a fixed -5, so the switch to daylight time is handled.
LEAGUE_TZ = ZoneInfo("America/Toronto")


def league_dates(opens, closes):
    """The span of a window as two league dates, e.g. "Sep 4 - Sep 11".

    No time of day: every window closes at the same hour, so printing it on
    each of three cards says nothing the page cannot say once. The day is the
    part that differs, and it is the part an owner is counting.
    """
    def day(ts):
        d = ts.astimezone(LEAGUE_TZ)
        # Not %-d: that is glibc only and would work on Render and crash on
        # the Windows machine this is developed on.
        return "%s %d" % (d.strftime("%b"), d.day)

    return "%s – %s" % (day(opens), day(closes))


def league_moment(s):
    """A wall-clock string from a datetime-local input, read as league time.

    The browser sends "2026-09-10T23:59" with no zone on it at all. Handed
    to Postgres as text it is cast using the session's timezone, which is
    GMT -- so an admin typing 11:59pm set the deadline to 7:59pm Eastern,
    four hours early, and nothing on any page said so. Attaching the zone
    here means the instant stored is the one that was typed.
    """
    return datetime.datetime.fromisoformat(s).replace(tzinfo=LEAGUE_TZ)


def league_field(ts):
    """A stored instant as the wall-clock string a datetime-local expects.

    The mirror of league_moment. Without it the form reads back the UTC
    hour, so an admin who saved 11:59pm correctly would reopen the page,
    see 3:59am, and "fix" it.
    """
    if not ts:
        return ""
    return ts.astimezone(LEAGUE_TZ).strftime("%Y-%m-%dT%H:%M")


STATIC_DIR = pathlib.Path("app/static")
# Paths the session guard lets past. "/tasks/summaries" is not public in
# any ordinary sense -- it is called by a clock outside the app, so there is
# no session to have, and it checks a shared secret of its own instead. It is
# listed here because the middleware below only knows about sessions, and
# without it the pinger is redirected to the front door forever.
PUBLIC_PATHS = {"/", "/login", "/logout", "/health", "/awake", "/preview",
                "/tasks/summaries"}

# Sixteen swatches for thirteen owners. Every one is dark enough that
# parchment text sits on it legibly, which is why nothing in this codebase
# calculates contrast -- the avatar foreground is always #EDE4D3.
# Single source of truth: feeds the pickers and validates every save.
AVATAR_PALETTE = [
    ("Oxblood",      "#6B1F24"),
    ("Rust",         "#8C4425"),
    ("Antique gold", "#8A6D1F"),
    ("Olive",        "#55622F"),
    ("Forest",       "#2C4733"),
    ("Pine",         "#1F4A42"),
    ("Deep teal",    "#1B5560"),
    ("Northern ice", "#3C6E88"),
    ("Slate",        "#2F4A66"),
    ("Midnight",     "#1E2A44"),
    ("Royal purple", "#472B57"),
    ("Plum",         "#632C51"),
    ("Charcoal",     "#33383D"),
    ("Stone",        "#5E5D55"),
    ("Bone",         "#7A6A55"),
    ("Ash",          "#4A4E52"),
]
AVATAR_HEXES = {hex_ for _, hex_ in AVATAR_PALETTE}

app = FastAPI()


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    # Every request is a tick of the retry clock -- the sign-in page and
    # /health included, since those are reached without a session and are
    # still somebody arriving. Not static files, which are a dozen per page
    # and say nothing about anyone being here, and not the task endpoint,
    # which asks for the same work itself.
    if not path.startswith("/static") and path != "/tasks/summaries":
        sweep_due_summaries()
    if path in PUBLIC_PATHS or path.startswith("/static"):
        return await call_next(request)
    if not request.session.get("owner_id"):
        return RedirectResponse(url="/", status_code=303)
    return await call_next(request)


app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SECRET_KEY", "dev-only-insecure-key"),
    max_age=60 * 60 * 8,
    same_site="lax",
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory="app/templates")


def static_url(path: str) -> str:
    try:
        stamp = int((STATIC_DIR / path).stat().st_mtime)
    except OSError:
        stamp = 0
    return f"/static/{path}?v={stamp}"


def ordinal(n):
    if n is None:
        return ""
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def portrait_url(username):
    """The manager's painted portrait, or None if they have not been painted.

    Theo is retired and has none, so this has to answer honestly rather than
    return a path to a 404. Built by scripts/make_portraits.py from the
    originals in headshots/; the file is named for the username the URL uses.
    """
    if not username:
        return None
    name = "portraits/%s.webp" % username.lower()
    return static_url(name) if (STATIC_DIR / name).exists() else None


templates.env.globals["static_url"] = static_url
templates.env.globals["portrait_url"] = portrait_url
templates.env.filters["league_field"] = league_field


def league_day(ts):
    """A timestamp as the league reads it: its own date, in its own zone.

    Printed straight, a deadline set for the last night of December comes out
    as the first of January, because the column is stored in UTC and eleven
    at night in Toronto is four in the morning in London. league_window has
    said so since the keeper windows; this is the same thing for one date.
    """
    if not ts:
        return ""
    d = ts.astimezone(LEAGUE_TZ)
    return "%s %d" % (d.strftime("%b"), d.day)


def league_hour(ts):
    """A timestamp as the league reads it: its own date and hour, its zone.

    league_day for a deadline people act on to the minute rather than to the
    day. The assembly rises at 11:59pm and "Sep 25" left a manager to guess
    whether that meant the start of the day or the end of it.

    %a and %b rather than %-d and %-I: the latter are glibc only and this
    runs on Windows in development, which has bitten twice.
    """
    if not ts:
        return ""
    d = ts.astimezone(LEAGUE_TZ)
    return "%s %s %d, %d:%02d%s" % (
        d.strftime("%a"), d.strftime("%b"), d.day,
        d.hour % 12 or 12, d.minute, "am" if d.hour < 12 else "pm")


def league_clock(ts):
    """Just the time of day, the league's own. "11:40am".

    league_hour for something happening within the hour: the date on "it
    goes again at Mon Sep 22, 11:40am" is three words saying today.
    """
    if not ts:
        return ""
    d = ts.astimezone(LEAGUE_TZ)
    return "%d:%02d%s" % (d.hour % 12 or 12, d.minute,
                          "am" if d.hour < 12 else "pm")


def day_month(d):
    """A plain date as the league reads it: "Sun 13 Sep".

    league_day does this for a timestamptz and converts into the league's zone
    on the way. These are dates and have no zone to convert -- a Sunday is the
    same Sunday everywhere -- so they get their own filter rather than a cast
    that would read like a timezone bug waiting to happen.

    d.day rather than %-d, which is glibc only and has bitten twice.
    """
    if not d:
        return ""
    return "%s %d %s" % (d.strftime("%a"), d.day, d.strftime("%b"))


templates.env.filters["league_day"] = league_day
templates.env.filters["league_hour"] = league_hour
templates.env.filters["league_clock"] = league_clock
templates.env.filters["day_month"] = day_month
def crest_when(row):
    """When a crest was won, and what earned it, on one line.

    Season, week and detail are each optional -- a career crest has no season,
    a season crest has no week, and some crests carry no number worth naming --
    so the parts are joined only where they exist rather than assembled into
    "None, week None".
    """
    parts = []
    if row.get("season_year"):
        parts.append(str(row["season_year"])
                     + (f" week {row['week']}" if row.get("week") else ""))
    if row.get("detail"):
        parts.append(row["detail"])
    return " · ".join(parts)


templates.env.globals["ordinal"] = ordinal
templates.env.globals["crest_when"] = crest_when


# --- records ----------------------------------------------------------
#
# One set of shapes for both pages. /history and /season/{year} ask the same
# questions of different slices, and when they each carried their own copy of
# the SQL the two drifted -- /history counting playoff games as league records
# while the season page had already stopped.
#
# {scope} is a literal written here, never anything a request supplies; the
# values still go through bound parameters.
RECORD_SQL = {
    "high": """
        select username, opponent_username, season_year, week, points_for
        from game_log where {scope} order by points_for desc limit {n}""",
    "low": """
        select username, opponent_username, season_year, week, points_for
        from game_log where {scope} order by points_for asc limit {n}""",
    "blowouts": """
        select username, opponent_username, season_year, week,
               points_for, points_against,
               points_for - points_against as margin
        from game_log where {scope} and result = 'W'
        order by margin desc limit {n}""",
    "nailbiters": """
        select username, opponent_username, season_year, week,
               points_for, points_against,
               points_for - points_against as margin
        from game_log where {scope} and result = 'W'
        order by margin asc limit {n}""",
    "shootouts": """
        select username, opponent_username, season_year, week,
               points_for + points_against as combined
        from game_log where {scope} and result = 'W'
        order by combined desc limit {n}""",
    # The losing half of nailbiters. Margin is written the way round that
    # makes it a positive number of points short.
    "heartbreaks": """
        select username, opponent_username, season_year, week,
               points_for, points_against,
               points_against - points_for as margin
        from game_log where {scope} and result = 'L'
        order by margin asc limit {n}""",
}

# Named in the same voice on both pages, so the same record is not called two
# things depending on where you read it.
RECORD_NAMES = {
    "high": "Mightiest weeks",
    "low": "Bleakest weeks",
    "blowouts": "Greatest routs",
    "nailbiters": "Narrowest escapes",
    "shootouts": "Bloodiest fields",
    "heartbreaks": "Cruellest defeats",
}

ALL_RECORDS = ("high", "low", "blowouts", "nailbiters", "shootouts")

# The championship side of the bracket, and nothing else. Consolation and the
# seventh, ninth and eleventh place games are played in the same weeks, but by
# teams already out of it; a record set there is not a playoff record.
# fifth_place belongs: it is the two beaten quarterfinalists, both qualifiers.
BRACKET_TYPES = ("quarterfinal", "semifinal", "championship",
                 "third_place", "fifth_place")
BRACKET_SCOPE = "game_type in (%s)" % ", ".join("'%s'" % g for g in BRACKET_TYPES)


def streaks(conn, owner_id, result, n=3):
    """The longest unbroken runs of one result, longest first.

    Walked in Python rather than solved in SQL: the gaps-and-islands query
    for this is harder to read than the loop, and there are 56 rows.

    A run does not cross a season boundary. Winning the last week of one year
    and the first of the next is two runs, not one -- there is a draft and a
    keeper deadline in between. Runs of one are dropped: "1 in a row" is not
    a streak, and Theo's third-longest win run is exactly that.
    """
    games = query(conn, """
        select season_year, week, result from game_log
        where owner_id = %s and game_type = 'regular'
        order by season_year, week
    """, (owner_id,))

    runs, live = [], None
    for g in games:
        if g["result"] != result:
            live = None
            continue
        if (live and live["season_year"] == g["season_year"]
                and live["last"] == g["week"] - 1):
            live["len"] += 1
            live["last"] = g["week"]
        else:
            live = {"season_year": g["season_year"], "first": g["week"],
                    "last": g["week"], "len": 1}
            runs.append(live)

    runs = [r for r in runs if r["len"] > 1]
    runs.sort(key=lambda r: (-r["len"], -r["season_year"], -r["first"]))
    return runs[:n]


def records_for(conn, keys, scope, params=(), n=5):
    return {k: query(conn, RECORD_SQL[k].format(scope=scope, n=n), params)
            for k in keys}


# --- crests of honour -----------------------------------------------------

# The order the case is read in, and what each group is called on the page.
CREST_GROUPS = (
    ("silverware", "Silverware"),
    ("scoring", "Over a season"),
    ("weekly", "Week by week"),
    ("keepers", "Keepers"),
    ("transactions", "The market"),
    ("rivalry", "Rivalry"),
    ("honours", "Honours"),
)


def week_slots(conn):
    """Every week the league has played, in order.

    Spells are built against this rather than against week numbers, so a
    title held in the last week of one season and the first of the next is
    one spell, and a week where nobody qualified breaks one.

    Playoff weeks count. Bane of Their Rival counts every meeting there has
    been, and some of those are playoff games.
    """
    return [(r["season_year"], r["week"]) for r in query(conn, """
        select distinct season_year, week from game_log
        order by season_year, week
    """)]


def spell_span(s):
    a, b = s["start"], s["end"]
    if (a["season_year"], a["week"]) == (b["season_year"], b["week"]):
        return "%d wk%d" % (a["season_year"], a["week"])
    if a["season_year"] == b["season_year"]:
        return "%d wk%d\u2013%d" % (a["season_year"], a["week"], b["week"])
    return "%d wk%d \u2013 %d wk%d" % (a["season_year"], a["week"],
                                       b["season_year"], b["week"])


def title_spells(rows, slots):
    """Weekly holder rows into unbroken spells, newest first.

    A title is recomputed after every week, so holding one for five weeks is
    five rows. Read as rows it says nothing; read as a spell it says Tom held
    the Captaincy in week nine of 2025, which is the thing worth knowing.

    Ties share a week, so two managers can be in a spell at once; each gets
    their own, which is right -- they held it together.
    """
    index = {s: i for i, s in enumerate(slots)}
    # A manager's own page passes rows that carry no owner_id, because every
    # one of them is theirs. They group as one owner, which is the truth.
    by_owner = {}
    for r in rows:
        if (r["season_year"], r["week"]) in index:
            by_owner.setdefault(r.get("owner_id"), []).append(r)

    spells = []
    for oid, mine in by_owner.items():
        mine.sort(key=lambda r: index[(r["season_year"], r["week"])])
        run = None
        for r in mine:
            i = index[(r["season_year"], r["week"])]
            if run is not None and i == run["at"] + 1:
                run["at"], run["end"], run["weeks"] = i, r, run["weeks"] + 1
            else:
                run = {"owner_id": oid, "username": r.get("username"),
                       "start": r, "end": r, "weeks": 1, "at": i}
                spells.append(run)
    for s in spells:
        s["span"] = spell_span(s)
        s["detail"] = s["end"]["detail"]
    spells.sort(key=lambda s: s["at"], reverse=True)
    return spells


def crest_case(catalogue, mine, slots=()):
    """A manager's case: what they hold, what they used to, what they won.

    Only what they have won. An unwon crest is a fact about the catalogue
    rather than about this manager, and twenty greyed-out names crowded out
    the eight that meant something.

    `mine` arrives newest first, so instances[0] is the most recent -- the one
    worth showing before the rest are expanded.

    Held rows come in two kinds. The one with no season is who holds the title
    now; the rest are end-of-season snapshots, written so a season page can
    ring its sigils with that year's titles. A manager with snapshots and no
    live row held the title once and lost it, which is worth saying: these
    change hands, and a page that only ever showed the current holder made
    every past one disappear.
    """
    won = {}
    for r in mine:
        won.setdefault(r["crest_id"], []).append(r)

    held, past, groups = [], [], []
    for category, label in CREST_GROUPS:
        row = []
        for c in catalogue:
            if c["category"] != category or c["crest_id"] not in won:
                continue
            got = won[c["crest_id"]]
            if c["standing"] == "held":
                # A title is three kinds of row. The one with no season says
                # who holds it now; the week rows are every week anyone held
                # it, which become spells; the season closes are what the
                # season pages ring their sigils from and are not shown here,
                # because a spell says everything they do and more.
                live = [r for r in got if r["season_year"] is None]
                spells = title_spells(
                    [r for r in got if r["week"] is not None], slots)
                if not live and not spells:
                    continue
                shown = live or [spells[0]["end"]]
                entry = dict(c, count=1, instances=shown, latest=shown[0],
                             spells=spells)
                (held if live else past).append(entry)
                continue
            row.append(dict(c, count=len(got), instances=got, latest=got[0]))
        if row:
            groups.append({"label": label, "crests": row})
    held.sort(key=lambda c: c["sort_order"])
    past.sort(key=lambda c: c["sort_order"])
    return held, past, groups


def title_lineage(rows):
    """One entry per held crest: who holds it now, and who held it at the
    close of each season.

    Held rows arrive in two kinds -- no season for the current holder, a year
    for each season's close -- so this is the same split crest_case() makes,
    turned on its side. That page asks what one manager holds; this one asks
    who has held each title, which is the question a history page is for.
    """
    out = {}
    for r in rows:
        t = out.setdefault(r["crest_id"], {
            "code": r["code"], "name": r["name"],
            "description": r["description"], "colour": r["colour"],
            "sort_order": r["sort_order"], "now": None, "by_year": {}})
        if r["season_year"] is None:
            t["now"] = r
        else:
            t["by_year"][r["season_year"]] = r
    return sorted(out.values(), key=lambda t: t["sort_order"])


def rings_from(titles):
    """One ring per manager, from crest rows already in sort order.

    setdefault keeps the same one the live ring would -- lowest sort_order
    first, and the page lists the rest. An empty result is meaningful: a
    season still being played has no snapshot to dress itself in, and the
    caller leaves the rings unset so today's are used.
    """
    rings = {}
    for c in titles:
        rings.setdefault(c["owner_id"], {"code": c["code"], "name": c["name"],
                                         "colour": c["colour"]})
    return rings


def season_rings(conn, year):
    """What each manager wore when that season closed."""
    return rings_from(query(conn, """
        select c.code, c.name, c.colour, o.owner_id
        from owner_crests oc
        join crests c on c.crest_id = oc.crest_id
        join owners o on o.owner_id = oc.owner_id
        where oc.season_year = %s and oc.week is null and c.standing = 'held'
        order by c.sort_order
    """, (year,)))


def season_roll(rows):
    """A season's honour roll: the titles it closed holding, then what it
    handed out.

    The mirror of crest_case(). That groups one manager's crests and needs no
    name on them; this groups one season's and needs a name on every one. The
    same grid renders both, so the shape has to match: a list of held crests
    in sort order, then earned ones grouped by category.

    Weekly crests are excluded by the caller. Sixty-odd of them would bury
    the twelve that settle a season, and they belong beside the week that
    produced them.
    """
    held = sorted((r for r in rows if r["standing"] == "held"),
                  key=lambda r: r["sort_order"])
    groups = []
    for category, label in CREST_GROUPS:
        won = [r for r in rows
               if r["standing"] == "earned" and r["category"] == category]
        if won:
            groups.append({"label": label, "crests": won})
    return held, groups


# Opening a connection to Neon costs about two and a half seconds from cold
# and far worse when several are asked for back to back -- seventeen seconds
# was measured opening them one after another. Running the queries costs tens
# of milliseconds: the page with the most work on the site spends 69ms on its
# largest query and 47ms on a trivial one. Every page took three seconds, and
# all but a few hundred milliseconds of that was dialling the database.
#
# So the connections are kept rather than made. Four is plenty for twelve
# people on one instance, and Neon counts them.
_pool = None
_pool_lock = threading.Lock()


def _db_pool():
    """Built on first use, not at import.

    Render's free tier cold-starts, and a pool that blocks startup would turn
    every wake into a failed boot rather than one slow request. The first
    request after a wake pays for the first connection, which is what it paid
    for every request before this.
    """
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                pool = ConnectionPool(
                    os.environ["DATABASE_URL"],
                    kwargs={"row_factory": dict_row},
                    min_size=1,
                    max_size=4,
                    # Neon drops idle connections and the instance itself
                    # sleeps, so a connection handed out after a quiet spell
                    # may be dead. check tests it first and replaces it,
                    # which is the difference between a slow page and a 500.
                    check=ConnectionPool.check_connection,
                    max_idle=120,
                    open=False,
                )
                pool.open()
                _pool = pool
    return _pool


def get_db():
    """A connection from the pool, returned to it on the way out.

    Same shape as the psycopg.connect() this replaces: used as a context
    manager it commits on a clean exit and rolls back on an exception. The
    only difference is that it goes back to the pool instead of being closed,
    so all fifty-odd callers are unchanged.
    """
    return _db_pool().connection()


@app.on_event("shutdown")
def _close_pool():
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def query(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params or ())
        return cur.fetchall()


_owner_cache = {"at": 0.0, "rows": []}
_season_cache = {"at": 0.0, "rows": []}
_avatar_cache = {"at": 0.0, "map": {}}


def nav_owners():
    now = time.time()
    if now - _owner_cache["at"] > 300:
        try:
            with get_db() as conn:
                _owner_cache["rows"] = query(conn, """
                    select username from owner_all_time_stats
                    where seasons_played > 0 order by username
                """)
                _owner_cache["at"] = now
        except Exception:
            pass
    return _owner_cache["rows"]


def nav_seasons():
    now = time.time()
    if now - _season_cache["at"] > 300:
        try:
            with get_db() as conn:
                _season_cache["rows"] = query(conn, """
                    select season_year from seasons order by season_year desc
                """)
                _season_cache["at"] = now
        except Exception:
            pass
    return _season_cache["rows"]


def nav_unvoted(owner_id):
    """What the badge counts: assemblies sitting that want this manager's
    attention.

    Not only "never voted". An honour that has grown since they voted, or one
    whose candidate has since left the ballot, is worth another look -- and a
    vote you can only find by thinking to look is a vote that gets eight
    replies.
    """
    if not owner_id:
        return 0
    try:
        with get_db() as conn:
            polls = query(conn, """
                select * from crest_polls
                where closed_at is null and closes_at > now() and opens_at <= now()
            """)
            n = 0
            for poll in polls:
                rows, _ = ballot_state(conn, poll, owner_id)
                if any(r["count"] and (not r["chosen"] or r["grown"] or r["lapsed"])
                       for r in rows):
                    n += 1
            # And motions this manager may vote on and has not. One number
            # covering both kinds of business, because two badges beside one
            # nav heading can disagree and then neither is believed.
            n += sum(1 for row in sitting_motions(conn, owner_id)
                     if row["elector"] and not row["mine"])
            return n
    except Exception:
        return 0


def nav_drafts():
    """What the admin badge counts: summaries written and not yet published.

    A draft is a thing in mid-decision -- somebody has to read it and either
    put it in front of the league or throw it away -- and the only place that
    showed was the summaries page, which you had to think to visit. A week's
    account is written minutes after the scores go in and is worth reading
    that evening; one sitting unread for a fortnight is what this is against.

    Every season rather than the current one, because a draft left behind in
    a year that has finished is exactly the kind nobody goes looking for.

    Quiet about its own failures, like nav_unvoted: a count that cannot be
    had is not a reason for the page around it to fall over.
    """
    try:
        with get_db() as conn:
            return query(conn, """
                select count(*) as n from summaries where published_at is null
            """)[0]["n"]
    except Exception:
        return 0


templates.env.globals["nav_owners"] = nav_owners
templates.env.globals["nav_seasons"] = nav_seasons
templates.env.globals["nav_unvoted"] = nav_unvoted
templates.env.globals["nav_drafts"] = nav_drafts


def initials_for(username, last_name=None, override=None):
    """Override, else first + last initial, else the first two letters.

    last_name is null for everyone today, so most owners land on the last
    rung. Filling one in promotes that owner to real initials with no code
    change -- which is the whole reason the column exists.
    """
    if override and override.strip():
        return override.strip().upper()[:2]
    first = (username or "").strip()
    last = (last_name or "").strip()
    if first and last:
        return (first[0] + last[0]).upper()
    return first.upper()[:2]


def owner_avatars():
    """owner_id and lowercased username both key the same avatar entry.

    Almost every query on this site selects a username and nothing else --
    the head-to-head grid is keyed on username strings, and the stats views
    are fixed column lists. Looking colours up here at render time means no
    existing query or view has to change to carry the new columns.
    """
    now = time.time()
    if now - _avatar_cache["at"] > 300:
        try:
            with get_db() as conn:
                rows = query(conn, """
                    select owner_id, username, last_name,
                           avatar_bg, avatar_initials
                    from owners
                """)
                # The held crest each manager wears on their sigil. One
                # apiece: whoever holds two wears the lower sort_order, and
                # their page lists both. Looked up here rather than in every
                # query because a sigil is drawn from a username as often as
                # from an owner_id.
                #
                # season_year is null is the live holder. The rows that carry
                # a season are who held it when that season closed, and the
                # season page reaches for those instead.
                rings = {}
                for r in query(conn, """
                    select distinct on (oc.owner_id)
                           oc.owner_id, c.code, c.name, c.colour
                    from owner_crests oc
                    join crests c on c.crest_id = oc.crest_id
                    where c.standing = 'held' and oc.season_year is null
                    order by oc.owner_id, c.sort_order
                """):
                    rings[r["owner_id"]] = {"code": r["code"], "name": r["name"],
                                            "colour": r["colour"]}
            found = {}
            for r in rows:
                entry = {
                    "name": r["username"],
                    "bg": r["avatar_bg"],
                    "initials": initials_for(
                        r["username"], r["last_name"], r["avatar_initials"]),
                    "owner_id": r["owner_id"],
                    "ring": rings.get(r["owner_id"]),
                }
                found[r["owner_id"]] = entry
                found[r["username"].lower()] = entry
            _avatar_cache["map"] = found
            _avatar_cache["at"] = now
        except Exception:
            pass
    return _avatar_cache["map"]


def bust_owner_caches():
    """Anything that changes a username or an avatar invalidates both.

    The nav list and the avatar registry are keyed on usernames, so a
    rename has to clear them or the old name lingers for five minutes.
    """
    _avatar_cache["at"] = 0.0
    _owner_cache["at"] = 0.0


# Rings for one render, when the page is about a season rather than about
# now. A ContextVar rather than a template variable because av() is an
# environment global: macros.html is imported without context, so a macro
# inside it cannot see the calling template's variables, and threading a
# parameter through bracketdraw, recordlist, seedmark and the standings table
# would put the same argument in a dozen places for one page's sake.
#
# Set for the length of the render and reset after. Sync route handlers run
# in their own context, so one request's rings cannot leak into another's.
_page_rings = contextvars.ContextVar("page_rings", default=None)


def av(who, live=False):
    """Resolve a username, an owner_id or an owner row to avatar fields.

    Rows carrying someone else's name in a second column -- an opponent, a
    rival -- must pass that column explicitly rather than the whole row.

    `live` opts a sigil out of any season override. The nav bar's own chip
    uses it: that one is about who is signed in now, and it should not put
    2023's crown on your head because you happen to be reading 2023.
    """
    if isinstance(who, dict):
        who = who.get("owner_id") or who.get("username")
    key = who if isinstance(who, int) else (who or "").strip().lower()
    entry = owner_avatars().get(key)
    if not entry:
        label = "" if isinstance(who, int) else str(who or "")
        return {"name": label, "bg": "#33383D", "initials": initials_for(label),
                "owner_id": None, "ring": None}
    rings = None if live else _page_rings.get()
    if rings is None:
        return entry
    # A copy: the entry is the cached one, shared by every request.
    return dict(entry, ring=rings.get(entry["owner_id"]))


templates.env.globals["av"] = av


@app.get("/", response_class=HTMLResponse)
def home(request: Request, error: int = 0):
    if request.session.get("owner_id"):
        return RedirectResponse(url="/current", status_code=303)
    # Counted, not typed. "Four seasons" was hardcoded and went stale the
    # moment 2026 was entered.
    try:
        with get_db() as conn:
            tally = query(conn, """
                select
                  (select count(*) from season_results
                    where champion is not null)               as seasons,
                  (select count(*) from matchups
                    where team_a_points is not null)          as games
            """)[0]
    except Exception:
        tally = None
    return templates.TemplateResponse(
        request=request, name="index.html",
        context={"error": error, "tally": tally})


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    email = (form.get("email") or "").strip()
    with get_db() as conn:
        rows = query(conn, """
            select owner_id, username, is_admin from owners
            where email is not null and lower(email) = lower(%s)
        """, (email,))
    if not rows:
        return RedirectResponse(url="/?error=1", status_code=303)
    request.session["owner_id"] = rows[0]["owner_id"]
    request.session["username"] = rows[0]["username"]
    request.session["is_admin"] = rows[0]["is_admin"]
    return RedirectResponse(url="/current", status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/", status_code=303)


@app.get("/history", response_class=HTMLResponse)
def history(request: Request):
    with get_db() as conn:
        seasons = query(conn, """
            select * from season_results where champion is not null
            order by season_year desc
        """)
        # Every held crest, current holder and every season's close, in one
        # read. Ordered so title_lineage() gets them crest by crest with the
        # live row first.
        title_rows = query(conn, """
            select c.crest_id, c.code, c.name, c.description, c.colour,
                   c.sort_order, oc.season_year, oc.detail,
                   o.owner_id, o.username
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where c.standing = 'held' and oc.week is null
            order by c.sort_order, oc.season_year desc nulls first
        """)
        standings = query(conn, """
            select * from owner_all_time_stats where seasons_played > 0
            order by win_pct desc, points_for desc
        """)
        h2h_rows = query(conn, "select * from owner_head_to_head")
        projections = query(conn, """
            select * from owner_projection_stats order by avg_vs_projection desc
        """)
        # Split, not merged. A 14-game regular season where every manager
        # plays is one thing; a playoff week where half the league is idle is
        # another, and a single list quietly let the second set the first's
        # records -- the all-time highest week was a semifinal.
        regular = records_for(conn, ALL_RECORDS, "game_type = 'regular'")
        postseason = records_for(conn, ALL_RECORDS, BRACKET_SCOPE)
    order = [s["username"] for s in standings]
    grid = {(r["username"], r["opponent_username"]): r for r in h2h_rows}
    return templates.TemplateResponse(
        request=request, name="history.html",
        context={"seasons": seasons, "standings": standings, "order": order,
                 "grid": grid, "projections": projections,
                 "titles": title_lineage(title_rows),
                 "title_years": [s["season_year"] for s in seasons],
                 "regular": regular, "postseason": postseason,
                 "record_names": RECORD_NAMES, "record_keys": ALL_RECORDS})


@app.get("/crests", response_class=HTMLResponse)
def crests(request: Request):
    """The whole catalogue, won or not.

    Every other page shows crests that have been earned. This one answers the
    question those pages cannot: what is there to win, and has anyone ever
    managed it. Three of them have never been awarded, which is worth being
    able to see.
    """
    with get_db() as conn:
        catalogue = query(conn, """
            select crest_id, code, name, description, category, standing,
                   colour, award_mode, sort_order
            from crests where active order by sort_order
        """)
        # Every award of every earned crest, newest first. Roughly three
        # hundred rows across the whole catalogue, which is one query and a
        # list per crest rather than a count and a shrug.
        awards = {}
        for r in query(conn, """
            select oc.crest_id, oc.season_year, oc.week, oc.detail,
                   o.owner_id, o.username
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where c.standing = 'earned'
            order by oc.season_year desc nulls last,
                     oc.week desc nulls last, o.username
        """):
            awards.setdefault(r["crest_id"], []).append(r)

        # A title has a holder now and a list of who held it when each season
        # closed -- the same rows the season pages ring their sigils from.
        # A title has a holder now, and a history of every week anyone held
        # it. The season closes are skipped here: a spell says what they say
        # and says the weeks in between as well.
        slots = week_slots(conn)
        spells = {}
        for r in query(conn, """
            select oc.crest_id, oc.season_year, oc.week, oc.detail,
                   o.owner_id, o.username
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where c.standing = 'held' and oc.week is not null
            order by oc.season_year, oc.week
        """):
            spells.setdefault(r["crest_id"], []).append(r)
        spells = {k: title_spells(v, slots) for k, v in spells.items()}

        holders, reigns = {}, {}
        for r in query(conn, """
            select oc.crest_id, oc.season_year, oc.detail,
                   o.owner_id, o.username
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where c.standing = 'held' and oc.week is null
            order by oc.season_year desc nulls first
        """):
            if r["season_year"] is None:
                holders[r["crest_id"]] = r
            else:
                reigns.setdefault(r["crest_id"], []).append(r)

    titles = []
    for c in catalogue:
        if c["standing"] != "held":
            continue
        holder = holders.get(c["crest_id"])
        mine = spells.get(c["crest_id"], [])
        seasons = reigns.get(c["crest_id"], [])
        # Newest first, so the leading run belongs to whoever holds it now.
        # Those are not previous holders, they are the current one's own
        # earlier seasons -- and listing them put "2025 David" directly under
        # "Held by David". Skip them, and a title nobody has ever taken from
        # its holder correctly has no list at all.
        i = 0
        while (holder and i < len(seasons)
               and seasons[i]["owner_id"] == holder["owner_id"]):
            i += 1
        titles.append(dict(c, holder=holder, previous=seasons[i:],
                           spells=mine))
    groups = []
    for category, label in CREST_GROUPS:
        rows = [dict(c, awards=awards.get(c["crest_id"], []),
                     owners=len({a["owner_id"]
                                 for a in awards.get(c["crest_id"], [])}))
                for c in catalogue
                if c["category"] == category and c["standing"] == "earned"]
        if rows:
            groups.append({"label": label, "crests": rows})
    return templates.TemplateResponse(
        request=request, name="crests.html",
        context={"titles": titles, "groups": groups,
                 "unwon": sum(1 for c in catalogue
                              if c["standing"] == "earned"
                              and c["crest_id"] not in awards)})


@app.get("/preview", response_class=HTMLResponse)
def preview(request: Request):
    """A public page to send to someone who has not signed in yet.

    The top of /history -- champions and the all-time table -- and nothing
    else: no nav, no section rail, no way further in. Public on purpose, so
    the link works before the recipient has a session.
    """
    with get_db() as conn:
        seasons = query(conn, """
            select * from season_results where champion is not null
            order by season_year desc
        """)
        standings = query(conn, """
            select * from owner_all_time_stats where seasons_played > 0
            order by win_pct desc, points_for desc
        """)
    return templates.TemplateResponse(
        request=request, name="preview.html",
        context={"seasons": seasons, "standings": standings, "bare": True})


@app.get("/team/{name}", response_class=HTMLResponse)
def team(request: Request, name: str):
    with get_db() as conn:
        rows = query(conn, """
            select o.*, ow.is_retired from owner_all_time_stats o
            join owners ow on ow.owner_id = o.owner_id
            where lower(o.username) = lower(%s)
        """, (name,))
        if not rows:
            raise HTTPException(status_code=404, detail="No such owner")
        owner = rows[0]
        oid = owner["owner_id"]
        seasons = query(conn, """
            select s.season_year, s.team_name, s.wins, s.losses, s.ties,
                   s.points_for, s.points_against, s.made_playoffs, s.final_rank,
                   case
                       when sr.champion_owner_id  = %s then 'Champion'
                       when sr.runner_up_owner_id = %s then 'Runner-up'
                       when sr.third_owner_id     = %s then 'Third'
                       when s.made_playoffs            then 'Playoffs'
                       else ''
                   end as finish
            from team_season_stats s
            left join season_results sr on sr.season_year = s.season_year
            where s.owner_id = %s and s.games_played > 0
            order by s.season_year desc
        """, (oid, oid, oid, oid))
        h2h = query(conn, """
            select * from owner_head_to_head where owner_id = %s
            order by wins - losses desc, opponent_username
        """, (oid,))
        # Split the way /history and a season page split theirs, through the
        # same shapes. Left merged, a manager's best week could be a playoff
        # game while the pages either side of this one had stopped counting
        # those.
        weeks_regular = records_for(conn, ("high", "low", "nailbiters",
                                           "heartbreaks"),
                                    "owner_id = %s and game_type = 'regular'",
                                    (oid,), 3)
        # Half the pool, capped at three, so the two lists cannot name the
        # same game twice. Chris has played two bracket games: a top three and
        # a bottom three of two games is the same pair printed backwards.
        bracket_games = query(conn, """
            select count(*) as n from game_log
            where owner_id = %s and """ + BRACKET_SCOPE, (oid,))[0]["n"]
        weeks_playoff = records_for(
            conn, ("high", "low", "nailbiters", "heartbreaks"),
            "owner_id = %s and " + BRACKET_SCOPE, (oid,),
            min(3, bracket_games // 2)) if bracket_games > 1 else None
        wins_streak = streaks(conn, oid, "W")
        losses_streak = streaks(conn, oid, "L")
        proj_rows = query(conn, """
            select * from owner_projection_stats where owner_id = %s
        """, (oid,))
        rivals = query(conn, """
            select r.season_year, ro.username as rival, ro.owner_id as rival_id,
                   r.score, r.source
            from rivalries r
            join owners ro on ro.owner_id = r.rival_owner_id
            where r.owner_id = %s order by r.season_year desc
        """, (oid,))
        keepers = query(conn, KEEPER_HISTORY_SQL + """
            where t.owner_id = %s
            order by ks.season_year desc, ks.cost_round
        """, (oid,))
        newest = _current_season(conn)
        crest_list = query(conn, """
            select crest_id, code, name, description, category, standing,
                   colour, sort_order
            from crests where active order by sort_order
        """)
        my_crests = query(conn, """
            select crest_id, season_year, week, detail from owner_crests
            where owner_id = %s
            order by season_year desc nulls first, week desc nulls first
        """, (oid,))
        # The keeper panel opens on the league's newest keeper season, so
        # every manager's page opens on the same year. Theo's last was 2023
        # and he has none since, so his falls back to his own newest rather
        # than opening on an empty panel.
        latest_keeper = query(conn, """
            select max(season_year) as y from keeper_selections
        """)[0]["y"]
        slots = week_slots(conn)
    held_crests, past_crests, crest_groups = crest_case(crest_list, my_crests, slots)

    keeper_groups = group_runs(keepers, "season_year")
    keeper_years = [g["key"] for g in keeper_groups]
    keeper_open = (latest_keeper if latest_keeper in keeper_years
                   else (keeper_years[0] if keeper_years else None))

    # Rivalries collapse into spells rather than a row per season. Twelve of
    # the thirteen managers have had the same rival every year -- the pairing
    # is solved from past meetings and comes out stable -- so a list by season
    # printed one name five times over. Only Curtis has two, Niall having
    # taken over when Theo retired.
    rival_spells = []
    for run in group_runs(rivals, "rival"):
        years = [r["season_year"] for r in run["rows"]]
        first, last = min(years), max(years)
        rival_spells.append({
            "rival": run["key"],
            "rival_id": run["rows"][0]["rival_id"],
            "span": str(first) if first == last else f"{first}–{last}",
            "last": last,
        })
    # "Current" only if the spell reaches the newest season. Theo's ran to
    # 2023 and he has not been in the league since; calling that current
    # would be a plain untruth on his page.
    rival_current = bool(rival_spells) and rival_spells[0]["last"] == newest

    return templates.TemplateResponse(
        request=request, name="team.html",
        context={"owner": owner, "seasons": seasons, "h2h": h2h,
                 "weeks_regular": weeks_regular, "weeks_playoff": weeks_playoff,
                 "wins_streak": wins_streak, "losses_streak": losses_streak,
                 "rival_spells": rival_spells,
                 "rival_current": rival_current,
                 "held_crests": held_crests, "past_crests": past_crests,
                 "crest_groups": crest_groups,
                 "keepers": keeper_groups, "keeper_open": keeper_open,
                 "projection": proj_rows[0] if proj_rows else None})


# --- the playoff field -------------------------------------------------
#
# Two byes, two more places on record, then the last two to the highest
# points for among everyone else. Checked against 2022-2025, where it
# reproduces each season's real bracket exactly -- including 2025, where Joey
# went in at 6-8 on points for and Borys stayed home at 7-7.
PLAYOFF_BYES = 2
PLAYOFF_ON_RECORD = 4
PLAYOFF_SPOTS = 6


def _record(t):
    """Wins, counting a tie as half. No season has produced one yet, so this
    has never mattered; it is here so that the first one does not silently
    rank a tied team below a team with the same number of wins."""
    return t["wins"] + 0.5 * (t["ties"] or 0)


def playoff_labels(standings, remaining):
    """Map team_id to a label for the standings table.

    `remaining` is regular season games still to play, per team_id.

    Once the regular season is over the field is settled, so the labels state
    the position outright. While it is running they say what is true now and
    what is already beyond reach, and the two are distinguished because
    "leading" and "cannot be caught" are different claims to make about
    someone's season.

    The clinch test uses wins alone and errs towards saying nothing: a berth
    is clinched when at most three others can still reach your win total, a
    bye when at most one can. Top four on record are always in, so being no
    worse than fourth is a berth whatever the points-for race does. Points
    for is deliberately left out of it -- bringing it in could only make the
    test claim more than it can prove.

    There is no "clinched wild card" for the same reason: wild cards are
    decided on points for, and a rival can always outscore you in the weeks
    left. It is only safe once the season is over, when it is also pointless.
    """
    played = sum(t["wins"] + t["losses"] + (t["ties"] or 0) for t in standings)
    if not played:
        return {}          # nothing to seed on, so no claims

    seeded = sorted(standings, key=lambda t: (-_record(t), -float(t["points_for"])))
    done = not any(remaining.get(t["team_id"], 0) for t in standings)

    # The last two places are the highest scorers among everyone left, which
    # is not the same as the next two on record and must not be taken from
    # the record order. 2025 is the case that proves it: Borys sat sixth at
    # 7-7 and Joey seventh at 6-8, and it was Joey who went, on points for.
    field = seeded[:PLAYOFF_ON_RECORD]
    wildcards = sorted(seeded[PLAYOFF_ON_RECORD:],
                       key=lambda t: -float(t["points_for"]))
    field += wildcards[:PLAYOFF_SPOTS - PLAYOFF_ON_RECORD]

    # mark: which glyph the standings table shows -- crown, shield, star.
    # firm: settled, nothing can undo it. A provisional mark is drawn as an
    # outline so the table does not present a lead as a guarantee.
    labels = {}
    for i, t in enumerate(field):
        mark = ("bye" if i < PLAYOFF_BYES
                else "berth" if i < PLAYOFF_ON_RECORD
                else "wild")

        if done:
            text = ("Bye" if mark == "bye"
                    else "Playoff team" if mark == "berth"
                    else "Wild card")
            labels[t["team_id"]] = {"text": text, "firm": True, "mark": mark}
            continue

        # Worst case for this team against the best case for everyone else.
        floor = _record(t)
        rivals = sum(1 for o in standings
                     if o["team_id"] != t["team_id"]
                     and _record(o) + remaining.get(o["team_id"], 0) >= floor)

        if mark == "bye":
            firm = rivals <= PLAYOFF_BYES - 1
            text = "Clinched bye" if firm else "On pace for bye"
        elif mark == "berth":
            firm = rivals <= PLAYOFF_ON_RECORD - 1
            text = "Clinched playoffs" if firm else "Playoff team"
        else:
            # Never firm: a wild card rests on points for, which the weeks
            # left can always overturn.
            firm, text = False, "Wild card"
        labels[t["team_id"]] = {"text": text, "firm": firm, "mark": mark}
    return labels


def seed_key(labels, standings):
    """The legend under the standings, built from the marks actually on the
    page. Generated rather than written out so it can never describe a state
    the table is not showing -- a finished season has no "on pace" row."""
    order = {"bye": 0, "berth": 1, "wild": 2}
    seen, key = set(), []
    for t in standings:
        seed = labels.get(t["team_id"])
        if not seed:
            continue
        ident = (seed["mark"], seed["firm"], seed["text"])
        if ident not in seen:
            seen.add(ident)
            key.append(seed)
    return sorted(key, key=lambda s: (order[s["mark"]], not s["firm"]))


def _victor(g):
    """Who won a played game, by owner name. None while it is unplayed, and
    None on an exact tie, which the data cannot resolve on its own."""
    a, b = g["points_a"], g["points_b"]
    if a is None or b is None or a == b:
        return None
    return g["owner_a"] if a > b else g["owner_b"]


def _draw(opening, middle, final, third, fifth, names):
    """Assemble one bracket from its three rounds.

    Both sides of the playoffs have the same shape: four opening rows, two of
    which carry a null opponent and are byes for the higher seeds; two games
    in the middle round; one to settle the side. Two more games decide the
    places below it.

    Nothing records which bye feeds which middle game, so it is worked out
    from who turns up: a middle game holds one bye team and one winner from
    the opening round. Before those are played there is nothing to read it
    from, and the halves pair in the order the rows arrive -- the two sides of
    a bracket are interchangeable until somebody plays.
    """
    byes = [g for g in opening if not g["team_b"]]
    duels = [g for g in opening if g["team_b"]]

    halves, spare_byes, spare_duels = [], list(byes), list(duels)
    for semi in middle:
        here = {semi["owner_a"], semi["owner_b"]}
        bye = next((b for b in spare_byes if b["owner_a"] in here), None)
        duel = next((d for d in spare_duels if _victor(d) in here), None)
        if bye:
            spare_byes.remove(bye)
        if duel:
            spare_duels.remove(duel)
        halves.append({"bye": bye, "duel": duel, "semi": semi})

    # Whatever the middle round could not account for -- because it has not
    # been played, or because a tie left no winner to trace.
    while spare_byes or spare_duels:
        halves.append({"bye": spare_byes.pop(0) if spare_byes else None,
                       "duel": spare_duels.pop(0) if spare_duels else None,
                       "semi": None})

    return {
        "halves": halves,
        "final": final,
        # Every round has a result. Nothing reaches the last game until the
        # rounds before it are played, so the one game answers for all three.
        "settled": bool(final and _victor(final)),
        "third": third,
        "fifth": fifth,
        "names": names,
    }


def _one(rows):
    return rows[0] if rows else None


def playoff_brackets(games):
    """Both sides of the playoffs, drawn from the week 15-17 rows.

    The championship side is named by game type throughout. The consolation
    side is not: its first two rounds are both `consolation` and are told
    apart by week, which is why it is picked out here rather than by a lookup.
    """
    rounds = {}
    for g in games:
        if g["game_type"] != "regular":
            rounds.setdefault(g["game_type"], []).append(g)

    out = {"championship": None, "consolation": None}

    if rounds.get("quarterfinal"):
        out["championship"] = _draw(
            rounds["quarterfinal"], rounds.get("semifinal", []),
            _one(rounds.get("championship", [])),
            _one(rounds.get("third_place", [])),
            _one(rounds.get("fifth_place", [])),
            ("Quarterfinals", "Semifinals", "Final",
             "Third place", "Fifth place"))

    cons = rounds.get("consolation", [])
    if cons:
        opening_week = min(g["week"] for g in cons)
        out["consolation"] = _draw(
            [g for g in cons if g["week"] == opening_week],
            [g for g in cons if g["week"] != opening_week],
            _one(rounds.get("seventh_place", [])),
            _one(rounds.get("ninth_place", [])),
            _one(rounds.get("eleventh_place", [])),
            ("First round", "Second round", "Seventh place",
             "Ninth place", "Eleventh place"))

    return out


@app.get("/current")
def current_season():
    with get_db() as conn:
        rows = query(conn, "select max(season_year) as y from seasons")
    return RedirectResponse(url=f"/season/{rows[0]['y']}", status_code=307)


# The rounds that lead to the trophy. The consolation side is a separate
# ladder: losing a quarterfinal ends your championship whatever you win
# afterwards, so those rows are not part of being "still alive".
CHAMP_ROUNDS = ("quarterfinal", "semifinal", "championship")

# What being top of the pile is worth, said as the crest it is heading for
# rather than as a position. The league knows its crests, and "leads the
# league" says nothing a reader cannot already see in the table below.
# Warden of the North is the best regular-season record, which is what the
# table is ordered on; Crowned is the championship game.
#
# "in waiting" and "in line for" rather than "on course for": the last is a
# modern sports idiom sitting beneath a heading that is not. Both of these are
# the language of succession, which is the same thing a league table is.
WARDEN_PACE = "Warden of the North in waiting"
CROWN_PACE = "first in line for Crowned"


def still_alive(games, week):
    """Managers who can still win the championship going into `week`.

    Read off the bracket rows rather than worked out from a seed. A bye is a
    row with no opponent, so the two managers who sit out week 15 are present
    and are not mistaken for eliminated -- which is the trap in reading this
    from the fixtures alone. Anyone beaten on the championship side in an
    earlier week is dropped even if a later row still names them; nothing in
    the schedule does that today, but the set should not depend on it.
    """
    seen, lost = set(), set()
    for g in games:
        if g["game_type"] not in CHAMP_ROUNDS:
            continue
        if g["week"] >= week:
            seen.add(g["owner_a"])
            if g["owner_b"]:
                seen.add(g["owner_b"])
        elif g["points_a"] is not None and g["points_b"] is not None:
            lost.add(g["owner_b"] if g["points_a"] > g["points_b"]
                     else g["owner_a"])
    return seen - lost


def standings_after(conn, year, week):
    """The league table as it stood at the end of a given week.

    The query is in app/standings.py: a weekly summary is written from the
    same table, and two copies of it would drift.
    """
    return query(conn, standings.TABLE_AFTER_WEEK, {"y": year, "w": week})


@app.get("/season/{year}", response_class=HTMLResponse)
def season(request: Request, year: int, week: str | None = None):
    """A season, shown a week at a time.

    The selector at the top is the page's main control, and what it chooses
    decides the whole shape rather than only which scores are on screen:

      season    the year as a whole -- the table, the honour roll, the
                records, the keepers. Where a finished season opens.
      preview   the first week. Keeps the season preview above it forever,
                because the preview is about that week whether or not it has
                since been played.
      regular   any other week before the playoffs.
      playoffs  a week with bracket rows in it. No league table: by then the
                table has stopped deciding anything.

    Each of the three week states leads with a face and prose -- the read of
    the week just gone, beside whoever the week belongs to.
    """
    with get_db() as conn:
        head = query(conn, """
            select s.*, sr.champion, sr.champion_team, sr.runner_up,
                   sr.runner_up_team, sr.third_place, sr.regular_season_leader
            from seasons s
            left join season_results sr on sr.season_year = s.season_year
            where s.season_year = %s
        """, (year,))
        if not head:
            raise HTTPException(status_code=404, detail="No such season")
        standings = query(conn, """
            select * from team_season_stats where season_year = %s
            order by final_rank nulls last,
                     wins + 0.5 * coalesce(ties, 0) desc, points_for desc
        """, (year,))
        # Scheduled regular season games per team, so the clinch test knows
        # how many are left. Counted from matchups rather than assuming 14,
        # so a half-built schedule does not make everyone look eliminated.
        scheduled = {r["team_id"]: r["games"] for r in query(conn, """
            select t.team_id,
                   count(m.matchup_id) filter (where m.game_type = 'regular')
                     as games
            from teams t
            left join matchups m
              on m.season_year = t.season_year
             and (m.team_a_id = t.team_id or m.team_b_id = t.team_id)
            where t.season_year = %s
            group by t.team_id
        """, (year,))}
        remaining = {r["team_id"]: scheduled.get(r["team_id"], 0)
                                   - (r["wins"] + r["losses"]
                                      + (r["ties"] or 0))
                     for r in standings}
        games = query(conn, """
            select m.week, m.game_type,
                   ta.team_name as team_a, oa.username as owner_a,
                   m.team_a_points as points_a, m.team_a_projected as proj_a,
                   tb.team_name as team_b, ob.username as owner_b,
                   m.team_b_points as points_b, m.team_b_projected as proj_b
            from matchups m
            join teams  ta on ta.team_id  = m.team_a_id
            join owners oa on oa.owner_id = ta.owner_id
            left join teams  tb on tb.team_id  = m.team_b_id
            left join owners ob on ob.owner_id = tb.owner_id
            where m.season_year = %s
            order by m.week, m.game_type, m.matchup_id
        """, (year,))
        # Regular season only, and game_type rather than week <= 14 so the
        # filter states what it means and survives a season of another
        # length. /history reports the playoff records separately; here a
        # single season's playoff sample is a handful of games, so the page
        # shows the 14-game field where everyone plays.
        records = records_for(conn, ("high", "blowouts", "nailbiters"),
                              "season_year = %s and game_type = 'regular'",
                              (year,), 3)
        # A season with no scores yet has nothing to rank, and an empty
        # Records section would still claim a spot in the section nav.
        if not records["high"]:
            records = None
        # Rivalry pairings, so a week can be recognised rather than declared.
        # Written both ways round in the table, so this set already holds
        # both orientations and the matchup can be looked up as it comes.
        rival_pairs = {(r["a"], r["b"]) for r in query(conn, """
            select oa.username as a, ob.username as b
            from rivalries r
            join owners oa on oa.owner_id = r.owner_id
            join owners ob on ob.owner_id = r.rival_owner_id
            where r.season_year = %s
        """, (year,))}
        # The season's crests, and who took them. Held rows carrying this
        # season are who held each title when it closed, which is not who
        # holds it now -- see migration 038. Weekly crests are left out here
        # and drawn beside their own week instead.
        crest_rows = query(conn, """
            select c.code, c.name, c.description, c.category, c.standing,
                   c.colour, c.sort_order, oc.detail,
                   o.owner_id, o.username
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %s and oc.week is null
            order by c.sort_order, o.username
        """, (year,))
        # The other half of the same table: crests settled by one week's
        # scores. They go under that week's results rather than into the
        # honour roll, where sixty-odd of them would bury the twelve that
        # settle a season and none would be next to the score that won it.
        week_crests = {}
        for r in query(conn, """
            select c.code, c.category, c.name, c.description, oc.week,
                   oc.detail, o.owner_id, o.username
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %s and oc.week is not null
              and c.standing = 'earned'
            order by oc.week, c.sort_order, o.username
        """, (year,)):
            week_crests.setdefault(r["week"], []).append(r)
        keepers = query(conn, KEEPER_HISTORY_SQL + """
            where ks.season_year = %s
            order by o.username, ks.cost_round
        """, (year,))

        # The prose, where any has been written. Newest per target wins: the
        # table is appended to rather than updated, so a regenerated summary
        # is a new row and the one it replaced stays as the record of what
        # was there. distinct on is why the index carries generated_at desc.
        week_summaries = {r["week"]: r["body"] for r in query(conn, """
            select distinct on (week) week, body
            from summaries
            where season_year = %s and kind = 'week'
              and published_at is not null
            order by week, published_at desc
        """, (year,))}
        # The recap, and only the recap. The year as a whole once took
        # whichever of the preview or the recap was published later, which
        # put a finished season's own preview in the place its recap goes --
        # a page that reads as though nobody ever wrote the recap. The
        # preview is about the year ahead and belongs to week 1, where the
        # preview state fetches it for itself.
        rows = query(conn, """
            select body from summaries
            where season_year = %s and kind = 'season'
              and published_at is not null
            order by published_at desc limit 1
        """, (year,))
        season_summary = rows[0] if rows else None

        weeks = []
        for g in games:
            if not weeks or weeks[-1]["week"] != g["week"]:
                weeks.append({"week": g["week"], "games": [],
                              "played": False, "done": True})
            g["rival"] = (g["owner_a"], g["owner_b"]) in rival_pairs
            weeks[-1]["games"].append(g)
            # Two different facts. `played` is whether the week has any
            # result at all, `done` whether every game in it does. A week
            # with one score in has been started and not finished, and which
            # week the page opens on turns on the difference.
            if g["points_a"] is not None:
                weeks[-1]["played"] = True
            # A bye is not waited on: there is no result to come, and the
            # team's own score is theirs to record or not. Requiring it here
            # left a playoff week permanently unfinished and the page stuck
            # on it. See week_is_complete, which had the same fault.
            elif g["team_b"] is not None:
                weeks[-1]["done"] = False

        # Rivalry week is the week where every game is a rival meeting, which
        # is read off the fixtures rather than pinned to a number. The
        # schedule generator puts it in week 10, but a week that merely
        # happens to be numbered 10 is not rivalry week: the pre-2026
        # schedules came from Yahoo and know nothing about rivalries. Across
        # all five seasons this is true of exactly one week -- 2026's tenth --
        # and of no other. A lone rival meeting elsewhere, of which there are
        # several, does not qualify.
        for w in weeks:
            w["rivalry"] = len(w["games"]) > 1 and all(g["rival"] for g in w["games"])

        # Which weeks are playoff weeks comes from the rows, not from 15-17:
        # a season whose bracket has not been drawn yet has none, and its
        # last week is an ordinary one.
        numbers = [w["week"] for w in weeks]
        playoff_weeks = {g["week"] for g in games if g["game_type"] != "regular"}
        played = [w["week"] for w in weeks if w["played"]]
        finished = bool(head[0]["champion"])

        # What the selector is pointing at. `week=season` is the year as a
        # whole; anything unrecognised falls back to the default rather than
        # answering 404, because a stale link should still land somewhere.
        # The week the season is up to: the first with a game still to play.
        # Worked out before the branch because two things want it -- which
        # week to open on, and whether the week being looked at is the
        # current one.
        ahead = [w["week"] for w in weeks if not w["done"]]

        want = (week or "").strip().lower()
        if want.isdigit() and int(want) in numbers:
            shown = int(want)
        elif want == "season" or finished or not numbers:
            # A finished season opens on itself: the last week of the year is
            # the week just gone, and the year is the more interesting read.
            shown = None
        else:
            # Mid-season, open on the week being played. Week one's scores go
            # in and the year has moved on to week two -- its fixtures, and
            # the table the first week left behind -- which is what somebody
            # opening the season page in October wants to see. It used to
            # open on the week just finished, which on a season one week old
            # meant week one, and week one is the slot that keeps the season
            # preview pinned above it: entering the first scores of the year
            # appeared to change nothing at all.
            #
            # Every game scored, not any: a week with one result in is still
            # the week being played, and stepping past it would land on
            # fixtures nobody has reached.
            shown = ahead[0] if ahead else (played[-1] if played else numbers[0])

        if shown is None:
            state = "season"
        elif shown in playoff_weeks:
            state = "playoffs"
        elif shown == numbers[0]:
            state = "preview"
        else:
            state = "regular"

        this_week = next((w for w in weeks if w["week"] == shown), None)

        # The league table under a week is that week's table, not the
        # season's: on a finished year the season-wide one would show the
        # final order underneath week three. Seed marks go with it -- they
        # describe a race that is still being run, and are computed from the
        # season-wide table, so they belong only to the year as a whole.
        #
        # `counted` is the week the table is as of, which is not the week on
        # screen: the page opens on the week being played and that week has
        # no results in it, so naming it would put a "Standings after week 2"
        # heading over the week one table. The last week with anything in it
        # is the answer, and before the first ball is kicked there is none.
        counted = None
        if state in ("preview", "regular"):
            standings = standings_after(conn, year, shown)
            counted = max((w for w in played if w <= shown), default=None)
            # Seed marks on every week, read as of that week: who was in a
            # playoff place on the results to then, with the games still to
            # come counted from then as well.
            #
            # They used to appear only on the current week of a running
            # season, because `remaining` is season-wide -- under week three
            # it would have said nobody had anything left to play and
            # presented the final six as settled. Derived per week instead,
            # that objection goes: week three of 2022 reads as eleven games
            # left and every mark provisional, which is what it was. The old
            # rule also meant the labels vanished from the whole regular
            # season the moment week fifteen became the current week, which
            # is what sent me looking.
            week_left = {t["team_id"]: scheduled.get(t["team_id"], 0)
                                       - (t["wins"] + t["losses"]
                                          + (t["ties"] or 0))
                         for t in standings}
            seeds = playoff_labels(standings, week_left)
        else:
            seeds = playoff_labels(standings, remaining)

        def champion_of(y):
            """The champion of a season, and the title they wore at its close.

            The held-title snapshot for a season is taken after it ends, so
            the champion of y is already wearing Protector of the Realm in
            y's own rows -- which is why the caption can read as a title
            rather than as "champion of y". Lowest sort_order wins, the same
            rule the sigil rings use, so a face and the ring beside it can
            never name two different titles.
            """
            rows = query(conn, """
                select s.username, s.team_name, t.name as title
                from team_season_stats s
                left join lateral (
                    select c.name, c.sort_order
                    from owner_crests oc
                    join crests c on c.crest_id = oc.crest_id
                    where oc.owner_id = s.owner_id
                      and oc.season_year = s.season_year
                      and oc.week is null and c.standing = 'held'
                    order by c.sort_order limit 1
                ) t on true
                where s.season_year = %s and s.final_rank = 1
            """, (y,))
            return rows[0] if rows else None

        # The banner: a face, and the season's or the week's prose beside it.
        #
        # The section is drawn whether or not anything has been written yet.
        # A page whose shape depends on whether a summary exists is a page the
        # league has to learn twice, and the place the writing goes should be
        # visible before there is any writing in it. Standing in for the prose
        # is a line saying what will appear there and when.
        #
        # Who is pictured follows the prose. A preview belongs to a season
        # that has not started, so the face is last year's champion -- the one
        # with something to defend. A recap belongs to a season that has
        # finished, so it is this year's. A week belongs to whoever is winning
        # the thing that week is part of: the league table during the regular
        # season, the bracket once the bracket is what matters.
        #
        # Week N carries week N-1's read, because a week's summary is written
        # from its scores and cannot exist until the week is over. That leaves
        # the first week with no week to look back on, which is exactly what
        # the season preview is for.
        def leader(rows):
            """Top of a table, or nobody if nobody has played yet.

            Ordered by a record everyone shares at 0-0, the first row is
            whichever team the sort happened to leave there. That is not a
            leader, and it would put a face on the page that has earned
            nothing.
            """
            if not rows:
                return None
            top = rows[0]
            games_played = top["wins"] + top["losses"] + (top["ties"] or 0)
            return top if games_played else None

        if state == "season":
            # The face is whoever is on top of the thing this page is about:
            # the champion once there is one, the table while there is not,
            # and the defending champion before a ball has been thrown.
            if finished:
                who = champion_of(year)
                aside = who["title"] if who else None
            elif played:
                who, aside = leader(standings), WARDEN_PACE
            else:
                who = champion_of(year - 1)
                aside = who["title"] if who else None
            banner = {
                # The annalistic form -- thus begins, thus passed, thus
                # ended -- which is how a chronicle marks its divisions. The
                # first attempt at this used "at the close" and "the year
                # ahead": short noun phrases, correct English, and period
                # neutral. The site's own flavoured headings lean archaic
                # (Mightiest weeks, Cruellest defeats, Longest winter) and
                # these did not.
                # A year still being played has not ended, and saying it has
                # on every in-progress season page is a small lie the heading
                # tells before the prose gets a word in.
                "title": "Thus ended the year" if finished else
                         "Thus stands the year",
                "body": season_summary["body"] if season_summary else None,
                # A finished season says the account is missing; one still
                # being played says when it arrives. "Once the last game is
                # played" would be a lie on every season that ended years ago.
                "waiting": "Nothing has yet been set down of the year."
                           if finished else
                           "The year is not yet ended, and so not yet told.",
                "username": who["username"] if who else None,
                "aside": aside if who else None,
            }
        elif state == "preview":
            rows = query(conn, """
                select body from summaries
                where season_year = %s and kind = 'preview'
                  and published_at is not null
                order by published_at desc limit 1
            """, (year,))
            who = champion_of(year - 1)
            banner = {
                "title": "Thus begins the year",
                "aside": who["title"] if who else None,
                "body": rows[0]["body"] if rows else None,
                "waiting": "Nothing has yet been set down of the year to come.",
                "username": who["username"] if who else None,
            }
        else:
            if state == "regular":
                # First in the table drawn underneath, so the face and the
                # rows below it agree with each other.
                who, aside = leader(standings), WARDEN_PACE
            else:
                # The best regular-season finisher of those still in it. The
                # regular table is the seeding, so it is read at the last week
                # before the bracket rather than from the season as a whole.
                last_regular = max((n for n in numbers if n not in playoff_weeks),
                                   default=None)
                alive = still_alive(games, shown)
                who, aside = None, CROWN_PACE
                if last_regular and alive:
                    who = next((r for r in standings_after(conn, year, last_regular)
                                if r["username"] in alive), None)
            banner = {
                "title": "Thus passed week %d" % (shown - 1),
                "body": week_summaries.get(shown - 1),
                "waiting": "Nothing has yet been set down of week %d."
                           % (shown - 1),
                "username": who["username"] if who else None,
                "aside": aside if who else None,
            }

        brackets = playoff_brackets(games)
        titles, crest_groups = season_roll(crest_rows)

    # Every sigil on the page wears the title its manager held when this
    # season closed. `titles` is already in sort_order, so setdefault keeps
    # the same one the live ring would -- lowest first, page lists the rest.
    #
    # A season still being played has no snapshot to dress itself in, and the
    # empty map is left unset rather than passed: today's rings are the right
    # answer for today's season.
    rings = rings_from(titles)
    token = _page_rings.set(rings) if rings else None
    try:
        return templates.TemplateResponse(
            request=request, name="season.html",
            context={"s": head[0], "standings": standings, "weeks": weeks,
                     "state": state, "shown": shown, "counted": counted,
                     "this_week": this_week,
                     "banner": banner, "records": records,
                     "seeds": seeds, "seed_key": seed_key(seeds, standings),
                     "brackets": brackets, "titles": titles,
                     "crest_groups": crest_groups, "week_crests": week_crests,
                     "keepers": group_runs(keepers, "username")})
    finally:
        if token is not None:
            _page_rings.reset(token)


# Order the rivalry weights are shown in on /rules, loosest to fiercest.
RIVAL_WEIGHT_LABELS = [
    ("regular", "Regular season"),
    ("consolation", "Consolation"),
    ("eleventh_place", "Eleventh place"),
    ("ninth_place", "Ninth place"),
    ("seventh_place", "Seventh place"),
    ("fifth_place", "Fifth place"),
    ("quarterfinal", "Quarterfinal"),
    ("semifinal", "Semifinal"),
    ("third_place", "Third place"),
    ("championship", "Championship"),
]


@app.get("/rules", response_class=HTMLResponse)
def rules(request: Request):
    """The rivalry weights and league size come from the code and the
    seasons row, not from prose, so the page cannot drift from behaviour."""
    with get_db() as conn:
        rows = query(conn, """
            select season_year, team_count, keeper_count
            from seasons order by season_year desc limit 1
        """)
        # What the assembly has adopted and the prose below has not caught
        # up with, by the section it touches. Only carried, proclaimed and
        # not yet written in: once an admin marks it written in, the rules
        # text is the record and the note would be saying the opposite of
        # what the reader can see.
        adopted = {}
        for m in query(conn, """
            select m.motion_id, m.title, m.rules_section, m.proclaimed_at,
                   p.effective_season
              from motions m
              join motion_polls p on p.poll_id = m.poll_id
             where m.outcome = 'carried' and m.proclaimed_at is not null
               and m.written_in_at is null and m.rules_section is not null
             order by m.proclaimed_at
        """):
            adopted.setdefault(m["rules_section"], []).append(m)
    s = rows[0] if rows else {"season_year": None, "team_count": 12,
                              "keeper_count": 3}
    # %g so 10.0 reads as 10 while 2.5 stays 2.5.
    def n(v):
        return f"{v:g}"

    return templates.TemplateResponse(
        request=request, name="rules.html",
        context={"s": s,
                 "weights": [(label, n(RIVAL_WEIGHTS[key]))
                             for key, label in RIVAL_WEIGHT_LABELS],
                 "close_bonus": n(RIVAL_CLOSE_BONUS),
                 "close_margin": n(RIVAL_CLOSE_MARGIN),
                 "prior_bonus": n(RIVAL_PRIOR_BONUS),
                 "adopted": adopted})


def _colour_holders(rows, skip=None):
    """Which other owners already sit on each colour.

    Colours are not unique, so this is a hint in the picker rather than a
    restriction: you can see who you are about to match before you do it.
    """
    holders = {}
    for r in rows:
        if skip is not None and r["owner_id"] == skip:
            continue
        holders.setdefault(r["avatar_bg"], []).append(r["username"])
    return holders


def _current_season(conn):
    return query(conn, "select max(season_year) as y from seasons")[0]["y"]


def group_runs(rows, key):
    """Consecutive rows sharing a key, in the order the query returned them.

    The query does the ordering; this only breaks it into runs.
    """
    out = []
    for r in rows:
        if not out or out[-1]["key"] != r[key]:
            out.append({"key": r[key], "rows": []})
        out[-1]["rows"].append(r)
    return out


# keeper_selections is the record of what was actually kept. It agrees with
# the is_keeper flags on draft_picks and carries the cost and the contract,
# which the flags do not.
KEEPER_HISTORY_SQL = """
    select ks.season_year, ks.cost_round, ks.keeper_year,
           o.owner_id, o.username,
           pl.full_name, pl.position,
           kc.contract_years, kc.status as contract_status
    from keeper_selections ks
    join teams   t  on t.team_id   = ks.team_id
    join owners  o  on o.owner_id  = t.owner_id
    join players pl on pl.player_id = ks.player_id
    left join keeper_contracts kc on kc.contract_id = ks.contract_id
"""


def _owner_form(conn, oid):
    """One owner, their current-season team, and the palette context."""
    everyone = query(conn, """
        select owner_id, username, last_name, email, is_admin, is_retired,
               avatar_bg, avatar_initials
        from owners order by username
    """)
    me = next((r for r in everyone if r["owner_id"] == oid), None)
    if not me:
        raise HTTPException(status_code=404, detail="No such owner")
    season = _current_season(conn)
    teams = query(conn, """
        select team_id, team_name from teams
        where owner_id = %s and season_year = %s
    """, (oid, season))
    return {
        "me": me,
        "season": season,
        "team": teams[0] if teams else None,
        "palette": AVATAR_PALETTE,
        "holders": _colour_holders(everyone, skip=oid),
        # Everyone, for the picker in the title: retired managers included,
        # because they are editable here, and a manager with no season yet
        # included too, which is why this is not nav_owners().
        "roll": everyone,
        # Worked out rather than written into the page. The note used to name
        # Tulio as the manager who could not sign in; his address was filled
        # in at some point and the sentence has been wrong ever since, which
        # is what naming a person in explanatory copy buys you.
        "no_email": [r["username"] for r in everyone
                     if not r["email"] and not r["is_retired"]],
    }


def _league_size(conn, season):
    """How many active owners the league holds. Same source draft_prep uses."""
    rows = query(conn, "select team_count from seasons where season_year = %s",
                 (season,))
    return rows[0]["team_count"] if rows else 12


def _active_count(conn):
    return query(conn, """
        select count(*) as n from owners where not is_retired
    """)[0]["n"]


def _taken(conn, column, value, oid):
    """Is this username or email already another owner's?"""
    rows = query(conn, f"""
        select username from owners
        where {column} is not null and lower({column}) = lower(%s)
          and owner_id <> %s
    """, (value, oid))
    return rows[0]["username"] if rows else None


def _save_sigil(cur, oid, bg, initials):
    cur.execute("""
        update owners
        set avatar_bg = %s, avatar_initials = %s, updated_at = now()
        where owner_id = %s
    """, (bg, initials or None, oid))


def _clean_initials(raw):
    return (raw or "").strip().upper()[:2]


def _looks_like_email(value):
    """Loose enough to admit anything real, strict enough to catch a typo.

    Not RFC 5322 -- that admits things no mail server would take and rejects
    nothing anybody types by accident. This is the credential: sign-in is a
    straight match against this column, so a value that can never arrive in
    an inbox is a manager who cannot get in, with no password reset and no
    error that explains why. The browser's type=email checks the same shape
    and is not a check at all, being absent from any post that did not come
    from a browser.
    """
    v = (value or "").strip()
    if v.count("@") != 1 or any(c.isspace() for c in v):
        return False
    local, _, domain = v.partition("@")
    return bool(local) and "." in domain and not domain.startswith(".")         and not domain.endswith(".") and len(domain) > 2


# ---- profile ----

@app.get("/profile", response_class=HTMLResponse)
def profile(request: Request):
    with get_db() as conn:
        ctx = _owner_form(conn, request.session["owner_id"])
    return templates.TemplateResponse(
        request=request, name="profile.html", context=ctx)


@app.post("/profile")
async def profile_sigil(request: Request):
    from urllib.parse import quote
    oid = request.session["owner_id"]
    form = await request.form()
    bg = (form.get("avatar_bg") or "").strip().upper()

    if bg not in AVATAR_HEXES:
        return RedirectResponse(
            url="/profile?error=" + quote("That is not one of the league colours."),
            status_code=303)

    with get_db() as conn:
        with conn.cursor() as cur:
            _save_sigil(cur, oid, bg, _clean_initials(form.get("avatar_initials")))
        conn.commit()
    bust_owner_caches()

    return RedirectResponse(
        url="/profile?msg=" + quote("Sigil saved"), status_code=303)


@app.post("/profile/details")
async def profile_details(request: Request):
    from urllib.parse import quote
    oid = request.session["owner_id"]
    form = await request.form()
    username = (form.get("username") or "").strip()
    last_name = (form.get("last_name") or "").strip()
    team_name = (form.get("team_name") or "").strip()
    retired = form.get("is_retired") is not None

    def bad(msg):
        return RedirectResponse(
            url="/profile?error=" + quote(msg), status_code=303)

    if not username:
        return bad("A display name is required.")

    with get_db() as conn:
        clash = _taken(conn, "username", username, oid)
        if clash:
            return bad(f"{clash} already uses that name.")

        season = _current_season(conn)
        with conn.cursor() as cur:
            cur.execute("""
                update owners
                set username = %s, last_name = %s, is_retired = %s,
                    updated_at = now()
                where owner_id = %s
            """, (username, last_name or None, retired, oid))
            # No team row means no current-season entry, so nothing to rename.
            if team_name:
                cur.execute("""
                    update teams set team_name = %s, updated_at = now()
                    where owner_id = %s and season_year = %s
                """, (team_name, oid, season))
        conn.commit()

    request.session["username"] = username
    bust_owner_caches()

    return RedirectResponse(
        url="/profile?msg=" + quote("Details saved"), status_code=303)


@app.post("/profile/email")
async def profile_email(request: Request):
    from urllib.parse import quote
    oid = request.session["owner_id"]
    form = await request.form()
    email = (form.get("email") or "").strip()
    confirm = (form.get("email_confirm") or "").strip()

    def bad(msg):
        return RedirectResponse(
            url="/profile?error=" + quote(msg), status_code=303)

    # Signing in is an email match and there is no reset flow, so a typo
    # here locks the owner out until an admin fixes it. Hence the retype.
    if email.lower() != confirm.lower():
        return bad("The two addresses do not match.")
    if not email:
        return bad("Clearing your address would lock you out. Ask an admin.")

    with get_db() as conn:
        clash = _taken(conn, "email", email, oid)
        if clash:
            return bad(f"{clash} already uses that address.")
        with conn.cursor() as cur:
            cur.execute("""
                update owners set email = %s, updated_at = now()
                where owner_id = %s
            """, (email, oid))
        conn.commit()

    return RedirectResponse(
        url="/profile?msg=" + quote("Sign-in address saved"), status_code=303)


# ---- admin: everyone at a glance, then one at a time ----

@app.get("/admin/owners", response_class=HTMLResponse)
def admin_owners(request: Request, season: int = 0):
    """Team name, colour and initials for everyone at once.

    Any season, not only the newest. Team names are a season's, and both
    importers send an admin here when a pasted name does not match one --
    the roster loader reconciles any year, so being able to rename only the
    current one made that instruction a dead end for every year but this.

    The colour and the initials are the person's and belong to no season;
    only the team column follows the picker, and the page says so.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")

    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        now = _current_season(conn)
        if season not in [y["season_year"] for y in years]:
            season = now
        owners = query(conn, """
            select o.owner_id, o.username, o.last_name, o.email,
                   o.is_admin, o.is_retired, o.avatar_bg, o.avatar_initials,
                   t.team_name
            from owners o
            left join teams t
              on t.owner_id = o.owner_id and t.season_year = %s
            order by o.is_retired, o.username
        """, (season,))
        # The add form is about the league as it stands, not the season
        # being looked at: a new owner joins now, whatever year is on screen.
        active, size = _active_count(conn), _league_size(conn, now)
    # What the initials would be with the box left empty, so the box can show
    # it rather than sitting blank as though the data were missing.
    for o in owners:
        o["derived"] = initials_for(o["username"], o["last_name"])
    holders = _colour_holders(owners)
    # Preselect a colour nobody holds, so a new owner is distinct by default.
    free = next((h for _, h in AVATAR_PALETTE if h not in holders),
                AVATAR_PALETTE[0][1])
    # Named, because sixteen colours between thirteen managers leaves three,
    # and finding those three by hovering two hundred swatches is not finding
    # them. The row's own picker marks them; this says which they are.
    unheld = [name for name, h in AVATAR_PALETTE if h not in holders]
    return templates.TemplateResponse(
        request=request, name="admin_owners.html",
        context={"owners": owners, "palette": AVATAR_PALETTE,
                 "season": season, "years": years, "now": now,
                 "holders": holders, "free_bg": free, "unheld": unheld,
                 "active": active, "size": size, "can_add": active < size})


@app.post("/admin/owners")
async def admin_owners_save(request: Request):
    """The quick pass: team name, colour and initials for everyone at once."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()

    asked = form.get("season") or ""

    def bad(msg):
        back = "?season=%s&error=" % asked if asked.isdigit() else "?error="
        return RedirectResponse(url="/admin/owners" + back + quote(msg),
                                status_code=303)

    with get_db() as conn:
        # The season the form was drawn for, not whatever is newest: the page
        # can be opened on any year and the save has to land on the one the
        # admin was looking at.
        seasons = [r["season_year"] for r in
                   query(conn, "select season_year from seasons")]
        season = int(form.get("season") or 0)
        if season not in seasons:
            return bad("That is not a season the league has.")
        # Only owners with a row for this season have a name to rename, and
        # team_name is not null, so a blank is refused rather than skipped.
        named = {r["owner_id"]: r["username"] for r in query(conn, """
            select t.owner_id, o.username
            from teams t join owners o on o.owner_id = t.owner_id
            where t.season_year = %s
        """, (season,))}

        # What is there now, so the page can say what it actually did rather
        # than "Owners saved" over a form where nothing was touched.
        was = {r["owner_id"]: r for r in query(conn, """
            select o.owner_id, o.avatar_bg, o.avatar_initials, t.team_name
            from owners o
            left join teams t on t.owner_id = o.owner_id and t.season_year = %s
        """, (season,))}

        updates = []
        for key in form.keys():
            if not key.startswith("bg_"):
                continue
            oid = int(key.split("_", 1)[1])
            bg = (form.get(key) or "").strip().upper()
            if bg not in AVATAR_HEXES:
                return bad("That is not one of the league colours.")
            team = (form.get(f"team_{oid}") or "").strip()
            if oid in named and not team:
                return bad(f"{named[oid]} needs a team name.")
            updates.append((oid, bg, _clean_initials(form.get(f"initials_{oid}")),
                            team if oid in named else None))

        sigils, renames = 0, 0
        with conn.cursor() as cur:
            for oid, bg, initials, team in updates:
                before = was.get(oid) or {}
                if (bg != before.get("avatar_bg")
                        or initials != (before.get("avatar_initials") or "")):
                    _save_sigil(cur, oid, bg, initials)
                    sigils += 1
                if team and team != before.get("team_name"):
                    cur.execute("""
                        update teams set team_name = %s, updated_at = now()
                        where owner_id = %s and season_year = %s
                    """, (team, oid, season))
                    renames += 1
        conn.commit()
    bust_owner_caches()

    said = []
    if renames:
        said.append("%d %s team name%s" % (renames, season,
                                           "" if renames == 1 else "s"))
    if sigils:
        said.append("%d sigil%s" % (sigils, "" if sigils == 1 else "s"))
    told = (" and ".join(said) + " saved.") if said else "Nothing changed."
    return RedirectResponse(
        url="/admin/owners?season=%d&msg=%s" % (season, quote(told)),
        status_code=303)


@app.post("/admin/owners/new")
async def admin_owner_new(request: Request):
    """Create the owner record only.

    Deliberately no `teams` row: rivalries and the schedule both take their
    participants from teams for the season, and both need an even count.
    Putting someone into a season is a separate job.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    username = (form.get("username") or "").strip()
    last_name = (form.get("last_name") or "").strip()
    email = (form.get("email") or "").strip()
    bg = (form.get("avatar_bg") or "").strip().upper()
    is_admin = form.get("is_admin") is not None

    def bad(msg):
        return RedirectResponse(
            url="/admin/owners?error=" + quote(msg), status_code=303)

    if not username:
        return bad("A display name is required.")
    if bg not in AVATAR_HEXES:
        return bad("That is not one of the league colours.")
    if email and not _looks_like_email(email):
        return bad("That does not look like an email address, and it is the "
                   "only way they sign in.")

    with get_db() as conn:
        # The league is a fixed size. Someone has to leave before someone
        # joins, so this is checked here and not only hidden in the form.
        size = _league_size(conn, _current_season(conn))
        active = _active_count(conn)
        if active >= size:
            return bad(f"The league is full at {size}. "
                       f"Retire an owner before adding one.")

        clash = _taken(conn, "username", username, 0)
        if clash:
            return bad(f"{clash} already uses that name.")
        if email:
            clash = _taken(conn, "email", email, 0)
            if clash:
                return bad(f"{clash} already uses that address.")

        with conn.cursor() as cur:
            cur.execute("""
                insert into owners
                    (username, last_name, email, is_admin, avatar_bg, created_by)
                values (%s, %s, %s, %s, %s, %s)
                returning owner_id
            """, (username, last_name or None, email or None, is_admin, bg,
                  request.session.get("owner_id")))
            new_id = cur.fetchone()["owner_id"]
        conn.commit()
    bust_owner_caches()

    return RedirectResponse(
        url=f"/admin/owners/{new_id}?msg=" + quote(f"{username} added"),
        status_code=303)


@app.get("/admin/owners/{oid}", response_class=HTMLResponse)
def admin_owner_edit(request: Request, oid: int, season: int = 0):
    """One manager in detail.

    `season` is only where the admin came from, carried so the way back and
    the save land on the year they were looking at rather than on this one.
    The team field is still this season's; the list edits any of them.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        ctx = _owner_form(conn, oid)
        ctx["admin_count"] = query(conn, """
            select count(*) as n from owners where is_admin
        """)[0]["n"]
        years = [r["season_year"] for r in
                 query(conn, "select season_year from seasons")]
    ctx["back"] = season if season in years else ctx["season"]
    ctx["is_me"] = oid == request.session.get("owner_id")
    ctx["derived"] = initials_for(ctx["me"]["username"], ctx["me"]["last_name"])
    return templates.TemplateResponse(
        request=request, name="admin_owner_edit.html", context=ctx)


@app.post("/admin/owners/{oid}")
async def admin_owner_edit_save(request: Request, oid: int):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    username = (form.get("username") or "").strip()
    last_name = (form.get("last_name") or "").strip()
    email = (form.get("email") or "").strip()
    team_name = (form.get("team_name") or "").strip()
    bg = (form.get("avatar_bg") or "").strip().upper()
    is_admin = form.get("is_admin") is not None
    retired = form.get("is_retired") is not None

    back = (form.get("back") or "").strip()

    def bad(msg):
        keep = "season=%s&" % back if back.isdigit() else ""
        return RedirectResponse(
            url="/admin/owners/%d?%serror=%s" % (oid, keep, quote(msg)),
            status_code=303)

    if not username:
        return bad("A display name is required.")
    if bg not in AVATAR_HEXES:
        return bad("That is not one of the league colours.")
    if email and not _looks_like_email(email):
        return bad("That does not look like an email address, and it is the "
                   "only way they sign in.")

    # Taking your own admin rights away logs you out of admin on the redirect
    # -- the session is updated below -- and only another admin can give them
    # back. The last-admin guard further down does not catch it, because with
    # two admins there is always another one. Refusing costs nothing: anybody
    # who can do it to themselves has a colleague who can do it for them.
    me_id = request.session.get("owner_id")
    if oid == me_id and not is_admin:
        return bad("That would take your own admin rights away. "
                   "Another admin has to do it for you.")
    if oid == me_id and retired:
        return bad("You cannot retire yourself. Another admin has to do it.")

    with get_db() as conn:
        clash = _taken(conn, "username", username, oid)
        if clash:
            return bad(f"{clash} already uses that name.")
        if email:
            clash = _taken(conn, "email", email, oid)
            if clash:
                return bad(f"{clash} already uses that address.")

        # Bringing someone back is the other way to overfill the league.
        was = query(conn, """
            select username, last_name, email, is_admin, is_retired,
                   avatar_bg, avatar_initials
            from owners where owner_id = %s
        """, (oid,))
        if not was:
            raise HTTPException(status_code=404, detail="No such owner")
        if was[0]["is_retired"] and not retired:
            size = _league_size(conn, _current_season(conn))
            if _active_count(conn) >= size:
                return bad(f"The league is full at {size}. "
                           f"Retire an owner before bringing one back.")

        # Removing the last admin would leave nobody able to reach this page.
        if not is_admin:
            others = query(conn, """
                select count(*) as n from owners
                where is_admin and owner_id <> %s
            """, (oid,))[0]["n"]
            if others == 0:
                return bad("That is the last admin. Promote someone first.")

        season = _current_season(conn)
        initials = _clean_initials(form.get("avatar_initials"))
        before = was[0]
        # What actually moved, so the toast can say it. Everything here is
        # written every time regardless -- it is one row -- but reporting
        # "saved" over a form nobody touched says nothing.
        changed = []
        if (username, last_name or None, email or None) != (
                before["username"], before["last_name"], before["email"]):
            changed.append("details")
        if is_admin != before["is_admin"] or retired != before["is_retired"]:
            changed.append("standing")
        if bg != before["avatar_bg"] or initials != (before["avatar_initials"] or ""):
            changed.append("sigil")
        old_team = query(conn, """
            select team_name from teams where owner_id = %s and season_year = %s
        """, (oid, season))
        if team_name and (not old_team or team_name != old_team[0]["team_name"]):
            changed.append("%d team name" % season)

        with conn.cursor() as cur:
            cur.execute("""
                update owners
                set username = %s, last_name = %s, email = %s,
                    is_admin = %s, is_retired = %s, updated_at = now()
                where owner_id = %s
            """, (username, last_name or None, email or None,
                  is_admin, retired, oid))
            _save_sigil(cur, oid, bg, initials)
            if team_name:
                cur.execute("""
                    update teams set team_name = %s, updated_at = now()
                    where owner_id = %s and season_year = %s
                """, (team_name, oid, season))
        conn.commit()

    # An admin editing themselves needs the session to follow. is_admin is
    # not copied across: it cannot have changed, because taking your own
    # rights away is refused above.
    if oid == me_id:
        request.session["username"] = username
    bust_owner_caches()

    told = ("%s: %s saved." % (username, ", ".join(changed))
            if changed else "Nothing changed.")
    where = "/admin/owners?season=%s&" % back if back.isdigit() else "/admin/owners?"
    return RedirectResponse(url=where + "msg=" + quote(told), status_code=303)


def keeper_context(conn, season, owner_id):
    windows = query(conn, """
        select phase, opens_at, closes_at, resolved_at,
               (resolved_at is null and now() between opens_at and closes_at) as is_open,
               -- A window whose clock has run out and that nobody has
               -- resolved yet. It is neither open nor settled, and the page
               -- used to call it "upcoming", which is the one thing it
               -- certainly is not. A phase is closed when an admin resolves
               -- it, not when the clock passes, so this state can last days.
               (resolved_at is null and now() > closes_at) as is_lapsed
        from keeper_windows where season_year = %s order by phase
    """, (season,))
    elig = query(conn, """
        select * from keeper_eligibility
        where for_season = %s and owner_id = %s
        order by cost_round nulls last, full_name
    """, (season, owner_id))
    contract_phase = {p["phase"]: p for p in query(conn, """
        select phase, player_id, contract_id, cost_round, years_remaining
        from keeper_phase_plan where season_year = %s and owner_id = %s
    """, (season, owner_id))}
    plans = {p["phase"]: p for p in query(conn, """
        select phase, player_id, term_years from keeper_plans
        where season_year = %s and owner_id = %s
    """, (season, owner_id))}
    subs = {s["phase"]: s for s in query(conn, """
        select s.phase, s.player_id, s.cost_round, s.term_years, s.origin,
               s.status, p.full_name
        from keeper_submissions s
        left join players p on p.player_id = s.player_id
        where s.season_year = %s and s.owner_id = %s
    """, (season, owner_id))}
    void_rows = query(conn, """
        select v.contract_id, v.confirmed_at, v.penalty_round, p.full_name
        from keeper_voids v
        join keeper_contracts c on c.contract_id = v.contract_id
        join players p on p.player_id = c.player_id
        where v.season_year = %s and v.owner_id = %s
    """, (season, owner_id))
    voids = {v["contract_id"] for v in void_rows}
    confirmed_voids = {v["contract_id"] for v in void_rows if v["confirmed_at"]}
    unconfirmed_voids = [v for v in void_rows if not v["confirmed_at"]]

    by_id = {e["player_id"]: e for e in elig}
    phases = []
    for w in windows:
        n = w["phase"]
        c = contract_phase.get(n)
        p = plans.get(n)
        # Which year of the term a contract-filled round is in, out of how
        # many, the way the results page says it. The card used to say only
        # "contract", which is the least interesting half: a contract running
        # out next year and one with two still to go are different facts.
        term = None
        if c:
            held = by_id.get(c["player_id"]) or {}
            yrs, signed = held.get("contract_years"), held.get("signed_season")
            if yrs and signed and 1 <= season - signed + 1 <= yrs:
                term = "%d/%d" % (season - signed + 1, yrs)

        phases.append({
            "n": n, "opens_at": w["opens_at"], "closes_at": w["closes_at"],
            "dates": league_dates(w["opens_at"], w["closes_at"]),
            "contract_term": term, "contract_until": (by_id.get(c["player_id"])
                                                      or {}).get("final_season")
                                                     if c else None,
            "resolved_at": w["resolved_at"], "is_open": w["is_open"],
            "is_lapsed": w["is_lapsed"],
            "contract": by_id.get(c["player_id"]) if c else None,
            "submission": subs.get(n),
            "planned_id": p["player_id"] if p else None,
            "planned_term": p["term_years"] if p else None,
        })

    has_plans = any(p["player_id"] for p in plans.values())
    choices = [e for e in elig if e["state"] in ("free", "must_sign")]

    # Where selection stands, for the line at the top. Worked out here rather
    # than in four branches of Jinja.
    #
    # The round you are in is the earliest one nobody has resolved, not
    # whichever window the clock has open. The two come apart whenever the
    # commissioner is slow: round one's window shuts, round two's opens the
    # same minute, and until round one is resolved the league is still in it.
    # Naming the open window made the page say Round 2 while Round 1 was
    # unsettled, which is a different and wrong story.
    lead = "%d selection" % season
    current = next((p for p in phases if not p["resolved_at"]), None)
    live = next((p for p in phases if p["is_open"]), None)

    if not phases:
        standing = {"kind": "none", "word": "No windows",
                    "sub": "%s. No windows have been set." % lead}
    elif current is None:
        standing = {"kind": "set", "word": "Settled",
                    "sub": "%s. All %d rounds resolved." % (lead, len(phases))}
    else:
        word = "Keeper Round %d" % current["n"]
        if current["is_open"]:
            standing = {"kind": "live", "word": word,
                        "sub": "%s. Open until %s."
                               % (lead, current["closes_at"].strftime("%b %d"))}
        elif current["is_lapsed"]:
            # Another window is usually open by now, and saying so is the
            # actionable half: the round you are in is waiting on someone
            # else, the one after it is waiting on you.
            after = (" Round %d is open until %s."
                     % (live["n"], live["closes_at"].strftime("%b %d"))
                     if live and live["n"] != current["n"] else
                     " A plan saved before they do still counts.")
            standing = {"kind": "live", "word": word,
                        "sub": "%s. Closed, and with the commissioner.%s"
                               % (lead, after)}
        else:
            standing = {"kind": "none", "word": word,
                        "sub": "%s. Opens %s."
                               % (lead, current["opens_at"].strftime("%b %d"))}

    return {
        "windows": windows, "phases": phases, "standing": standing,
        "contracts": [e for e in elig if e["state"] == "contract"],
        "choices": choices,
        "blocked": [e for e in elig if e["state"].startswith("ineligible")],
        "voids": voids,
        "has_plans": has_plans,
        "confirmed_voids": confirmed_voids,
        "unconfirmed_voids": unconfirmed_voids,
        "payload": [{
            "id": e["player_id"], "name": e["full_name"], "pos": e["position"],
            "state": e["state"], "cost": e["cost_round"],
            "later": e["contract_price_later"], "basis": e["basis_source"],
        } for e in choices],
    }


def keeper_grid(conn, season, finished, phases):
    """Who was kept, by manager and by the phase they were kept in.

    Two sources, because a finished season and the one being chosen are
    different kinds of fact.

    **The season being chosen** knows its phases exactly. Contracts reserve
    the earliest ones automatically -- keeper_phase_plan is that rule -- and
    an approved submission is the settled answer for its phase, so it lands
    on top of whatever the plan reserved there.

    **A finished season does not record a phase at all.** keeper_selections
    says who was kept and at what round, and nothing about the order it
    happened in. So the phases are reconstructed by applying the same rule
    the live page uses: contracts first, longest remaining, then cheapest
    round, then name; free choices after them in round order. That is an
    inference and the page says so rather than passing it off as a record.
    """
    grid = {}

    def term(r):
        """Which year of a contract this is, out of how many.

        A one-year contract reads 1/1 and a three-year one 1/3 through 3/3,
        which is the whole of what there is: the rules allow those two
        lengths and nothing else. A keeper in their first year has no
        contract yet and gets neither number.
        """
        years, year = r.get("contract_years"), r.get("contract_year")
        on = r.get("contract_id") is not None
        fits = bool(years and year and 1 <= year <= years)
        return {"contract": on, "inferred": finished,
                "year": year if fits else None,
                "years": years if fits else None}

    def put(oid, phase, cell):
        if phase and phase <= phases:
            grid.setdefault(oid, {})[phase] = cell

    if finished:
        rows = query(conn, """
            select t.owner_id, ks.cost_round, ks.keeper_year, p.full_name,
                   ks.contract_id, kc.contract_years,
                   ks.season_year - kc.signed_season + 1 as contract_year,
                   kc.signed_season + kc.contract_years - 1 as final_season
            from keeper_selections ks
            join teams t on t.team_id = ks.team_id
                        and t.season_year = ks.season_year
            join players p on p.player_id = ks.player_id
            left join keeper_contracts kc on kc.contract_id = ks.contract_id
            where ks.season_year = %s
        """, (season,))
        by_owner = {}
        for r in rows:
            by_owner.setdefault(r["owner_id"], []).append(r)
        for oid, mine in by_owner.items():
            mine.sort(key=lambda r: (
                r["contract_id"] is None,
                -((r["final_season"] or season) - season + 1),
                r["cost_round"], r["full_name"]))
            for i, r in enumerate(mine, start=1):
                put(oid, i, dict(term(r), name=r["full_name"],
                                 round=r["cost_round"], settled=True))
    else:
        for r in query(conn, """
            select k.owner_id, k.phase, k.cost_round, k.contract_id,
                   p.full_name, kc.contract_years,
                   k.season_year - kc.signed_season + 1 as contract_year
            from keeper_phase_plan k
            join players p on p.player_id = k.player_id
            join keeper_contracts kc on kc.contract_id = k.contract_id
            where k.season_year = %s
        """, (season,)):
            put(r["owner_id"], r["phase"],
                dict(term(r), name=r["full_name"], round=r["cost_round"],
                     settled=False))
        for r in query(conn, """
            select s.owner_id, s.phase, s.cost_round, s.contract_id,
                   p.full_name, kc.contract_years,
                   s.season_year - kc.signed_season + 1 as contract_year
            from keeper_submissions s
            join players p on p.player_id = s.player_id
            left join keeper_contracts kc on kc.contract_id = s.contract_id
            where s.season_year = %s and s.status = 'approved'
              and s.player_id is not null
        """, (season,)):
            put(r["owner_id"], r["phase"],
                dict(term(r), name=r["full_name"], round=r["cost_round"],
                     settled=True))
    return grid


@app.get("/keepers/results", response_class=HTMLResponse)
def keeper_results(request: Request, season: int = 0):
    """What settled, as opposed to the choosing of it.

    /keepers is where the three phases are worked through, and it is about
    what you are about to do. This is about what was done.
    """
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]

        size = query(conn, """
            select keeper_count, is_complete from seasons where season_year = %s
        """, (season,))
        phases = (size[0]["keeper_count"] if size else 3) or 0
        finished = bool(size and size[0]["is_complete"])

        owners = query(conn, """
            select distinct o.owner_id, o.username
            from teams t join owners o on o.owner_id = t.owner_id
            where t.season_year = %s order by o.username
        """, (season,))

        grid = keeper_grid(conn, season, finished, phases)

        # Which windows an admin has closed. A phase nobody has resolved is
        # still open, and a cell in it is a reservation rather than a result.
        done = {r["phase"] for r in query(conn, """
            select phase from keeper_windows
            where season_year = %s and resolved_at is not null
        """, (season,))}

        rings = season_rings(conn, season)

    kept = sum(1 for m in grid.values() for c in m.values() if c["settled"])
    token = _page_rings.set(rings) if rings else None
    try:
        return templates.TemplateResponse(
            request=request, name="keeper_results.html",
            context={"years": years, "season": season, "owners": owners,
                     "grid": grid, "phases": list(range(1, phases + 1)),
                     "resolved": done, "finished": finished, "kept": kept})
    finally:
        if token is not None:
            _page_rings.reset(token)


@app.get("/keepers", response_class=HTMLResponse)
def keepers(request: Request, season: int = 0, owner: int = 0,
            error: str = "", submitted: int = 0, msg: str = ""):
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))

    with get_db() as conn:
        years = query(conn, """
            select distinct season_year from keeper_windows order by season_year desc
        """)
        if not years:
            return templates.TemplateResponse(
                request=request, name="keepers.html",
                context={"years": [], "season": 0, "owners": [], "owner": 0,
                         "who": None, "is_admin": is_admin, "editable": False,
                         "ctx": None, "error": error, "submitted": submitted, "msg": msg})

        if not season:
            season = years[0]["season_year"]

        owners = query(conn, """
            select distinct o.owner_id, o.username
            from keeper_eligibility k join owners o on o.owner_id = k.owner_id
            where k.for_season = %s order by o.username
        """, (season,))

        target = owner if (is_admin and owner) else me
        who = next((o for o in owners if o["owner_id"] == target), None)
        ctx = keeper_context(conn, season, target) if who else None

    return templates.TemplateResponse(
        request=request, name="keepers.html",
        context={"years": years, "season": season, "owners": owners,
                 "owner": target, "who": who, "is_admin": is_admin,
                 "editable": is_admin or target == me, "ctx": ctx,
                 "error": error, "submitted": submitted, "msg": msg})


@app.post("/keepers/plan")
async def save_plan(request: Request):
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))
    form = await request.form()
    season = int(form["season"])
    target = int(form.get("owner") or me)
    if target != me and not is_admin:
        raise HTTPException(status_code=403, detail="Not your selection")

    from urllib.parse import quote
    with get_db() as conn:
        with conn.cursor() as cur:
            problems = _plan_conflicts(cur, season, target, form)
        if problems:
            return RedirectResponse(
                url=f"/keepers?season={season}&owner={target}&error=" +
                    quote(" ".join(problems)), status_code=303)

        with conn.cursor() as cur:
            cur.execute("""
                select phase, resolved_at from keeper_windows where season_year = %s
            """, (season,))
            resolved = {r["phase"] for r in cur.fetchall() if r["resolved_at"]}

            for n in (1, 2, 3):
                if n in resolved:
                    continue
                raw = (form.get(f"p{n}_player") or "").strip()
                term = (form.get(f"p{n}_term") or "").strip()
                cur.execute("""
                    delete from keeper_plans
                    where season_year = %s and phase = %s and owner_id = %s
                """, (season, n, target))
                if raw:
                    cur.execute("""
                        insert into keeper_plans
                            (season_year, phase, owner_id, player_id,
                             term_years, updated_by)
                        values (%s, %s, %s, %s, %s, %s)
                    """, (season, n, target, int(raw),
                          int(term) if term else None, me))

            if 1 not in resolved:
                cur.execute("""
                    delete from keeper_voids
                    where season_year = %s and owner_id = %s and confirmed_at is null
                """, (season, target))
                for cid in form.getlist("void"):
                    cur.execute("""
                        insert into keeper_voids
                            (season_year, contract_id, owner_id, penalty_round)
                        select %s, k.contract_id, k.owner_id, k.void_penalty_round
                        from keeper_eligibility k
                        where k.for_season = %s and k.contract_id = %s
                          and k.owner_id = %s
                        on conflict do nothing
                    """, (season, season, int(cid), target))
        conn.commit()

    return RedirectResponse(
        url=f"/keepers?season={season}&owner={target}&msg=" + quote("Plan saved"), status_code=303)


# Which week each playoff week is drawn from. Week fifteen comes out of the
# finished regular season, and each week after it out of the one before.
PLAYOFF_FROM = {15: 14, 16: 15, 17: 16}


def playoff_field(conn, season):
    """The six who made it, seeded, and the six who did not, in order.

    The rule on /rules: top four on record with points for breaking ties,
    then the two remaining teams with the most points for whatever their
    record. The second half is the unusual part and it is why this cannot be
    the first six rows of the table -- a team can miss on record and get in
    on points.

    Checked against what was actually played: this derivation picks the same
    two bye teams as 2022, 2023, 2024 and 2025 each did.

    Returns (field, missed) as lists of rows, field in seed order 1-6 and
    missed in finishing order, which is places 7-12.
    """
    rows = query(conn, standings.TABLE_AFTER_WEEK,
                 {"y": season, "w": honours.REGULAR_WEEKS})
    top4 = rows[:4]
    rest = sorted(rows[4:], key=lambda r: -float(r["points_for"]))
    field = top4 + rest[:2]
    chosen = {r["team_id"] for r in field}
    missed = [r for r in rows if r["team_id"] not in chosen]
    return field, missed


def _bracket_pairs(alive):
    """Re-seeded pairings: best against worst, and the middle two meet.

    The league re-seeds rather than holding bracket position, and the two
    rules only differ when an underdog wins -- which is the year it matters.
    In 2023 Tom came sixth, beat the third seed, and then played the first
    seed rather than the 4v5 winner. Tested against all four completed
    seasons, on both sides of the draw: re-seeding matches every one, a
    fixed bracket fails 2023.

    alive is in seed order. Returns [(better, worse), (better, worse)].
    """
    return [(alive[0], alive[3]), (alive[1], alive[2])]


def _won_lost(game):
    """(winner, loser) of a played game, or (team, None) for a bye."""
    if game["team_b_id"] is None:
        return game["team_a_id"], None
    a, b = float(game["team_a_points"]), float(game["team_b_points"])
    if a > b:
        return game["team_a_id"], game["team_b_id"]
    return game["team_b_id"], game["team_a_id"]


def _playoff_source(conn, season, week):
    """The games week N is drawn from, or a sentence saying why it cannot be.

    A week is only drawable once every game it depends on has a score. A
    half-scored quarterfinal would otherwise seed a semifinal off whoever
    happened to be ahead.
    """
    from_week = PLAYOFF_FROM[week]
    games = query(conn, """
        select matchup_id, game_type, team_a_id, team_b_id,
               team_a_points, team_b_points
          from matchups
         where season_year = %s and week = %s
         order by matchup_id
    """, (season, from_week))
    if not games:
        return None, ("Week %d has no fixtures, so week %d cannot be drawn "
                      "from it." % (from_week, week))
    # Contested games only. A bye needs no score to say who came through
    # it, and demanding one would stop the next round being drawn over a
    # number nothing reads.
    unscored = [g for g in games
                if g["team_b_id"] is not None
                and (g["team_a_points"] is None or g["team_b_points"] is None)]
    if unscored:
        return None, ("Week %d is not finished -- %d game%s still without a score."
                      % (from_week, len(unscored),
                         "" if len(unscored) == 1 else "s"))
    return games, None


def generate_playoff_week(conn, season, week):
    """Draw week 15, 16 or 17 from what has been played. Returns (made, why).

    made is the list of rows written, why a sentence when nothing was. It
    never overwrites: a week that already has fixtures is left alone, because
    the scores in it would go with them.

    Everything here follows what the league has actually done for four
    seasons rather than what a bracket usually does -- see _bracket_pairs.
    """
    if week not in PLAYOFF_FROM:
        return [], "Week %s is not a playoff week." % week
    if query(conn, """
        select 1 from matchups where season_year = %s and week = %s limit 1
    """, (season, week)):
        return [], ("Week %d already has fixtures. Clear them on the scores "
                    "page first if they need redrawing." % week)

    games, why = _playoff_source(conn, season, week)
    if why:
        return [], why

    rows = []
    if week == 15:
        field, missed = playoff_field(conn, season)
        if len(field) < 6 or len(missed) < 6:
            return [], "The season does not have twelve teams to draw from."
        seeds = [r["team_id"] for r in field]
        places = [r["team_id"] for r in missed]
        # Seeds one and two sit out the first round; three plays six and four
        # plays five. The consolation side is the same shape one place down:
        # seventh and eighth sit out, ninth plays twelfth, tenth plays
        # eleventh.
        rows += [("quarterfinal", seeds[0], None),
                 ("quarterfinal", seeds[1], None),
                 ("quarterfinal", seeds[2], seeds[5]),
                 ("quarterfinal", seeds[3], seeds[4]),
                 ("consolation", places[0], None),
                 ("consolation", places[1], None),
                 ("consolation", places[2], places[5]),
                 ("consolation", places[3], places[4])]

    elif week == 16:
        field, missed = playoff_field(conn, season)
        seed_of = {r["team_id"]: i for i, r in enumerate(field)}
        place_of = {r["team_id"]: i for i, r in enumerate(missed)}

        def side(kind, order):
            byes = [g["team_a_id"] for g in games
                    if g["game_type"] == kind and g["team_b_id"] is None]
            played = [_won_lost(g) for g in games
                      if g["game_type"] == kind and g["team_b_id"]]
            alive = sorted(byes + [w for w, _ in played],
                           key=lambda tid: order.get(tid, 99))
            return alive, [l for _, l in played]

        alive, out = side("quarterfinal", seed_of)
        if len(alive) != 4 or len(out) != 2:
            return [], ("Week %d does not have the four-and-two shape week 16 "
                        "is drawn from." % PLAYOFF_FROM[week])
        rows += [("semifinal",) + pair for pair in _bracket_pairs(alive)]
        rows.append(("fifth_place", out[0], out[1]))

        alive, out = side("consolation", place_of)
        rows += [("consolation",) + pair for pair in _bracket_pairs(alive)]
        rows.append(("eleventh_place", out[0], out[1]))

    else:  # 17
        def outcome(kind):
            return [_won_lost(g) for g in games if g["game_type"] == kind]
        semis = outcome("semifinal")
        cons = outcome("consolation")
        if len(semis) != 2 or len(cons) != 2:
            return [], ("Week %d does not have the two semifinals and two "
                        "consolation games week 17 is drawn from."
                        % PLAYOFF_FROM[week])
        rows += [("championship", semis[0][0], semis[1][0]),
                 ("third_place", semis[0][1], semis[1][1]),
                 ("seventh_place", cons[0][0], cons[1][0]),
                 ("ninth_place", cons[0][1], cons[1][1])]

    # team_a_id < team_b_id is a check constraint: the sides are not home and
    # away and the table says so by refusing to record an order.
    prepared = []
    for kind, a, b in rows:
        if b is not None and b < a:
            a, b = b, a
        prepared.append((season, week, kind, a, b))
    with conn.cursor() as cur:
        cur.executemany("""
            insert into matchups (season_year, week, game_type,
                                  team_a_id, team_b_id)
            values (%s, %s, %s, %s, %s)
        """, prepared)
    return prepared, None


LAYOUTS = {
    "regular":      ["regular"] * 6,
    "quarterfinal": ["quarterfinal"] * 4 + ["consolation"] * 4,
    "semifinal":    ["semifinal"] * 2 + ["fifth_place"] + ["consolation"] * 2 + ["eleventh_place"],
    "final":        ["championship", "third_place", "seventh_place", "ninth_place"],
}

MODE_LABELS = {
    "regular": "Regular season", "quarterfinal": "Quarterfinals",
    "semifinal": "Semifinals", "final": "Final",
}

WEEK_MODES = {w: {15: "quarterfinal", 16: "semifinal", 17: "final"}.get(w, "regular")
              for w in range(1, 18)}


def score_value(raw, where, errors):
    """One points or projection box, checked before it reaches the column.

    These went to the insert as whatever was typed, so a stray letter, a minus
    sign or a very long number came back as a 500 with an error page and
    everything else the admin had entered gone. A team entered twice has always
    produced a tidy message and kept the form; numbers get the same now.
    """
    if raw is None:
        return None
    try:
        n = decimal.Decimal(raw)
    except decimal.InvalidOperation:
        errors.append("%s is not a number: %s" % (where, raw))
        return None
    if not n.is_finite():
        errors.append("%s is not a number: %s" % (where, raw))
        return None
    if n < 0:
        errors.append("%s cannot be less than nothing: %s" % (where, raw))
        return None
    if n >= 1000:
        errors.append("%s is too large to be a score: %s" % (where, raw))
        return None
    return str(n)


def infer_mode(existing):
    types = {r["game_type"] for r in existing}
    if types & {"championship", "third_place", "seventh_place", "ninth_place"}:
        return "final"
    if types & {"semifinal", "fifth_place", "eleventh_place"}:
        return "semifinal"
    if "quarterfinal" in types:
        return "quarterfinal"
    return "regular"


def build_rows(mode, existing):
    by_type = {}
    for r in existing:
        by_type.setdefault(r["game_type"], []).append(r)
    rows = []
    for gt in LAYOUTS[mode]:
        pool = by_type.get(gt) or []
        r = pool.pop(0) if pool else None
        rows.append({
            "game_type": gt,
            "team_a_id": r["team_a_id"] if r else None,
            "team_b_id": r["team_b_id"] if r else None,
            "pa": r["team_a_points"] if r else None,
            "pb": r["team_b_points"] if r else None,
            "ja": r["team_a_projected"] if r else None,
            "jb": r["team_b_projected"] if r else None,
        })
    return rows


@app.get("/admin/scores", response_class=HTMLResponse)
def admin_scores(request: Request, season: int = 0, week: int = None,
                 mode: str = "", crests: str = "", msg: str = ""):
    """Enter a week. Landing on the one that wants entering, by default.

    `week` is None when it was not asked for and 0 when the picker's dash was
    chosen, which are different things: the first means "you decide", the
    second means "show me nothing". A single default of 0 could not tell them
    apart and would have made the dash unreachable.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]
        if week is None:
            # The first week with a game still missing a score -- which is the
            # week somebody opened this page to enter. Failing that the last
            # week the season has, so a finished year lands on its end rather
            # than on nothing.
            found = query(conn, """
                select min(week) filter (where team_a_points is null) as waiting,
                       max(week) as last
                from matchups where season_year = %s
            """, (season,))[0]
            week = found["waiting"] or found["last"] or 0
        teams_list = query(conn, """
            select t.team_id, t.team_name, o.username
            from teams t join owners o on o.owner_id = t.owner_id
            where t.season_year = %s order by t.team_name
        """, (season,))
        existing = []
        if week:
            existing = query(conn, """
                select week, game_type, team_a_id, team_b_id,
                       team_a_points, team_b_points,
                       team_a_projected, team_b_projected
                from matchups where season_year = %s and week = %s
                order by game_type, matchup_id
            """, (season, week))
        filled = query(conn, """
            select week from matchups where season_year = %s
            group by week order by week
        """, (season,))
        # What has been written about this week, so approving it happens
        # where the scores that produced it were entered rather than on a
        # page the admin has to remember to visit.
        account = week_summary_state(conn, season, week) if week else None
    requested = mode if mode in LAYOUTS else ""
    if requested:
        mode = requested
    elif existing:
        mode = infer_mode(existing)
    else:
        mode = WEEK_MODES.get(week, "regular")
    return templates.TemplateResponse(
        request=request, name="admin_scores.html",
        context={"years": years, "season": season, "week": week, "mode": mode,
                 "requested": requested, "week_modes": WEEK_MODES,
                 "teams": teams_list, "rows": build_rows(mode, existing),
                 "mixed": len(set(LAYOUTS[mode])) > 1,
                 "filled": filled, "crests": crests,
                 "account": account, "errors": [], "losing": 0,
                 "labels": MODE_LABELS})


@app.post("/admin/scores")
async def admin_scores_save(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    season = int(form["season"])
    week = int(form["week"])
    mode = form.get("mode") if form.get("mode") in LAYOUTS else "regular"
    layout = LAYOUTS[mode]

    def val(name):
        v = (form.get(name) or "").strip()
        return v or None

    rows, seen, number_errors = [], [], []
    for i, gt in enumerate(layout):
        a, b = val(f"r{i}_team_a"), val(f"r{i}_team_b")
        where = "Row %d" % (i + 1)
        row = {"game_type": gt,
               "team_a_id": int(a) if a else None,
               "team_b_id": int(b) if b else None,
               "pa": score_value(val(f"r{i}_pa"), where + " points", number_errors),
               "pb": score_value(val(f"r{i}_pb"), where + " opponent points", number_errors),
               "ja": score_value(val(f"r{i}_ja"), where + " projection", number_errors),
               "jb": score_value(val(f"r{i}_jb"), where + " opponent projection", number_errors)}
        rows.append(row)
        seen += [t for t in (row["team_a_id"], row["team_b_id"]) if t]

    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        teams_list = query(conn, """
            select t.team_id, t.team_name, o.username
            from teams t join owners o on o.owner_id = t.owner_id
            where t.season_year = %s order by t.team_name
        """, (season,))
        filled = query(conn, """
            select week from matchups where season_year = %s
            group by week order by week
        """, (season,))
        # What is in the week now, to work out what saving would take out of
        # it, and to put the account back on the page if this bounces.
        before = query(conn, """
            select matchup_id, game_type, team_a_id, team_b_id, team_a_points
            from matchups where season_year = %s and week = %s
        """, (season, week))
        account = week_summary_state(conn, season, week) if week else None
        # A summary pinned to one of these matchups would make the delete
        # fail on the foreign key, which is a 500 rather than a sentence.
        # Nothing writes those today; this is here so that stays true.
        pinned = query(conn, """
            select count(*) as n from summaries
            where matchup_id in (
                select matchup_id from matchups
                where season_year = %s and week = %s)
        """, (season, week))[0]["n"] if before else 0

    names = {t["team_id"]: t["team_name"] for t in teams_list}
    errors = list(number_errors)
    for t in sorted({x for x in seen if seen.count(x) > 1}):
        errors.append(f"{names.get(t, t)} appears more than once.")
    for i, row in enumerate(rows, start=1):
        if row["team_b_id"] and not row["team_a_id"]:
            errors.append(f"Row {i} has an opponent but no team.")
        if row["team_a_id"] and row["team_a_id"] == row["team_b_id"]:
            errors.append(f"Row {i} has a team playing itself.")
    if mode in ("regular", "quarterfinal", "semifinal"):
        missing = [n for tid, n in names.items() if tid not in seen]
        if missing:
            errors.append("Not entered: " + ", ".join(sorted(missing)) + ".")
    if pinned:
        errors.append("An account is pinned to a matchup in this week, so the "
                      "week cannot be rewritten. Remove it first.")

    # What saving takes away. The week is deleted and rewritten, so anything
    # in it that is not in the form goes -- and it used to go quietly. Picking
    # the wrong Round was enough: the layout comes back empty because the game
    # types do not match, the empty rows are skipped, and the delete had
    # already run. Two clicks emptied a played week and the page said "Saved 0
    # matchups" in green.
    keeping = {(r["game_type"], r["team_a_id"], r["team_b_id"])
               for r in rows if r["team_a_id"]}
    losing = [r for r in before
              if (r["game_type"], r["team_a_id"], r["team_b_id"]) not in keeping]
    scored = [r for r in losing if r["team_a_points"] is not None]
    if before and not keeping:
        errors.append("Every row is blank, so this would empty week %d rather "
                      "than save it. Check the Round is right for this week."
                      % week)
    elif losing and not form.get("confirm"):
        errors.append(
            "This removes %d matchup%s from week %d%s. Tick the box below if "
            "that is meant." % (len(losing), "" if len(losing) == 1 else "s",
                                week,
                                ", %d with scores in" % len(scored) if scored else ""))

    if errors:
        return templates.TemplateResponse(
            request=request, name="admin_scores.html", status_code=400,
            context={"years": years, "season": season, "week": week, "mode": mode,
                     "requested": mode, "week_modes": WEEK_MODES,
                     "teams": teams_list, "rows": rows, "filled": filled,
                     "mixed": len(set(LAYOUTS[mode])) > 1,
                     "account": account, "errors": errors,
                     "losing": len(losing), "labels": MODE_LABELS})

    prepared = []
    for row in rows:
        a_id, b_id = row["team_a_id"], row["team_b_id"]
        if not a_id:
            continue
        a_pts, b_pts, a_proj, b_proj = row["pa"], row["pb"], row["ja"], row["jb"]
        if b_id is None:
            prepared.append((season, week, row["game_type"], a_id, None,
                             a_pts, None, a_proj, None))
            continue
        if a_id > b_id:
            a_id, b_id = b_id, a_id
            a_pts, b_pts = b_pts, a_pts
            a_proj, b_proj = b_proj, a_proj
        prepared.append((season, week, row["game_type"], a_id, b_id,
                         a_pts, b_pts, a_proj, b_proj))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("delete from matchups where season_year = %s and week = %s",
                        (season, week))
            cur.executemany("""
                insert into matchups
                    (season_year, week, game_type, team_a_id, team_b_id,
                     team_a_points, team_b_points,
                     team_a_projected, team_b_projected)
                values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, prepared)
        conn.commit()

        # A week of scores changes who holds nine titles, how far every
        # streak has run and half the weekly crests, so it is recomputed
        # here rather than left for someone to remember a command. From this
        # week on only: week nine cannot change who held a title in week
        # eight, and the whole season takes fifteen seconds where this takes
        # about two.
        #
        # A failure here must not lose the scores, which are already
        # committed. It is reported instead, and the hand-run script fixes
        # it: python scripts/award_crests.py --season <year> --apply
        try:
            _, wrote = crestrules.recompute(conn, season, week)
            crested = str(wrote)
        except Exception:
            log.exception("crest recompute failed for %s week %s", season, week)
            crested = "failed"
        # A sigil's ring is a held crest, and owner_avatars caches it for five
        # minutes. A recompute moves those rows, so without this the manager
        # who just lost a title goes on wearing it for the rest of the window
        # while /crests already names the new holder -- which is exactly how
        # it was found, Tulio still ringed with Captain of the Kingsguard
        # after losing it to Josh.
        #
        # Outside the except on purpose: a recompute that threw may still
        # have written some of its rows before it did, so the cache is
        # suspect whether or not the call succeeded.
        bust_owner_caches()

    # Draw the next playoff week, before the account is written rather than
    # after. Saving week 14 settles who is in and who has a bye, 15 settles
    # the semifinals, 16 settles the final -- and each of those is the first
    # thing anybody asks after the scores. A recap written before the draw
    # could not mention it.
    #
    # Never overwrites, never raises. generate_playoff_week leaves a week
    # that already has fixtures alone, and a draw that cannot be made comes
    # back as a sentence in the log. The scores are committed above and
    # nothing here may risk them.
    drew = ""
    if week in PLAYOFF_FROM.values():
        try:
            with get_db() as conn:
                made, why = generate_playoff_week(conn, season, week + 1)
                if made:
                    conn.commit()
                    drew = ", week %d drawn" % (week + 1)
                elif why:
                    log.info("week %d not drawn for %s: %s",
                             week + 1, season, why)
        except Exception:
            log.exception("could not draw week %d for %s", week + 1, season)

    # The week's account, if this is the save that completed the week. Runs
    # off the request thread and is allowed to fail quietly -- see
    # queue_week_summary. Nothing here can lose the scores, which are
    # committed above.
    started = False
    try:
        started = queue_week_summary(season, week)
    except Exception:
        log.exception("could not start the week %s summary for %s", week, season)

    # Through the toast the rest of the app uses, rather than the green
    # paragraph this page kept above the form. A failed crest recompute is the
    # exception: it wants doing something about, so it goes to the page as an
    # error rather than sliding away after four seconds.
    from urllib.parse import quote
    told = "Saved %d matchup%s" % (len(prepared), "" if len(prepared) == 1 else "s")
    if losing:
        told += ", %d removed" % len(losing)
    told += drew
    url = (f"/admin/scores?season={season}&week={week}&mode={mode}"
           f"&msg={quote(told + '.')}")
    if crested == "failed":
        url += "&crests=failed"
    return RedirectResponse(url + ("#account" if started else ""), status_code=303)


# ---------------------------------------------------------------- transactions

def latest_move_said(rows):
    """The newest stored move as one line, in the words the page uses.

    Every row sharing the newest moment, because an add and the drop that
    made room for it are one move and naming only one of them would send an
    admin looking for a paste that is already in.
    """
    if not rows:
        return "", ""
    when = rows[0]["occurred_raw"] or ""
    # A trade is two managers at one moment, so it is said from both ends
    # rather than filed under whoever happens to sort first.
    swaps = [r for r in rows if r["kind"] == "trade"]
    if swaps:
        return when, "; ".join(
            "%s received %s from %s" % (r["to_who"], r["full_name"], r["from_who"])
            for r in swaps)
    who = next((r["to_who"] or r["from_who"] for r in rows), None)
    got = [r["full_name"] for r in rows if r["kind"] == "add"]
    gone = [r["full_name"] for r in rows if r["kind"] == "drop"]
    parts = []
    if got:
        parts.append("added " + ", ".join(got))
    if gone:
        parts.append("dropped " + ", ".join(gone))
    said = ", ".join(parts)
    return when, ("%s %s" % (who, said)) if who else said


def transaction_context(conn, season, text="", trades="", previewed=False):
    """Everything the page shows, for a paste or for an empty box.

    The parse and the matching are pure -- app/transactions.py -- so this is
    the three lookups they need and nothing else.
    """
    years = query(conn, "select season_year from seasons order by season_year desc")
    teams = {txn.norm(r["team_name"]): r["team_id"] for r in query(conn, """
        select team_id, team_name from teams where season_year = %s
    """, (season,))}
    players = {}
    for r in query(conn, "select player_id, full_name from players"):
        players.setdefault(txn.norm(r["full_name"]), r["player_id"])
    stored = query(conn, """
        select count(*) as n, max(occurred_on) as newest
        from transactions where season_year = %s
    """, (season,))[0]
    existing = {(r["season_year"], r["kind"], r["player_id"], r["to_team_id"],
                 r["from_team_id"], r["occurred_raw"]) for r in query(conn, """
        select season_year, kind, player_id, to_team_id, from_team_id,
               occurred_raw
        from transactions where season_year = %s
    """, (season,))}

    # The last move already in, said the way Yahoo says it. A week's paste
    # starts wherever the previous one stopped, and "34 stored, the most
    # recent on Sep 12" does not tell you which Sep 12 move that was -- there
    # were four. occurred_raw carries the minute, so it can be read straight
    # off against the top of Yahoo's own page.
    latest = query(conn, """
        select x.kind, x.occurred_raw, p.full_name,
               ot.username as to_who, ofr.username as from_who
        from transactions x
        join players p on p.player_id = x.player_id
        left join teams tt on tt.team_id = x.to_team_id
        left join owners ot on ot.owner_id = tt.owner_id
        left join teams ft on ft.team_id = x.from_team_id
        left join owners ofr on ofr.owner_id = ft.owner_id
        where x.season_year = %s and x.occurred_raw = (
            select occurred_raw from transactions
            where season_year = %s """ + MOVE_ORDER_DESC + """ limit 1)
        """ + MOVE_ORDER_DESC, (season, season))
    latest_when, latest_said = latest_move_said(latest)

    ctx = {"years": years, "season": season, "text": text, "trades": trades,
           "previewed": previewed, "stored": stored["n"],
           "newest_stored": stored["newest"],
           "latest_when": latest_when, "latest_said": latest_said,
           "ready": [], "known": [],
           "unresolved": [], "puzzles": [], "wanted": [], "flow": None}
    if not text.strip() and not trades.strip():
        return ctx

    # Two boxes, each parsed as the thing it is meant to hold. A block of the
    # wrong shape is reported rather than reinterpreted, which is the point of
    # keeping them apart.
    moves, puzzles = [], []
    for source, expect in ((text, "adds"), (trades, "trades")):
        if source.strip():
            got, odd = txn.parse(source, season, expect)
            moves += got
            puzzles += odd
    ready, known, unresolved, wanted = txn.resolve(
        moves, teams, players, existing, season)
    ctx.update({"ready": ready, "known": known, "unresolved": unresolved,
                "puzzles": puzzles,
                "wanted": sorted(wanted.values()),
                "flow": txn.continuity(ready, known, stored["newest"])})
    return ctx


@app.get("/admin/transactions", response_class=HTMLResponse)
def admin_transactions(request: Request, season: int = 0, msg: str = "",
                       error: str = ""):
    """Paste what Yahoo shows; the page works out what is new.

    Yahoo pages its transaction log at twenty-five, so pasting a whole season
    late on is a chore nobody would keep up. Pasting the visible page every
    week is not, and the overlap between one paste and the next is what makes
    it safe: a row already stored is recognised and left alone.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"] if years else 0
        ctx = transaction_context(conn, season)
    return templates.TemplateResponse(request=request,
                                      name="admin_transactions.html", context=ctx)


@app.post("/admin/transactions")
async def admin_transactions_post(request: Request):
    """Look at it, then write it. Never one without the other.

    Preview re-reads the paste rather than carrying a parsed payload, because
    parsing is deterministic: the same text gives the same rows, and what is
    applied is what was on the screen.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    text = form.get("text") or ""
    trades = form.get("trades") or ""
    apply_it = form.get("action") == "apply"

    with get_db() as conn:
        ctx = transaction_context(conn, season, text, trades, previewed=True)

        if not apply_it:
            return templates.TemplateResponse(
                request=request, name="admin_transactions.html", context=ctx)

        # The four things that stop a write, each of which the preview has
        # already shown. They are separate so the page can say which one.
        stop = ""
        if not ctx["ready"]:
            stop = "Nothing new in that paste."
        elif ctx["unresolved"]:
            stop = ("%d move%s names a team the league does not have. Fix the "
                    "team name first." % (len(ctx["unresolved"]),
                                          "" if len(ctx["unresolved"]) == 1 else "s"))
        elif ctx["wanted"] and not form.get("make_players"):
            stop = "Tick the box to create the players that are new."
        elif ctx["puzzles"] and not form.get("skip_puzzles"):
            stop = "Tick the box to go ahead without the blocks that made no sense."
        elif ctx["flow"] and ctx["flow"]["state"] == "gap" and not form.get("accept_gap"):
            stop = ("There is a gap between this paste and what is stored. "
                    "Scroll back a page and paste more, or tick the box.")
        if stop:
            ctx["stop"] = stop
            return templates.TemplateResponse(
                request=request, name="admin_transactions.html",
                context=ctx, status_code=400)

        made = 0
        with conn.cursor() as cur:
            # New players first: the rows about to be written point at them.
            if ctx["wanted"]:
                for name, position in ctx["wanted"]:
                    cur.execute("""
                        insert into players (full_name, position)
                        values (%s, %s) returning player_id
                    """, (name, position))
                    made += 1
                players = {}
                for r in query(conn, "select player_id, full_name from players"):
                    players.setdefault(txn.norm(r["full_name"]), r["player_id"])
                for row in ctx["ready"]:
                    if row["player_id"] is None:
                        row["player_id"] = players.get(txn.norm(row["player"]))

            # on conflict: the unique index is the real guard, and two
            # people pasting the same page at once should be a no-op rather
            # than an error page.
            cur.executemany("""
                insert into transactions
                    (season_year, kind, method, faab_amount, player_id,
                     to_team_id, from_team_id, occurred_on, occurred_raw)
                values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                on conflict do nothing
            """, [(season, r["kind"], r["method"], r["faab"], r["player_id"],
                   r["to_team_id"], r["from_team_id"], r["on"], r["date"])
                  for r in ctx["ready"]])
        conn.commit()

        # The Sellsword and Traffic in Men count a season's moves, and Master
        # of Coin and Master of Whisperers count every season's, so a load of
        # transactions is exactly the thing that can change who holds them.
        # Entering a week's scores has recomputed crests since it was built;
        # this is the same recompute for the same reason.
        #
        # Every completed season from this one on, not just this one: the two
        # career titles are cumulative, so adding a trade to 2022 moves what
        # the count stood at when 2023 and 2024 closed as well.
        #
        # A failure here must not lose the transactions, which are committed
        # above. It is reported instead, and scripts/award_crests.py --apply
        # is the fix.
        crested = ""
        try:
            crestrules.recompute_market(conn, [r["season_year"] for r in query(
                conn, "select season_year from seasons order by season_year")])
        except Exception:
            log.exception("crest recompute failed after loading %s transactions",
                          season)
            crested = " The crests could not be recomputed."
        # The two career titles this moves are held crests, so the rings go
        # with them. See the score-entry call for why this sits outside the
        # except rather than in the success path.
        bust_owner_caches()

    told = "%d transaction%s stored" % (len(ctx["ready"]),
                                        "" if len(ctx["ready"]) == 1 else "s")
    if made:
        told += ", %d new player%s created" % (made, "" if made == 1 else "s")
    return RedirectResponse(
        url="/admin/transactions?season=%d&msg=%s"
            % (season, quote(told + "." + crested)),
        status_code=303)


# ----------------------------------------------------------------- draft board

def draft_context(conn, season, text="", previewed=False, positions=None):
    """The board as pasted, checked against the season it claims to be."""
    years = query(conn, "select season_year from seasons order by season_year desc")
    teams = {draftboard.norm(r["team_name"]): r["team_id"] for r in query(conn, """
        select team_id, team_name from teams where season_year = %s
    """, (season,))}
    players = {}
    for r in query(conn, "select player_id, full_name from players"):
        players.setdefault(draftboard.norm(r["full_name"]), r["player_id"])
    stored = query(conn, """
        select count(*) as n, count(*) filter (where is_keeper) as kept,
               max(round) as rounds
        from draft_picks where season_year = %s
    """, (season,))[0]

    ctx = {"years": years, "season": season, "text": text,
           "previewed": previewed, "stored": stored["n"],
           "stored_kept": stored["kept"], "stored_rounds": stored["rounds"],
           "picks": [], "puzzles": [], "problems": [], "wanted": [],
           "rounds": [], "positions": positions or {},
           "choices": draftboard.POSITIONS}
    if not text.strip():
        return ctx

    picks, puzzles = draftboard.parse(text)
    problems = draftboard.check(picks, teams,
                                {"year": season, "count": len(teams)})
    rows, wanted = draftboard.resolve(picks, teams, players)
    # Laid out round by round, the way a board is read.
    by_round = {}
    for r in rows:
        by_round.setdefault(r["round"], []).append(r)
    ctx.update({"picks": rows, "puzzles": puzzles, "problems": problems,
                "wanted": wanted,
                "rounds": [(n, sorted(by_round[n], key=lambda p: p["pick"]))
                           for n in sorted(by_round)]})
    return ctx


# occurred_on is a date and the time lives only in occurred_raw, so two moves
# on one day fall back to transaction_id -- which is the order they were
# pasted in, not the order they happened. 341 dates carry more than one move
# and their order decides who holds a player: Niall dropped Jameson Williams
# at 10:43 and signed him back at 10:51 on the same morning, and read the
# wrong way round that leaves him off a roster he was on.
# And newest first, for reading. Same reason: the log groups moves by the
# moment they happened, so two on one day have to be in the order they
# happened or a drop appears above the add that made room for it.
MOVE_ORDER_DESC = ("order by occurred_on desc, "
                   "to_timestamp(split_part(occurred_raw, ', ', 2), 'HH12:MI am')::time desc, "
                   "transaction_id desc")

MOVE_ORDER = ("order by occurred_on, "
              "to_timestamp(split_part(occurred_raw, ', ', 2), 'HH12:MI am')::time, "
              "transaction_id")


POSITION_ORDER = {p: i for i, p in
                  enumerate(("QB", "RB", "WR", "TE", "K", "DEF"))}


# --------------------------------------------------------------- the vote

def poll_for(conn, season=None):
    """The poll for a season, or the one that is open if no season is named."""
    if season:
        rows = query(conn, """
            select * from crest_polls where season_year = %s
        """, (season,))
    else:
        rows = query(conn, """
            select * from crest_polls
            order by (closed_at is null and closes_at > now()) desc,
                     season_year desc limit 1
        """)
    return rows[0] if rows else None


def assembly_years(conn, owner_id):
    """Every assembly, newest first, whether it is sitting, and whether this
    manager has spoken at it.

    One rule in one place. The mark in the year picker and the season a vote
    sends you to next are the same question asked twice, and they would be
    worth disagreeing about if they were worked out separately.

    Spoken means a vote of theirs exists on that poll, not that they answered
    all four. A manager who deliberately leaves an honour blank has still
    had their say, and anything stricter would send them back to the same
    ballot every time they voted anywhere else.
    """
    return query(conn, """
        select p.season_year, p.poll_id,
               (p.closed_at is null and p.opens_at <= now()
                and p.closes_at > now()) as sitting,
               exists (select 1 from crest_votes v
                       where v.poll_id = p.poll_id
                         and v.owner_id = %s) as spoken
        from crest_polls p
        order by p.season_year desc
    """, (owner_id or 0,))


def poll_state(poll):
    """Where an assembly is: scheduled, sitting, risen, or nothing at all.

    One rule asked in one place, so the page, the badge and the post can
    never disagree about whether a vote is open.
    """
    if not poll:
        return "none"
    now = datetime.datetime.now(datetime.timezone.utc)
    if poll["closed_at"] or poll["closes_at"] <= now:
        return "risen"
    if poll["opens_at"] > now:
        return "scheduled"
    return "sitting"


def poll_is_open(poll):
    return poll_state(poll) == "sitting"


def ballot_state(conn, poll, owner_id):
    """Per honour: how many candidates there are, what this manager said, and
    whether the ballot has grown since they said it.

    The ballot is live. Five of 2025's Red Week candidates only exist after
    the playoffs, and Legend of the Choosing has none until the final rosters
    are in. A vote cast early is still a vote -- nobody is made to change it --
    but they are told there is more to look at.
    """
    def q(sql, p=()):
        return query(conn, sql, p)
    ballots = honours.ballots(q, poll["season_year"])
    mine = {r["crest_id"]: r for r in query(conn, """
        select crest_id, candidate, ballot_seen from crest_votes
        where poll_id = %s and owner_id = %s
    """, (poll["poll_id"], owner_id or 0))}
    crests = query(conn, """
        select crest_id, code, name, description from crests
        where active and award_mode = 'manual' order by sort_order
    """)
    out = []
    for c in crests:
        options = ballots.get(c["code"], [])
        vote = mine.get(c["crest_id"])
        here = {o["candidate"] for o in options}
        out.append(dict(
            c, options=options, count=len(options),
            chosen=vote["candidate"] if vote else None,
            # A candidate that has left the ballot -- traded away, or moved
            # so he no longer counts as held all year -- is an abstention.
            # The vote stays; it simply stops counting for anybody.
            lapsed=bool(vote and vote["candidate"] not in here),
            grown=bool(vote and vote["ballot_seen"] is not None
                       and len(options) > vote["ballot_seen"])))
    return out, ballots


def poll_result(conn, poll):
    """Every honour's count, most votes first, and whether it ties.

    A vote for a candidate that has since left the ballot does not count. The
    ballot is live while the assembly sits, and a late pick can stop being one
    -- traded in week sixteen, and he was no longer held all year. The vote
    stays on the record and becomes an abstention rather than being deleted or
    quietly counted for somebody who is no longer eligible.

    The tie is reported rather than resolved: awarding is still the manual
    grant, and a tie is exactly the thing a commissioner is for.
    """
    def q(sql, p=()):
        return query(conn, sql, p)
    live = honours.ballots(q, poll["season_year"])
    codes = {r["crest_id"]: r["code"] for r in query(conn, """
        select crest_id, code from crests where award_mode = 'manual'
    """)}
    standing = {cid: {o["candidate"] for o in live.get(code, [])}
                for cid, code in codes.items()}

    rows = query(conn, """
        select v.crest_id, v.candidate, v.detail, v.choice_owner_id,
               count(*) as votes, o.username
        from crest_votes v
        join owners o on o.owner_id = v.choice_owner_id
        where v.poll_id = %s
        group by v.crest_id, v.candidate, v.detail, v.choice_owner_id, o.username
        order by count(*) desc, o.username
    """, (poll["poll_id"],))

    out, lapsed = {}, {}
    for r in rows:
        here = standing.get(r["crest_id"])
        if here is not None and r["candidate"] not in here:
            lapsed[r["crest_id"]] = lapsed.get(r["crest_id"], 0) + r["votes"]
            continue
        out.setdefault(r["crest_id"], []).append(r)

    for crest_id, tally in out.items():
        top = tally[0]["votes"]
        for r in tally:
            r["winner"] = r["votes"] == top
        # A tie only matters at the top.
        out[crest_id] = {"tally": tally,
                         "tied": sum(1 for r in tally if r["votes"] == top) > 1,
                         "abstained": lapsed.get(crest_id, 0)}
    for crest_id, n in lapsed.items():
        if crest_id not in out:
            out[crest_id] = {"tally": [], "tied": False, "abstained": n}
    return out


@app.get("/assembly", response_class=HTMLResponse)
def assembly_page(request: Request, season: int = 0, msg: str = "", error: str = ""):
    """The four honours nobody can earn, put to the twelve people who hold
    opinions about them.

    One ballot, four questions, one vote each. The ballots are built from the
    season rather than nominated, because the candidates are already known:
    the twelve team names, the twelve managers, each side of each trade, and
    every defeat by four points or fewer.
    """
    me = request.session.get("owner_id")
    with get_db() as conn:
        # Only the seasons that have an assembly. More than one can sit at
        # once -- the league opened four the week the page went live -- and
        # without this list the page showed whichever poll_for picked and
        # the other three were reachable only by typing ?season= by hand.
        years = assembly_years(conn, me)
        poll = poll_for(conn, season or None)
        # Motions are read before the honours poll is looked for, and handed
        # to both paths out of this route. A motion belongs to the league
        # rather than to a season, so a year with no assembly called -- or a
        # ?season= pointing somewhere quiet -- must not hide a live vote.
        motions = sitting_motions(conn, me)
        if not poll:
            return templates.TemplateResponse(
                request=request, name="assembly.html",
                context={"poll": None, "open": False, "ballots": {},
                         "crests": [], "mine": {}, "result": {},
                         "turnout": 0, "voters": 0, "motions": motions,
                         "years": years, "season": season})

        rows, ballots = ballot_state(conn, poll, me)
        mine = {r["crest_id"]: r["chosen"] for r in rows if r["chosen"]}
        voters = query(conn, """
            select count(distinct owner_id) as n from crest_votes
            where poll_id = %s
        """, (poll["poll_id"],))[0]["n"]
        seats = query(conn, """
            select count(*) as n from teams where season_year = %s
        """, (poll["season_year"],))[0]["n"]

        live = poll_is_open(poll)

    return templates.TemplateResponse(
        request=request, name="assembly.html",
        context={"poll": poll, "open": live, "state": poll_state(poll),
                 "ballots": ballots, "crests": rows, "mine": mine,
                 "voters": voters, "seats": seats, "motions": motions,
                 "years": years, "season": poll["season_year"],
                 "msg": msg, "error": error})


@app.post("/assembly")
async def assembly_vote(request: Request):
    """One vote each per honour, changeable until the poll closes."""
    me = request.session.get("owner_id")
    if not me:
        raise HTTPException(status_code=403, detail="Sign in to vote")
    from urllib.parse import quote
    form = await request.form()

    with get_db() as conn:
        poll = poll_for(conn, int(form.get("season") or 0) or None)
        if not poll_is_open(poll):
            return RedirectResponse(
                url="/assembly?error=" + quote("That vote is closed."),
                status_code=303)

        def q(sql, p=()):
            return query(conn, sql, p)
        ballots = honours.ballots(q, poll["season_year"])
        crests = query(conn, """
            select crest_id, code from crests
            where active and award_mode = 'manual'
        """)

        cast = 0
        with conn.cursor() as cur:
            for c in crests:
                picked = form.get("crest_%d" % c["crest_id"])
                if not picked:
                    continue
                # The candidate has to be on the ballot it claims to be on.
                # The form came through a browser, and a vote for something
                # nobody could see would be a crest granted out of nowhere.
                found = next((b for b in ballots.get(c["code"], [])
                              if b["candidate"] == picked), None)
                if not found:
                    continue
                cur.execute("""
                    insert into crest_votes
                        (poll_id, crest_id, owner_id, choice_owner_id,
                         candidate, detail, ballot_seen)
                    values (%s, %s, %s, %s, %s, %s, %s)
                    on conflict (poll_id, crest_id, owner_id) do update
                       set choice_owner_id = excluded.choice_owner_id,
                           candidate = excluded.candidate,
                           detail = excluded.detail,
                           ballot_seen = excluded.ballot_seen,
                           cast_at = now()
                """, (poll["poll_id"], c["crest_id"], me,
                      found["owner_id"], found["candidate"], found["detail"],
                      len(ballots.get(c["code"], []))))
                cast += 1
        conn.commit()

        # Where to go next, worked out after the commit so the season just
        # voted on counts as spoken. Four assemblies can sit at once and the
        # league is being asked for all of them at once, so a vote lands on
        # the newest one still waiting on this manager rather than back on
        # the one they have just finished. When none is waiting it is the
        # newest, which is the page they would have got anyway.
        years = assembly_years(conn, me)
        waiting = next((y for y in years if y["sitting"] and not y["spoken"]), None)
        goto = (waiting or years[0])["season_year"] if years else poll["season_year"]

    told = "%d vote%s recorded. Change them any time before it closes." % (
        cast, "" if cast == 1 else "s")
    if goto != poll["season_year"]:
        told += " %d is still waiting on you." % goto
    return RedirectResponse(url="/assembly?season=%d&msg=%s" % (goto, quote(told)),
                            status_code=303)


@app.post("/assembly/motion")
async def assembly_motion_vote(request: Request):
    """One vote each on a motion, changeable or withdrawable while it sits.

    Taking a vote back deletes the row rather than storing a fourth choice.
    Abstaining is a thing a manager says and counts toward the quorum;
    saying nothing is the absence of that, and the two must not be the same
    value in a column that the quorum is counted from.
    """
    me = request.session.get("owner_id")
    if not me:
        raise HTTPException(status_code=403, detail="Sign in to vote")
    from urllib.parse import quote
    form = await request.form()
    motion_id = int(form["motion_id"])
    choice = (form.get("choice") or "").strip()

    def back(msg=None, error=None):
        if error:
            return RedirectResponse(url="/assembly?error=" + quote(error),
                                    status_code=303)
        return RedirectResponse(url="/assembly?msg=" + quote(msg or ""),
                                status_code=303)

    if choice not in ("for", "against", "abstain", "none"):
        return back(error="That is not a way to vote on a motion.")

    with get_db() as conn:
        rows = query(conn, "select * from motions where motion_id = %s",
                     (motion_id,))
        if not rows:
            return back(error="No such motion.")
        m = rows[0]
        poll = query(conn, "select * from motion_polls where poll_id = %s",
                     (m["poll_id"],))[0]
        state = motion_state(m, poll)
        if state != "sitting":
            return back(error="That vote %s, so nothing more can be said on "
                              "it." % {"scheduled": "has not opened yet",
                                       "risen": "has risen",
                                       "withdrawn": "was withdrawn",
                                       "decided": "has been proclaimed"}
                              .get(state, "is not open"))
        ensure_motion_electors(conn, poll)
        if not query(conn, """
            select 1 from motion_electors
             where poll_id = %s and owner_id = %s
        """, (poll["poll_id"], me)):
            # Both composite foreign keys would refuse the insert anyway.
            # This is here to say why rather than show a database error.
            return back(error="Only the managers who fielded a team in %d "
                              "vote on these." % elector_season(poll))
        with conn.cursor() as cur:
            if choice == "none":
                cur.execute("""
                    delete from motion_votes
                     where motion_id = %s and owner_id = %s
                """, (motion_id, me))
                told = "Your vote on %s is taken back." % m["title"]
            else:
                cur.execute("""
                    insert into motion_votes (motion_id, poll_id, owner_id,
                                              choice)
                    values (%s, %s, %s, %s)
                    on conflict (motion_id, owner_id) do update
                       set choice = excluded.choice, cast_at = now()
                """, (motion_id, poll["poll_id"], me, choice))
                told = "You voted %s on %s." % (choice, m["title"])
        conn.commit()
    return back(told)


@app.get("/assembly/proclamations", response_class=HTMLResponse)
def proclamations_page(request: Request, season: int = 0):
    """What the assembly decided, once it has decided it.

    Counts only. Who voted for what is nobody's business but theirs -- the
    point of a secret ballot is that a manager can say the truth about a
    friend's team name.
    """
    with get_db() as conn:
        years = [r["season_year"] for r in query(conn, """
            select season_year from crest_polls
            where closed_at is not null or closes_at <= now()
            order by season_year desc
        """)]
        # Read before the honours years are checked and handed to both ways
        # out, for the same reason /assembly does it: a motion belongs to the
        # league, so a year with no assembly must not hide what was decided.
        motions = decided_motions(conn)
        if not years:
            return templates.TemplateResponse(
                request=request, name="proclamations.html",
                context={"years": [], "season": 0, "poll": None,
                         "crests": [], "result": {}, "held": {}, "voters": 0,
                         "motions": motions})
        if season not in years:
            season = years[0]
        poll = poll_for(conn, season)
        crests = query(conn, """
            select crest_id, code, name, description from crests
            where active and award_mode = 'manual' order by sort_order
        """)
        result = poll_result(conn, poll)
        voters = query(conn, """
            select count(distinct owner_id) as n from crest_votes
            where poll_id = %s
        """, (poll["poll_id"],))[0]["n"]
        # What was actually granted, which is the vote made real. Until the
        # commissioner confirms, the count is a result and not yet an honour.
        held = {r["crest_id"]: r for r in query(conn, """
            select oc.crest_id, oc.detail, o.username
            from owner_crests oc join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %s
        """, (season,))}

    return templates.TemplateResponse(
        request=request, name="proclamations.html",
        context={"years": years, "season": season, "poll": poll,
                 "crests": crests, "result": result, "held": held,
                 "voters": voters, "motions": motions})


@app.get("/rosters", response_class=HTMLResponse)
def rosters_page(request: Request, season: int = 0, who: str = ""):
    """Who holds whom, worked out where it can be and stored where it cannot.

    From 2026 a roster is the draft with every move since applied to it. The
    seasons before that were loaded as adds with no drops, so applying them
    would only ever add -- those show the end-of-season snapshot instead, and
    the page says which of the two it is looking at.
    """
    with get_db() as conn:
        years = [r["season_year"] for r in query(conn, """
            select season_year from seasons order by season_year desc
        """)]
        if season not in years:
            season = years[0] if years else 0

        snapshot = query(conn, """
            select r.team_id, r.player_id, r.acquired,
                   p.full_name, p.position
            from rosters r join players p on p.player_id = r.player_id
            where r.season_year = %s
        """, (season,))
        picks = query(conn, """
            select d.team_id, d.player_id, d.round, d.is_keeper,
                   p.full_name, p.position
            from draft_picks d
            left join players p on p.player_id = d.player_id
            where d.season_year = %s order by d.round, d.pick_in_round
        """, (season,))
        moves = query(conn, """
            select x.kind, x.player_id, x.to_team_id, x.occurred_on,
                   p.full_name, p.position
            from transactions x join players p on p.player_id = x.player_id
            where x.season_year = %s """ + MOVE_ORDER, (season,))
        sides = query(conn, """
            select t.team_id, t.team_name, o.username
            from teams t join owners o on o.owner_id = t.owner_id
            where t.season_year = %s order by o.username
        """, (season,))

    # The snapshot is the record where there is one. Deriving needs a draft
    # and moves of its own, and without either there is nothing honest to show.
    if snapshot:
        source = "snapshot"
        squads = {}
        for r in snapshot:
            squads.setdefault(r["team_id"], []).append(
                {"player_id": r["player_id"], "full_name": r["full_name"],
                 "position": r["position"], "how": r["acquired"] or "",
                 "round": None, "when": None})
    elif picks and moves:
        source = "derived"
        squads = rosterrules.derive(picks, moves)
    else:
        source = "none"
        squads = {}

    # One squad at a time, or all twelve. Naming one narrows the page rather
    # than changing it: the same rosters, read at a size meant for reading
    # instead of for comparing.
    #
    # Your own squad is the default, because the question people come here
    # with is nearly always about their own players -- "all" is the way to ask
    # for the grid, so a bare /rosters is not ambiguous between the two. A
    # manager with no team that season, retired or not yet joined, falls back
    # to the grid rather than an empty page.
    mine = request.session.get("username") or ""
    if not who:
        who = mine if any(s["username"].lower() == mine.lower()
                          for s in sides) else "all"
    one = (None if who.lower() == "all" else
           next((s for s in sides if s["username"].lower() == who.lower()), None))
    if not one:
        who = "all"

    # What each of them would cost to keep next season, for whichever squads
    # are on screen. On the grid it was first tried as a fourth column beside
    # the name and failed for want of width; it reads as a line of its own
    # under each player, where the card has room it was not using.
    #
    # The rule is keeper_outlook in the database, the same one
    # keeper_eligibility calls -- that view reads `rosters`, the end-of-season
    # snapshot, which does not exist for a season being played, so the roster
    # goes to the rule rather than the rule being written out again here.
    outlook = {}
    shown = ([squads.get(one["team_id"], [])] if one
             else list(squads.values()))
    rostered = [r for t in shown for r in t]
    if rostered:
        ids = [r["player_id"] for r in rostered]
        with get_db() as conn:
            if source == "snapshot":
                # A finished season already has its basis worked out, by the
                # same view keeper_eligibility reads. Deriving it again from
                # the draft would be a second opinion on a settled question --
                # and the snapshot carries no round to derive it from.
                stored = {r["player_id"]: r["basis_round"] for r in query(conn, """
                    select player_id, basis_round from keeper_cost_basis
                    where season_year = %s and player_id = any(%s)
                """, (season, ids))}
                basis = [(r["player_id"], stored.get(r["player_id"]))
                         for r in rostered]
            else:
                # 13 for anyone picked up off waivers or free agency at any
                # point this season, their draft round otherwise. A trade
                # carries the basis with the player, so a drafted-then-traded
                # player keeps his round -- which falls out of asking only
                # whether an add exists.
                added = {r["player_id"] for r in query(conn, """
                    select distinct player_id from transactions
                    where season_year = %s and kind = 'add' and player_id = any(%s)
                """, (season, ids))}
                basis = [(r["player_id"],
                          13 if r["player_id"] in added else r["round"])
                         for r in rostered]
            # A player with no draft round and no add has nothing honest to be
            # priced at, so he is left out and the column says so rather than
            # guessing 13.
            basis = [(pid, b) for pid, b in basis if b is not None]
            if basis:
                # One round trip rather than one per player. Twelve squads is
                # about 170 of them and Neon is far enough away for that to
                # be the difference between a page and a wait.
                outlook = {r["player_id"]: r for r in query(conn, """
                    select v.player_id, o.*
                    from unnest(%s::int[], %s::int[]) as v(player_id, basis)
                    cross join lateral
                         keeper_outlook(v.player_id, %s, v.basis) o
                """, ([p for p, _ in basis], [b for _, b in basis], season + 1))}

    for team in squads.values():
        for r in team:
            r["keep"] = outlook.get(r["player_id"])
        team.sort(key=lambda r: (POSITION_ORDER.get(r["position"], 9),
                                 r["full_name"] or ""))

    return templates.TemplateResponse(
        request=request, name="rosters.html",
        context={"years": years, "season": season, "source": source,
                 "sides": sides, "squads": squads, "who": who, "one": one,
                 "moves": len(moves), "picks": len(picks),
                 "next_season": season + 1})


# The playoff rounds a week can hold, most significant first. A week's label
# is the best game in it: week sixteen has two semifinals and a fifth-place
# game, and it is the semifinals.
ROUND_NAMES = [("championship", "The final"),
               ("semifinal", "Semifinals"),
               ("quarterfinal", "Quarterfinals")]

# The same three, in the order they are played, for a season whose bracket
# nobody has drawn yet. The schedule generator lays out fourteen weeks and
# stops; the bracket is drawn afterwards, off the final table. So a season in
# October has fixtures to week fourteen and nothing after it, and a calendar
# built only from fixtures showed a year that ends before the playoffs.
#
# They are as certain as anything here -- the bracket is identical every year
# -- but certain is not the same as drawn, so they are marked as expected the
# way the assembly's window is.
EXPECTED_ROUNDS = ["Quarterfinals", "Semifinals", "The final"]


@app.get("/calendar", response_class=HTMLResponse)
def league_calendar(request: Request, season: int = 0):
    """The shape of a league year: when everything is, in one place.

    It exists so that nobody can say they did not know a keeper window had
    opened. Every date on it is already in the database somewhere -- the
    windows on /admin/keepers, the assembly on /admin/crests -- and every one
    of those is an admin page most of the league never opens.

    It owns nothing. The dates that gate a form stay in the tables that
    enforce them, because poll_state is the single rule for whether an
    assembly is sitting and keeper submission is refused against its own
    window; a calendar that held copies would be a second answer to a
    question that already has one. What it adds is arithmetic: given the
    Sunday week one falls on, every week of the season follows, and so does
    which week any date lands in.
    """
    with get_db() as conn:
        years = [r["season_year"] for r in nav_seasons()]
        if season not in years:
            season = years[0] if years else 0

        row = query(conn, """
            select week_one_sunday, trade_deadline, draft_at, is_complete
            from seasons where season_year = %s
        """, (season,))
        row = row[0] if row else {"week_one_sunday": None,
                                  "trade_deadline": None, "draft_at": None,
                                  "is_complete": False}
        anchor = row["week_one_sunday"]

        # Which week today is, asked of the one thing that knows. Not the same
        # question the season page answers: that one opens on the week being
        # played, which it reads off the scores, because a week with no result
        # in it is still the week being played. This is a calendar and answers
        # from the date.
        now_week = query(conn, """
            select league_week(%s, current_date) as w
        """, (season,))[0]["w"]
        deadline_week = query(conn, """
            select league_week(%s, %s::date) as w
        """, (season, row["trade_deadline"]))[0]["w"]

        # Rivalry week is the week where every game is a rival meeting, read
        # off the fixtures rather than pinned to week ten -- the schedule
        # generator puts it there, but the pre-2026 schedules came from Yahoo
        # and know nothing about rivalries. The same rule the season page uses.
        fixtures = query(conn, """
            select m.week, count(*) as games,
                   count(*) filter (where rv.owner_id is not null) as rival_games,
                   array_agg(distinct m.game_type) as kinds,
                   count(*) filter (where m.team_a_points is not null) as scored
              from matchups m
              join teams ta on ta.team_id = m.team_a_id
              left join teams tb on tb.team_id = m.team_b_id
              left join rivalries rv on rv.season_year = m.season_year
                                    and rv.owner_id = ta.owner_id
                                    and rv.rival_owner_id = tb.owner_id
             where m.season_year = %s
             group by m.week order by m.week
        """, (season,))

        weeks = []
        for f in fixtures:
            kinds = set(f["kinds"] or [])
            label = next((name for code, name in ROUND_NAMES if code in kinds), "")
            sunday = (anchor + datetime.timedelta(days=7 * (f["week"] - 1))
                      if anchor else None)
            weeks.append({
                "week": f["week"],
                "sunday": sunday,
                # A week runs from the Tuesday before its Sunday to the Monday
                # after, which is where the waivers clear and where a fantasy
                # week ends.
                "opens": sunday - datetime.timedelta(days=5) if sunday else None,
                "closes": sunday + datetime.timedelta(days=1) if sunday else None,
                "games": f["games"],
                "rivalry": f["games"] > 1 and f["rival_games"] == f["games"],
                "label": label,
                "played": f["scored"] and f["scored"] == f["games"],
                "part": f["scored"] and f["scored"] < f["games"],
                "now": f["week"] == now_week,
                "expected": False,
            })

        # The playoff weeks, when the season has a full regular season drawn
        # and nothing after it. Not for a half-drawn schedule: three playoff
        # weeks under a season that stops at week five would be describing a
        # year nobody has planned.
        have = {w["week"] for w in weeks}
        if anchor and have and max(have) >= honours.REGULAR_WEEKS:
            for i, name in enumerate(EXPECTED_ROUNDS):
                n = honours.REGULAR_WEEKS + 1 + i
                if n in have:
                    continue
                sunday = anchor + datetime.timedelta(days=7 * (n - 1))
                weeks.append({
                    "week": n, "sunday": sunday,
                    "opens": sunday - datetime.timedelta(days=5),
                    "closes": sunday + datetime.timedelta(days=1),
                    "games": 0, "rivalry": False, "label": name,
                    "played": False, "part": False,
                    "now": n == now_week, "expected": True,
                })
            weeks.sort(key=lambda w: w["week"])

        # The choosing and the assembly. Read, never written here.
        windows = query(conn, """
            select phase, opens_at, closes_at, resolved_at
            from keeper_windows where season_year = %s order by phase
        """, (season,))
        polls = query(conn, """
            select poll_id, opens_at, closes_at, closed_at
            from crest_polls where season_year = %s order by opens_at
        """, (season,))
        polls = [dict(p, state=poll_state(p)) for p in polls]

        # The rule-change vote, on the calendar of the season it sets the
        # rules for. It runs in the off-season before that season, so it
        # sorts in ahead of week one and reads as what it is: before this
        # year started, the league changed these.
        #
        # Matched on effective_season rather than on dates. The window is
        # the one thing here that deliberately belongs to a year it does not
        # happen in, and asking "which season's rules did this decide" is
        # the question that has an answer.
        rulevote = query(conn, """
            select poll_id, opens_at, closes_at, closed_at, quorum
            from motion_polls where effective_season = %s
        """, (season,))
        rulevote = [dict(r, state=poll_state(r)) for r in rulevote]

    # Everything the year is made of, in the order it happens, as one table.
    # A section each was a heading and three lines under it, three times over,
    # for dates that all answer the same question -- when is it -- and the
    # answer reads better in a column than in a paragraph.
    shape = []

    def at(when, what, said, state="", soft=False):
        """One row, keyed by the day it falls on so the table can be sorted.

        A keeper window is a timestamp and the rest are dates. Sorting wants
        one kind, so the key is the league's own date either way: the day the
        league would say it happened on, rather than the day GMT would.
        """
        day = (when.astimezone(LEAGUE_TZ).date()
               if hasattr(when, "astimezone") else when)
        # The year, when it is not the season's own. The assemblies for
        # 2022-2025 are sitting now, in 2026, and "Fri Sep 18" under a 2025
        # heading reads as September 2025 -- which is a year out and looks
        # like a bug rather than the truth about when the league got round
        # to voting.
        shape.append({"day": day, "what": what, "when": said,
                      "year": day.year if day.year != season else None,
                      "state": state, "soft": soft})

    def span(a, b):
        """Two moments on one line, the date said once if they share it.

        A keeper round is hours rather than days, so "Thu 17 Sep, 5:30am to
        9:30am" beats naming Thursday twice.
        """
        if a.astimezone(LEAGUE_TZ).date() == b.astimezone(LEAGUE_TZ).date():
            return "%s, %s \u2013 %s" % (day_month(a.astimezone(LEAGUE_TZ).date()),
                                         league_clock(a), league_clock(b))
        return "%s \u2013 %s" % (league_hour(a), league_hour(b))

    if row["draft_at"]:
        # The hour said, because it is the one thing here people turn up to.
        at(row["draft_at"], "Draft day", league_hour(row["draft_at"]))
    if anchor:
        at(anchor, "Week one", day_month(anchor))
    for w in windows:
        at(w["opens_at"], "Keeper round %s" % w["phase"],
           span(w["opens_at"], w["closes_at"]),
           "resolved" if w["resolved_at"] else "")
    if row["trade_deadline"]:
        at(row["trade_deadline"], "Trading closes",
           day_month(row["trade_deadline"])
           + (", week %d" % deadline_week if deadline_week else ""))
    for p in polls:
        at(p["opens_at"], "The assembly",
           span(p["opens_at"], p["closes_at"]), p["state"])
    for r in rulevote:
        at(r["opens_at"], "Rule changes",
           span(r["opens_at"], r["closes_at"]), r["state"])

    # What to expect, for a season that has not called one yet. The league
    # opens the assembly in the playoffs and runs it a fortnight: the Tuesday
    # week fifteen opens to the Tuesday week seventeen opens. Said as an
    # expectation and marked as one, because a date nobody has set is not a
    # date, and a calendar that cannot tell those apart is worse than one that
    # leaves a gap.
    if anchor and not polls:
        opens = anchor + datetime.timedelta(days=7 * 14 - 5)
        closes = anchor + datetime.timedelta(days=7 * 16 - 5)
        at(opens, "The assembly",
           "%s \u2013 %s" % (day_month(opens), day_month(closes)),
           "expected", soft=True)

    shape.sort(key=lambda r: r["day"])

    return templates.TemplateResponse(
        request=request, name="calendar.html",
        context={"years": years, "season": season, "anchor": anchor,
                 "now_week": now_week, "weeks": weeks, "shape": shape,
                 "finished": row["is_complete"]})


@app.get("/transactions", response_class=HTMLResponse)
def transactions_page(request: Request, season: int = 0, who: str = "",
                     kind: str = ""):
    """Every move of a season, newest first.

    An add and the drop that made room for it arrive as two rows sharing a
    moment and a manager, which is how Yahoo prints them and how they are
    argued about afterwards -- "he cut Doubs for that" is one event, not two.
    So they are put back together here rather than listed apart.
    """
    with get_db() as conn:
        years = [r["season_year"] for r in query(conn, """
            select distinct season_year from transactions order by season_year desc
        """)]
        if not years:
            return templates.TemplateResponse(
                request=request, name="transactions.html",
                context={"years": [], "season": 0, "moves": [], "owners": [],
                         "who": "", "tally": {}})
        if season not in years:
            season = years[0]

        rows = query(conn, """
            select x.kind, x.method, x.faab_amount, x.occurred_on, x.occurred_raw,
                   p.full_name, p.position,
                   ot.username as to_who, ofr.username as from_who
            from transactions x
            join players p on p.player_id = x.player_id
            left join teams tt on tt.team_id = x.to_team_id
            left join owners ot on ot.owner_id = tt.owner_id
            left join teams ft on ft.team_id = x.from_team_id
            left join owners ofr on ofr.owner_id = ft.owner_id
            where x.season_year = %s """ + MOVE_ORDER_DESC, (season,))
        owners = [r["username"] for r in query(conn, """
            select distinct o.username
            from transactions x
            join teams t on t.team_id in (x.to_team_id, x.from_team_id)
            join owners o on o.owner_id = t.owner_id
            where x.season_year = %s order by o.username
        """, (season,))]

    # An add, and the drop that shares its moment and its manager, are one
    # move. Keyed on the raw string Yahoo printed, which carries the minute.
    moves, index = [], {}
    for r in rows:
        whose = r["to_who"] or r["from_who"]
        key = (r["occurred_raw"], whose, r["kind"] == "trade")
        if key not in index:
            index[key] = {"when": r["occurred_on"], "raw": r["occurred_raw"],
                          "who": whose, "trade": r["kind"] == "trade",
                          "in": [], "out": []}
            moves.append(index[key])
        side = "out" if r["kind"] == "drop" else "in"
        index[key][side].append(r)

    def touches(move, name):
        """A trade is filed under whoever received the player, so filtering on
        the manager a move is filed under would hide the half of every trade
        they gave away."""
        low = name.lower()
        if move["who"] and move["who"].lower() == low:
            return True
        return any(low in {(r["to_who"] or "").lower(),
                           (r["from_who"] or "").lower()}
                   for r in move["in"] + move["out"])

    if who:
        moves = [m for m in moves if touches(m, who)]
    # A trade and a waiver claim are different kinds of afternoon, and looking
    # for one through the other is the whole reason to filter. Everything that
    # is not a trade is one bucket: a free agent and a waiver claim differ
    # only in whether anyone else wanted him.
    if kind == "trade":
        moves = [m for m in moves if m["trade"]]
    elif kind == "add":
        moves = [m for m in moves if not m["trade"]]

    tally = {"add": 0, "drop": 0, "trade": 0}
    for r in rows:
        if who and who.lower() not in {(r["to_who"] or "").lower(),
                                       (r["from_who"] or "").lower()}:
            continue
        if kind == "trade" and r["kind"] != "trade":
            continue
        if kind == "add" and r["kind"] == "trade":
            continue
        tally[r["kind"]] = tally.get(r["kind"], 0) + 1
    # Whether the season has drops at all, which is a different question from
    # whether the manager being looked at has any. 2025 was loaded before
    # drops were recorded and has only the few pasted since.
    season_drops = sum(1 for r in rows if r["kind"] == "drop")

    return templates.TemplateResponse(
        request=request, name="transactions.html",
        context={"years": years, "season": season, "moves": moves,
                 "owners": owners, "who": who, "kind": kind, "tally": tally,
                 "season_drops": season_drops,
                 "any_trades": any(r["kind"] == "trade" for r in rows)})


@app.get("/draft-results", response_class=HTMLResponse)
def draft_results(request: Request, season: int = 0):
    """What the draft came to, round by round.

    Draft order is who picks when, draft prep is what to do about it, and this
    is the third thing: what actually happened. It reads draft_picks, which is
    also the source of every keeper cost basis, so a season showing nothing
    here is a season whose keeper prices cannot be worked out.
    """
    with get_db() as conn:
        years = [r["season_year"] for r in query(conn, """
            select distinct season_year from draft_picks order by season_year desc
        """)]
        if not years:
            return templates.TemplateResponse(
                request=request, name="draft_results.html",
                context={"years": [], "season": 0, "rounds": [], "teams": [],
                         "kept": 0})
        if season not in years:
            season = years[0]
        rows = query(conn, """
            select d.round, d.pick_in_round, d.is_keeper,
                   p.full_name, p.position,
                   t.team_name, o.username, o.owner_id
            from draft_picks d
            join teams t on t.team_id = d.team_id
            join owners o on o.owner_id = t.owner_id
            left join players p on p.player_id = d.player_id
            where d.season_year = %s
            order by d.round, d.pick_in_round
        """, (season,))

    by_round, by_team = {}, {}
    for r in rows:
        by_round.setdefault(r["round"], []).append(r)
        by_team.setdefault((r["owner_id"], r["team_name"], r["username"]),
                           []).append(r)
    return templates.TemplateResponse(
        request=request, name="draft_results.html",
        context={"years": years, "season": season,
                 "rounds": [(n, by_round[n]) for n in sorted(by_round)],
                 "teams": sorted(((k, v) for k, v in by_team.items()),
                                 key=lambda kv: kv[0][2]),
                 "kept": sum(1 for r in rows if r["is_keeper"])})


# What the derived roster calls an arrival, in the words rosters.acquired
# allows. A keeper arrived by being drafted, as far as that column cares.
ACQUIRED = {rosterrules.KEPT: "draft", rosterrules.DRAFTED: "draft",
            rosterrules.ADDED: "waiver", rosterrules.TRADED: "trade"}


def roster_key(name):
    """Match a pasted team name against the season's teams."""
    return rosterpaste.strip_icons(name).strip().lower()


def roster_context(conn, season, text="", previewed=False):
    """The paste, and what the record says each roster should be."""
    years = query(conn, "select season_year from seasons order by season_year desc")
    teams = {roster_key(r["team_name"]): r for r in query(conn, """
        select t.team_id, t.team_name, o.username from teams t
        join owners o on o.owner_id = t.owner_id where t.season_year = %s
    """, (season,))}
    players = {}
    for r in query(conn, "select player_id, full_name from players"):
        players.setdefault(txn.norm(r["full_name"]), r["player_id"])
    stored = query(conn, """
        select count(*) as n from rosters where season_year = %s
    """, (season,))[0]["n"]

    ctx = {"years": years, "season": season, "text": text,
           "previewed": previewed, "stored": stored, "squads": [],
           "puzzles": [], "unknown_teams": [], "unknown_players": [],
           "rows": 0, "checks": [], "derived": False}
    if not text.strip():
        return ctx

    squads, puzzles = rosterpaste.parse(text)

    # What the draft and the moves say each roster should be, which is the
    # thing worth comparing against. A season with no moves of its own has
    # nothing to compare and the page says so rather than inventing one.
    picks = query(conn, """
        select team_id, player_id, round, is_keeper from draft_picks
        where season_year = %s order by round, pick_in_round
    """, (season,))
    moves = query(conn, """
        select kind, player_id, to_team_id, occurred_on from transactions
        where season_year = %s """ + MOVE_ORDER, (season,))
    derived = rosterrules.derive(picks, moves) if picks and moves else None
    name_of = {r["player_id"]: r["full_name"]
               for r in query(conn, "select player_id, full_name from players")}

    rows, unknown_teams, unknown_players, checks = 0, [], [], []
    for squad in squads:
        team = teams.get(roster_key(squad["team"]))
        if not team:
            unknown_teams.append(squad["team"])
            continue
        here = []
        for p in squad["players"]:
            pid = players.get(txn.norm(p["name"]))
            if pid is None:
                unknown_players.append(p["name"])
                continue
            here.append(pid)
            rows += 1
        if derived is not None:
            said = {r["player_id"] for r in derived.get(team["team_id"], [])}
            # Two directions, and they mean different things. On the paste and
            # not in the record is a move that was never loaded. In the record
            # and not on the paste is the same gap from the other end -- he
            # left and nothing says so.
            checks.append({
                "who": team["username"], "team": team["team_name"],
                "extra": sorted(name_of.get(p, "?") for p in here if p not in said),
                "absent": sorted(name_of.get(p, "?") for p in said if p not in here),
                "counted": len(here), "expected": len(said)})

    return dict(ctx, squads=squads, puzzles=puzzles, rows=rows,
                unknown_teams=sorted(set(unknown_teams)),
                unknown_players=sorted(set(unknown_players)),
                checks=checks, derived=derived is not None)


def nfl_first_sunday(year):
    """Where the NFL has started every season the league has run: the Sunday
    after the Thursday after Labor Day.

    Offered as the value in the form rather than enforced, because it is a
    pattern and not a law. The admin confirms it against the schedule; the
    point is that nobody has to work out which Sunday it was from nothing.
    """
    labor = datetime.date(year, 9, 1)
    while labor.weekday() != 0:
        labor += datetime.timedelta(days=1)
    return labor + datetime.timedelta(days=6)


def _read_season_dates(form, season):
    """The dates off a season form as {column: value}, or what is wrong.

    Checked here rather than left to the constraints, which answer a bad value
    with a 500 and tell the admin nothing. A Sunday that is not a Sunday is
    the one worth catching: it passes every other kind of validation and then
    moves every week of the year by five days.
    """
    sunday = (form.get("week_one_sunday") or "").strip()
    deadline = (form.get("trade_deadline") or "").strip()
    draft = (form.get("draft_at") or "").strip()

    if not _is_a_date(sunday):
        return None, ("Week one needs a date, as 2027-09-12. "
                      "Got %r." % sunday if sunday else
                      "Week one needs the date of its Sunday.")
    sunday = datetime.date.fromisoformat(sunday)
    if sunday.weekday() != 6:
        return None, ("%s is a %s. Week one is named by its Sunday, and a day "
                      "either side of it shifts every week of the season."
                      % (sunday, sunday.strftime("%A")))
    if sunday.year != season:
        # A 2027 season starting in 2026 is a typo every time.
        return None, ("%s is not in %s." % (sunday, season))

    if not _is_a_date(deadline):
        return None, ("The trade deadline needs a date, as 2027-11-16. "
                      "Got %r." % deadline if deadline else
                      "The trade deadline needs a date.")
    deadline = datetime.date.fromisoformat(deadline)
    if deadline <= sunday:
        return None, ("The trade deadline is %s, which is before the season "
                      "starts." % deadline)

    # The one that is allowed to be missing. A season row is made when the
    # schedule is known and the league has decided its own rules; when the
    # draft will be held is a diary problem that gets settled later, and
    # refusing to create the season over it would be the page insisting on
    # something nobody has yet.
    if draft:
        # A datetime-local, read as league wall-clock the way a keeper window
        # is: the browser sends no zone at all, and Postgres would cast it
        # using the session's, which is GMT. An admin typing 7pm would have
        # set the draft for 3pm and nothing would have said so.
        try:
            draft = league_moment(draft)
        except ValueError:
            return None, ("The draft needs a date and time. Got %r." % draft)
        if draft.astimezone(LEAGUE_TZ).date() >= sunday:
            return None, ("The draft is %s, which is after the season starts."
                          % league_hour(draft))
    return {"week_one_sunday": sunday, "trade_deadline": deadline,
            "draft_at": draft or None}, ""


def _is_a_date(value):
    """A date the way an ISO date reads. fromisoformat rather than a pattern:
    2026-13-45 matches the pattern and is not a date."""
    try:
        datetime.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def adp_context(conn, season, text="", source="", captured="", previewed=False):
    """The paste, and what it would do to the season's draft positions."""
    years = query(conn, "select season_year from seasons order by season_year desc")
    players, defences = {}, {}
    for r in query(conn, "select player_id, full_name, position from players"):
        key = adprules._norm(r["full_name"])
        players.setdefault(key, r["player_id"])
        if r["position"] == "DEF" and key:
            defences.setdefault(key.split()[-1], r["player_id"])
    stored = query(conn, """
        select count(*) as n, max(source) as source, max(captured_on) as captured
        from player_adp where season_year = %s
    """, (season,))[0]
    # What was used last, anywhere, so the two fields do not start empty
    # every year. A list is only comparable with itself, and the source is
    # the thing that says whether it is.
    last = query(conn, """
        select source, captured_on from player_adp
        where source is not null order by captured_on desc nulls last limit 1
    """)

    ctx = {"years": years, "season": season, "text": text,
           "previewed": previewed, "stored": stored["n"],
           "stored_source": stored["source"], "stored_captured": stored["captured"],
           "source": source or stored["source"] or (last[0]["source"] if last else ""),
           "captured": captured or (stored["captured"].isoformat()
                                    if stored["captured"] else
                                    datetime.date.today().isoformat()),
           "rows": [], "unmatched": [], "puzzles": [], "changes": [], "new": 0}
    if not text.strip():
        return ctx

    parsed, puzzles = adprules.parse(text)
    matched, unmatched = adprules.resolve(parsed, players, defences)

    # What each row would do to what is stored, because a second list for a
    # season is the normal case -- positions move all preseason -- and
    # "212 rows" says nothing about whether any of them changed.
    was = {r["player_id"]: float(r["adp"]) for r in query(conn, """
        select player_id, adp from player_adp where season_year = %s
    """, (season,))}
    changes, fresh = [], 0
    for m in matched:
        before = was.get(m["player_id"])
        if before is None:
            fresh += 1
        elif abs(before - m["adp"]) >= 0.05:
            changes.append(dict(m, was=before, moved=m["adp"] - before))
    changes.sort(key=lambda r: -abs(r["moved"]))

    return dict(ctx, rows=matched, unmatched=unmatched, puzzles=puzzles,
                changes=changes, new=fresh)


@app.get("/admin/adp", response_class=HTMLResponse)
def admin_adp(request: Request, season: int = 0):
    """Average draft position for a season, pasted in.

    It is a reference table rather than a record of the league, and it earns
    its place for one reason: a three year contract prices years two and
    three at least(original round, adp round + 2), with the position locked
    at signing. A season with no list is a contract that cannot be priced.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"] if years else 0
        ctx = adp_context(conn, season)
    return templates.TemplateResponse(request=request, name="admin_adp.html",
                                      context=ctx)


@app.post("/admin/adp")
async def admin_adp_post(request: Request):
    """Read it, then write it -- never one without the other."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    text = form.get("text") or ""
    source = (form.get("source") or "").strip()
    captured = (form.get("captured") or "").strip()
    save_it = form.get("action") == "save"

    with get_db() as conn:
        ctx = adp_context(conn, season, text, source, captured, previewed=True)
        if not save_it:
            return templates.TemplateResponse(
                request=request, name="admin_adp.html", context=ctx)

        stop = ""
        if not ctx["rows"]:
            stop = "Nothing to store."
        elif not source:
            stop = ("Name the source. A draft position only means something "
                    "beside the list it came from.")
        elif captured and not _is_a_date(captured):
            stop = "The date it was captured should read as 2026-09-03."
        if stop:
            return templates.TemplateResponse(
                request=request, name="admin_adp.html",
                context=dict(ctx, stop=stop), status_code=400)

        with conn.cursor() as cur:
            for r in ctx["rows"]:
                cur.execute("""
                    insert into player_adp
                        (season_year, player_id, adp, source, captured_on)
                    values (%s, %s, %s, %s, %s)
                    on conflict (season_year, player_id) do update set
                        adp = excluded.adp, source = excluded.source,
                        captured_on = excluded.captured_on
                """, (season, r["player_id"], r["adp"], source,
                      captured or None))
        conn.commit()

    told = "%d draft position%s stored for %d" % (
        len(ctx["rows"]), "" if len(ctx["rows"]) == 1 else "s", season)
    if ctx["unmatched"]:
        told += ", %d name%s the league does not have skipped" % (
            len(ctx["unmatched"]), "" if len(ctx["unmatched"]) == 1 else "s")
    return RedirectResponse(url="/admin/adp?season=%d&msg=%s"
                                % (season, quote(told + ".")), status_code=303)


@app.get("/admin/rosters", response_class=HTMLResponse)
def admin_rosters(request: Request, season: int = 0, msg: str = "",
                  error: str = ""):
    """Load the roster a season ended on, and see what it disagrees with.

    The point is not the storing. A roster can be worked out from the draft
    and every move since, so the one Yahoo shows is a second opinion -- and
    where the two differ, a move was never loaded. keeper_cost_basis counts
    any add at all, so a missing one is a wrong keeper price, and this is the
    check that finds it before anyone selects.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"] if years else 0
        ctx = roster_context(conn, season)
    return templates.TemplateResponse(request=request,
                                      name="admin_rosters.html", context=ctx)


@app.post("/admin/rosters")
async def admin_rosters_post(request: Request):
    """Read it, then write it. A roster is a whole season at once."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    text = form.get("text") or ""
    save_it = form.get("action") == "save"

    with get_db() as conn:
        ctx = roster_context(conn, season, text, previewed=True)
        if not save_it:
            return templates.TemplateResponse(
                request=request, name="admin_rosters.html", context=ctx)

        stop = ""
        if not ctx["rows"]:
            stop = "Nothing to store."
        elif ctx["unknown_teams"]:
            stop = ("A team on that roster is not one of %d's. Fix the name "
                    "and read it again." % season)
        elif ctx["unknown_players"]:
            stop = ("%d player%s the league has never seen. A roster names no "
                    "positions, so they cannot be created from it -- load the "
                    "transactions that brought them in first."
                    % (len(ctx["unknown_players"]),
                       "" if len(ctx["unknown_players"]) == 1 else "s"))
        elif ctx["puzzles"]:
            stop = "Some lines could not be read."
        elif ctx["stored"] and not form.get("replace"):
            stop = ("%d already has a roster of %d rows. Tick the box to "
                    "replace it." % (season, ctx["stored"]))
        if stop:
            return templates.TemplateResponse(
                request=request, name="admin_rosters.html",
                context=dict(ctx, stop=stop), status_code=400)

        teams = {roster_key(r["team_name"]): r["team_id"] for r in query(conn, """
            select team_id, team_name from teams where season_year = %s
        """, (season,))}
        players = {}
        for r in query(conn, "select player_id, full_name from players"):
            players.setdefault(txn.norm(r["full_name"]), r["player_id"])
        picks = query(conn, """
            select team_id, player_id, round, is_keeper from draft_picks
            where season_year = %s order by round, pick_in_round
        """, (season,))
        moves = query(conn, """
            select kind, player_id, to_team_id, occurred_on from transactions
            where season_year = %s """ + MOVE_ORDER, (season,))
        # How each player got there, for rosters.acquired. Only the derived
        # roster knows, and it is null where it does not.
        how = {}
        if picks and moves:
            for tid, squad in rosterrules.derive(picks, moves).items():
                for r in squad:
                    how[(tid, r["player_id"])] = ACQUIRED.get(r["how"])

        with conn.cursor() as cur:
            cur.execute("delete from rosters where season_year = %s", (season,))
            for squad in ctx["squads"]:
                tid = teams[roster_key(squad["team"])]
                for p in squad["players"]:
                    pid = players[txn.norm(p["name"])]
                    cur.execute("""
                        insert into rosters
                            (season_year, team_id, player_id, acquired)
                        values (%s, %s, %s, %s)
                        on conflict do nothing
                    """, (season, tid, pid, how.get((tid, pid))))
        conn.commit()

    return RedirectResponse(
        url="/admin/rosters?season=%d&msg=%s"
            % (season, quote("%d roster rows stored." % ctx["rows"])),
        status_code=303)


@app.get("/admin/draft", response_class=HTMLResponse)
def admin_draft(request: Request, season: int = 0, msg: str = "", error: str = ""):
    """Paste the board, see what it says, then save it."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"] if years else 0
        ctx = draft_context(conn, season)
    return templates.TemplateResponse(request=request, name="admin_draft.html",
                                      context=ctx)


@app.post("/admin/draft")
async def admin_draft_post(request: Request):
    """Check it, then write it. A draft is a whole season at once.

    Unlike transactions, which arrive a week at a time and accumulate, a board
    is one object: it is saved entire or not at all, and saving replaces the
    season's picks rather than adding to them.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    text = form.get("text") or ""
    save_it = form.get("action") == "save"
    # A position for each player the league has never seen, chosen on the
    # review screen because the board does not carry one.
    positions = {k[4:]: v for k, v in form.items()
                 if k.startswith("pos_") and v}

    with get_db() as conn:
        ctx = draft_context(conn, season, text, previewed=True,
                            positions=positions)
        if not save_it:
            return templates.TemplateResponse(
                request=request, name="admin_draft.html", context=ctx)

        stop = ""
        # Only the ones the board did not name a position for. The three-line
        # shape carries one, so most boards ask nothing.
        missing = [w for w in ctx["wanted"] if not w["position"]
                   and positions.get(w["key"]) not in draftboard.POSITIONS]
        if ctx["problems"]:
            stop = "The board does not check out. Nothing has been written."
        elif ctx["puzzles"]:
            stop = "Some lines could not be read. Nothing has been written."
        elif missing:
            stop = ("Choose a position for %d player%s the league has never seen."
                    % (len(missing), "" if len(missing) == 1 else "s"))
        elif ctx["stored"] and not form.get("replace"):
            stop = ("%d already has a draft of %d picks. Tick the box to replace it."
                    % (season, ctx["stored"]))
        if stop:
            ctx["stop"] = stop
            return templates.TemplateResponse(
                request=request, name="admin_draft.html", context=ctx,
                status_code=400)

        made = 0
        with conn.cursor() as cur:
            for w in ctx["wanted"]:
                cur.execute("""
                    insert into players (full_name, position) values (%s, %s)
                """, (w["name"], w["position"] or positions[w["key"]]))
                made += 1
            if made:
                players = {}
                for r in query(conn, "select player_id, full_name from players"):
                    players.setdefault(draftboard.norm(r["full_name"]), r["player_id"])
                for p in ctx["picks"]:
                    if p["player_id"] is None:
                        p["player_id"] = players.get(draftboard.norm(p["player"]))

            # The whole board at once: the slot and player keys are unique per
            # season, so a partial rewrite would collide with itself.
            cur.execute("delete from draft_picks where season_year = %s", (season,))
            cur.executemany("""
                insert into draft_picks
                    (season_year, round, pick_in_round, team_id, player_id,
                     is_keeper)
                values (%s, %s, %s, %s, %s, %s)
            """, [(season, p["round"], p["pick"], p["team_id"], p["player_id"],
                   p["keeper"]) for p in ctx["picks"]])
        conn.commit()

    told = "%d picks saved" % len(ctx["picks"])
    if made:
        told += ", %d new player%s created" % (made, "" if made == 1 else "s")
    return RedirectResponse(
        url="/admin/draft?season=%d&msg=%s" % (season, quote(told + ".")),
        status_code=303)


@app.get("/admin/crests", response_class=HTMLResponse)
def admin_crests(request: Request, season: int = 0):
    """The four crests nobody can earn.

    Best team name, the best late pick, the trade of the year, the defeat
    nobody deserved. They are opinions, so no rule computes them and the
    commissioner writes them down. They have existed since the catalogue was
    seeded and there has never been a way to give one.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        season = season or (years[0]["season_year"] if years else 0)
        manual = query(conn, """
            select crest_id, code, name, description, category
            from crests where active and award_mode = 'manual'
            order by sort_order
        """)
        # This season's grants only. It used to be every season at once, on
        # the reasoning that four a year is short enough to read whole --
        # but the page is headed with a year and has a picker for changing
        # it, so a 2024 honour sitting under "Assembly admin 2026" reads as
        # something 2026 decided. The other years are a click away.
        given = query(conn, """
            select oc.owner_crest_id, oc.season_year, oc.detail,
                   c.name as crest, c.crest_id, c.code, c.category,
                   o.owner_id, o.username,
                   b.username as by_whom
            from owner_crests oc
            join crests c on c.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            left join owners b on b.owner_id = oc.awarded_by
            where c.award_mode = 'manual' and oc.season_year = %s
            order by c.sort_order
        """, (season,))
        poll = poll_for(conn, season)
        # What the league will be asked, rebuilt every time this is drawn.
        # Two of the four grow while the assembly sits, so this is the state
        # of the ballot now rather than when it was called.
        def q(sql, p=()):
            return query(conn, sql, p)
        live = honours.ballots(q, season)
        # What an empty ballot is actually waiting for. One sentence saying
        # "the season has to finish" was doing three different jobs badly:
        # a trade can happen in week three, a close defeat in week one, and
        # only the late pick truly needs the year over.
        WAITING = {
            "best_team_name": "needs the season's teams",
            "draft_day": "needs the regular season complete, through week 14",
            "trade_of_year": "needs a trade to have happened",
            "worst_beat": "needs a game decided by four points or fewer",
        }
        nominees = [{"name": r["name"], "count": len(live.get(r["code"], [])),
                     "waiting": WAITING.get(r["code"], "nothing yet"),
                     "sample": ", ".join(
                         "%s (%s)" % (o["who"], o["what"]) if o["what"] else o["who"]
                         for o in live.get(r["code"], [])[:3])}
                    for r in query(conn, """
                        select code, name from crests
                        where active and award_mode = 'manual' order by sort_order
                    """)]
        vote = {"poll": poll, "state": poll_state(poll),
                "open": poll_is_open(poll), "result": {}, "voters": 0,
                "nominees": nominees,
                "seats": query(conn, """
                    select count(*) as n from teams where season_year = %s
                """, (season,))[0]["n"]}
        if poll:
            vote["voters"] = query(conn, """
                select count(distinct owner_id) as n from crest_votes
                where poll_id = %s
            """, (poll["poll_id"],))[0]["n"]
            if vote["state"] == "risen":
                vote["result"] = poll_result(conn, poll)

            # Who has spoken and who has not, so an admin chasing the last
            # three knows which three. Only the count and the time: which
            # way somebody voted is nobody's business but theirs, and the
            # whole point of the ballot is that a manager can say the truth
            # about a friend's team name.
            #
            # Out of the honours that can be voted on rather than out of
            # four. Legend of the Choosing has no candidates until the
            # final rosters are in, so until then a manager who has voted
            # on everything there is would read as unfinished.
            askable = sum(1 for code in honours.CODES if live.get(code))
            vote["askable"] = askable
            vote["roll"] = query(conn, """
                select o.owner_id, o.username,
                       count(v.vote_id) as cast,
                       max(v.cast_at) as last_at
                  from teams t
                  join owners o on o.owner_id = t.owner_id
                  left join crest_votes v
                         on v.owner_id = o.owner_id and v.poll_id = %s
                 where t.season_year = %s
                 group by o.owner_id, o.username
                 order by count(v.vote_id), o.username
            """, (poll["poll_id"], season))
    return templates.TemplateResponse(
        request=request, name="admin_crests.html",
        context={"vote": vote, "years": years, "season": season,
                 "manual": manual, "given": given})


@app.post("/admin/crests")
async def admin_crests_grant(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    crest_id = int(form["crest_id"])
    owner_id = int(form["owner_id"])
    detail = (form.get("detail") or "").strip() or None

    with get_db() as conn:
        with conn.cursor() as cur:
            # One holder per crest per season: the finest name of 2025 is one
            # name. Granting again replaces rather than adding, so a change of
            # mind does not need a delete first.
            cur.execute("""
                delete from owner_crests oc using crests c
                 where c.crest_id = oc.crest_id and c.award_mode = 'manual'
                   and oc.crest_id = %s and oc.season_year = %s
            """, (crest_id, season))
            cur.execute("""
                insert into owner_crests
                    (owner_id, crest_id, season_year, detail, awarded_by)
                values (%s, %s, %s, %s, %s)
            """, (owner_id, crest_id, season, detail,
                  request.session.get("owner_id")))
            name = query(conn, "select name from crests where crest_id = %s",
                         (crest_id,))[0]["name"]
            who = query(conn, "select username from owners where owner_id = %s",
                        (owner_id,))[0]["username"]
        conn.commit()
    return RedirectResponse(
        url=f"/admin/crests?season={season}&msg=" +
            quote(f"{name} awarded to {who} for {season}."),
        status_code=303)


@app.post("/admin/crests/poll")
async def admin_crests_poll(request: Request):
    """Open the league's vote on a season, or close it and see the count.

    Closing is what reveals the result -- to everyone at once, the
    commissioner included. Awarding is still the grant above: a poll decides
    who should hold a crest and the commissioner writes it down, which is
    what leaves a tie something to be settled by.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    doing = form.get("action")

    with get_db() as conn:
        with conn.cursor() as cur:
            if doing == "open":
                opens = (form.get("opens") or "").strip()
                closes = (form.get("closes") or "").strip()
                if not opens or not closes:
                    return RedirectResponse(
                        url="/admin/crests?season=%d&error=%s"
                            % (season, quote("Say when it sits and when it rises.")),
                        status_code=303)
                if league_moment(opens) >= league_moment(closes):
                    return RedirectResponse(
                        url="/admin/crests?season=%d&error=%s"
                            % (season, quote("It cannot rise before it sits.")),
                        status_code=303)
                cur.execute("""
                    insert into crest_polls
                        (season_year, opened_by, opens_at, closes_at)
                    values (%s, %s, %s, %s)
                    on conflict (season_year) do update
                       set opens_at = excluded.opens_at,
                           closes_at = excluded.closes_at, closed_at = null
                """, (season, request.session.get("owner_id"),
                      league_moment(opens), league_moment(closes)))
                told = "The %d assembly is called." % season
            elif doing == "close":
                cur.execute("""
                    update crest_polls set closed_at = now()
                    where season_year = %s and closed_at is null
                """, (season,))
                told = ("The %d assembly has risen and the count is on the page."
                        % season)
            else:
                told = ""
        conn.commit()
    return RedirectResponse(
        url="/admin/crests?season=%d&msg=%s" % (season, quote(told)),
        status_code=303)


@app.post("/admin/crests/proclaim")
async def admin_crests_proclaim(request: Request):
    """Turn a closed assembly's count into the four crests it decided.

    One press rather than four, because the vote already said who each one
    belongs to. It grants exactly what the grant form grants -- same table,
    same replace-rather-than-add, same awarded_by -- so an honour proclaimed
    this way is indistinguishable afterwards from one written by hand, which
    is the point: the poll decides, the commissioner still gives.

    A tie is left alone and named. Two candidates level is the one thing a
    count cannot settle, and settling it is what a commissioner is for.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])

    with get_db() as conn:
        poll = poll_for(conn, season)
        # poll_state, not closed_at. An assembly rises when its closing time
        # passes whether or not anybody pressed the button, and Rise it now
        # is only drawn while one is sitting -- so a poll left to run out
        # showed its count, offered Proclaim, and refused it, with no way
        # left to set closed_at. The state is asked in one place for exactly
        # this reason; this was the caller that went around it.
        if poll_state(poll) != "risen":
            return RedirectResponse(
                url="/admin/crests?season=%d&error=%s"
                    % (season, quote("That assembly has not risen yet.")),
                status_code=303)

        result = poll_result(conn, poll)
        given, tied = 0, []
        with conn.cursor() as cur:
            for crest_id, r in result.items():
                if r["tied"]:
                    tied.append(crest_id)
                    continue
                win = r["tally"][0]
                cur.execute("""
                    delete from owner_crests oc using crests c
                     where c.crest_id = oc.crest_id and c.award_mode = 'manual'
                       and oc.crest_id = %s and oc.season_year = %s
                """, (crest_id, season))
                cur.execute("""
                    insert into owner_crests
                        (owner_id, crest_id, season_year, detail, awarded_by)
                    values (%s, %s, %s, %s, %s)
                """, (win["choice_owner_id"], crest_id, season, win["detail"],
                      request.session.get("owner_id")))
                given += 1
        conn.commit()

        names = [r["name"] for r in query(conn, """
            select name from crests where crest_id = any(%s) order by sort_order
        """, (tied,))] if tied else []

    told = "%d honour%s proclaimed" % (given, "" if given == 1 else "s")
    if names:
        told += ", and %s left tied for you to settle" % _listed_names(names)
    return RedirectResponse(
        url="/admin/crests?season=%d&msg=%s" % (season, quote(told + ".")),
        status_code=303)


def _listed_names(names):
    if len(names) == 1:
        return names[0]
    return "%s and %s" % (", ".join(names[:-1]), names[-1])


@app.post("/admin/crests/revoke")
async def admin_crests_revoke(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    row = int(form["owner_crest_id"])
    season = int(form["season"])
    with get_db() as conn:
        # award_mode in the delete as well as the id: a stray id from
        # somewhere else must not be able to remove a computed crest through
        # this route.
        with conn.cursor() as cur:
            cur.execute("""
                delete from owner_crests oc using crests c
                 where c.crest_id = oc.crest_id and c.award_mode = 'manual'
                   and oc.owner_crest_id = %s
            """, (row,))
            gone = cur.rowcount
        conn.commit()
    return RedirectResponse(
        url=f"/admin/crests?season={season}&msg=" +
            quote("Taken back." if gone else "Nothing to take back."),
        status_code=303)


@app.get("/admin/motions", response_class=HTMLResponse)
def admin_motions(request: Request):
    """Rule changes before the league: open the window, table motions, settle
    them.

    Not keyed on a season. The window is the league's one rule-change vote of
    the off-season, and the season it takes effect from is worked out rather
    than chosen, so there is no year picker here and no ?season= to lose.

    This is the only route that selects who voted which way. The manager
    pages ask motion_tally for counts and nothing else, which is how the
    secrecy rule survives somebody adding a loop to a template later.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        poll = motion_poll_for(conn)
        ensure_motion_electors(conn, poll)
        state = poll_state(poll) if poll else "none"
        electors = 0
        if poll:
            electors = query(conn, """
                select count(*) as n from motion_electors where poll_id = %s
            """, (poll["poll_id"],))[0]["n"]

        motions = []
        if poll:
            for m in query(conn, """
                select m.*, o.username as tabled_by_name,
                       w.username as withdrawn_by_name,
                       i.username as written_in_by_name
                  from motions m
                  join owners o on o.owner_id = m.tabled_by
                  left join owners w on w.owner_id = m.withdrawn_by
                  left join owners i on i.owner_id = m.written_in_by
                 where m.poll_id = %s
                 order by m.motion_id
            """, (poll["poll_id"],)):
                tally = motion_tally(conn, poll["poll_id"], m["motion_id"])
                said = query(conn, """
                    select o.username, v.choice
                      from motion_electors e
                      join owners o on o.owner_id = e.owner_id
                      left join motion_votes v
                             on v.poll_id = e.poll_id
                            and v.owner_id = e.owner_id
                            and v.motion_id = %s
                     where e.poll_id = %s
                     order by v.choice nulls last, o.username
                """, (m["motion_id"], poll["poll_id"]))
                verdict = None
                if state == "risen" and not m["proclaimed_at"] \
                        and not m["withdrawn_at"]:
                    verdict = motion_verdict(tally["votes_for"],
                                             tally["votes_against"],
                                             tally["votes_abstain"],
                                             poll["quorum"])
                motions.append({"m": m, "state": motion_state(m, poll),
                                "tally": tally, "said": said,
                                "verdict": verdict})

        # Drafts: entered in advance, in no window yet. Kept separate from
        # the list above because they are a different kind of thing to look
        # at -- these are still being written, those are before the league.
        # Not called "drafts": base.html already sets that name to the count
        # of unpublished summary drafts for the nav badge, and a {% set %} in
        # the parent shadows the context in a child block. The page rendered
        # "'int' object is not iterable" until this was renamed.
        draft_motions = query(conn, """
            select m.*, o.username as tabled_by_name
              from motions m
              join owners o on o.owner_id = m.tabled_by
             where m.poll_id is null and m.withdrawn_at is null
             order by m.tabled_at
        """)
        begun, ends, played = offseason_bounds(conn)
    return templates.TemplateResponse(
        request=request, name="admin_motions.html",
        context={"poll": poll, "state": state, "electors": electors,
                 "motions": motions, "draft_motions": draft_motions,
                 "sections": RULES_SECTIONS,
                 "can_put": bool(poll) and state in ("scheduled", "sitting"),
                 "offseason": {"begun": begun, "ends": ends, "played": played,
                               "effective": (played + 1) if played else None}})


def _motions_back(msg=None, error=None):
    """Back to the page with something to say, the way the admin pages do."""
    from urllib.parse import quote
    if error:
        return RedirectResponse(url="/admin/motions?error=" + quote(error),
                                status_code=303)
    return RedirectResponse(url="/admin/motions?msg=" + quote(msg or ""),
                            status_code=303)


@app.post("/admin/motions/window")
async def admin_motions_window(request: Request):
    """Open the rule-change vote, move its dates, or rise it.

    One window for the whole off-season rather than a date per motion: the
    league is asked about its rules once, and everything tabled is decided
    together. It also makes the no-overlap rule a comparison against one
    thing instead of against however many motions are open.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    doing = form.get("action")

    with get_db() as conn:
        poll = motion_poll_for(conn)
        state = poll_state(poll) if poll else "none"

        if doing == "rise":
            if state != "sitting":
                return _motions_back(error="Only a sitting vote can be risen.")
            with conn.cursor() as cur:
                cur.execute("""
                    update motion_polls set closed_at = now()
                     where poll_id = %s
                """, (poll["poll_id"],))
            conn.commit()
            return _motions_back("The rule-change vote has risen. Nothing "
                                 "more can be said on any of it.")

        opens = (form.get("opens") or "").strip()
        closes = (form.get("closes") or "").strip()
        quorum = (form.get("quorum") or "8").strip()
        problems = []
        if not opens or not closes:
            problems.append("Say when the vote sits and when it rises.")
        try:
            quorum = int(quorum)
            if quorum < 1:
                raise ValueError
        except ValueError:
            problems.append("The quorum has to be a whole number above nought.")
            quorum = 8
        if problems:
            return _motions_back(error=" ".join(problems))
        opens_at, closes_at = league_moment(opens), league_moment(closes)
        if closes_at <= opens_at:
            return _motions_back(error="It cannot rise before it sits.")

        trouble = offseason_problems(conn, opens_at, closes_at)
        trouble += assembly_clash(conn, opens_at, closes_at)
        if trouble:
            return _motions_back(error=" ".join(trouble))
        _, _, played = offseason_bounds(conn)

        with conn.cursor() as cur:
            if doing == "open":
                if poll and poll["effective_season"] == played + 1:
                    return _motions_back(
                        error="A rule-change vote for %d already exists. "
                              "Change its dates instead." % (played + 1))
                cur.execute("""
                    insert into motion_polls (effective_season, quorum,
                                              opens_at, closes_at, opened_by)
                    values (%s, %s, %s, %s, %s)
                """, (played + 1, quorum, opens_at, closes_at,
                      request.session.get("owner_id")))
                told = ("The rule-change vote is called. Anything carried "
                        "takes effect from %d." % (played + 1))
            elif doing == "dates":
                if not poll:
                    return _motions_back(error="There is no vote to change.")
                if state == "risen":
                    # Moving the dates of a vote already settled changes
                    # nothing about what it decided and only makes the record
                    # disagree with itself.
                    return _motions_back(
                        error="That vote has risen. Its dates are part of "
                              "what the league was asked.")
                cur.execute("""
                    update motion_polls set opens_at = %s, closes_at = %s,
                           quorum = %s, closed_at = null
                     where poll_id = %s
                """, (opens_at, closes_at, quorum, poll["poll_id"]))
                told = "The dates are changed."
            else:
                return _motions_back(error="No such action.")
        conn.commit()
    return _motions_back(told)


@app.post("/admin/motions")
async def admin_motions_table(request: Request):
    """Table a motion into the open window. No dates: the window has them."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    title = (form.get("title") or "").strip()
    body = (form.get("body") or "").strip()
    reason = (form.get("reason") or "").strip() or None
    section = (form.get("rules_section") or "").strip() or None

    problems = []
    if not title:
        problems.append("A motion needs a title.")
    if not body:
        problems.append("A motion needs the rule as it would read.")
    if section and section not in RULES_SECTIONS:
        problems.append("That is not a section of the rules.")
    if problems:
        return _motions_back(error=" ".join(problems))

    # Always a draft, whatever the off-season is doing. Writing a motion down
    # is not putting it to anybody: suggestions arrive across a season and the
    # commissioner types them in as they come, then reviews them and chooses
    # which go into the vote. Requiring a window first meant the only way to
    # keep a motion in October was to not keep it.
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                insert into motions (title, body, reason, rules_section,
                                     tabled_by)
                values (%s, %s, %s, %s, %s)
            """, (title, body, reason, section,
                  request.session.get("owner_id")))
        conn.commit()
    return _motions_back("The motion is written down. Put it to the league "
                         "when the vote is called.")


@app.post("/admin/motions/edit")
async def admin_motions_edit(request: Request):
    """Change a motion before the vote opens.

    Refused once the window sits, with the reason rather than in silence: a
    vote was cast against the words on screen, and editing them afterwards
    changes what people voted for.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    motion_id = int(form["motion_id"])
    title = (form.get("title") or "").strip()
    body = (form.get("body") or "").strip()
    reason = (form.get("reason") or "").strip() or None
    section = (form.get("rules_section") or "").strip() or None

    if not title or not body:
        return _motions_back(error="A motion needs a title and the rule text.")
    if section and section not in RULES_SECTIONS:
        return _motions_back(error="That is not a section of the rules.")

    with get_db() as conn:
        rows = query(conn, """
            select m.*, p.opens_at, p.closes_at, p.closed_at
              from motions m
              left join motion_polls p on p.poll_id = m.poll_id
             where m.motion_id = %s
        """, (motion_id,))
        if not rows:
            return _motions_back(error="No such motion.")
        m = rows[0]
        state = motion_state(m, m if m["poll_id"] else None)
        if state not in ("draft", "scheduled"):
            return _motions_back(
                error="That motion %s and cannot be edited. A vote is cast "
                      "against the words on screen." % {
                          "sitting": "is open for votes",
                          "risen": "has been decided",
                          "withdrawn": "is withdrawn",
                          "decided": "has been proclaimed",
                      }.get(state, "is not open to editing"))
        with conn.cursor() as cur:
            cur.execute("""
                update motions set title = %s, body = %s, reason = %s,
                       rules_section = %s
                 where motion_id = %s
            """, (title, body, reason, section, motion_id))
        conn.commit()
    return _motions_back("The motion is changed.")


@app.post("/admin/motions/act")
async def admin_motions_act(request: Request):
    """Withdraw a motion, proclaim it, or mark it written into the rules.

    Opening and rising belong to the window, not here -- they are one act for
    every motion in it.

    Every branch asks motion_state rather than reading closed_at. The
    /admin/crests audit found a route reading the column directly and
    disagreeing with the page beside it, which is how a risen assembly came
    to offer Proclaim and then refuse it.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    motion_id = int(form["motion_id"])
    doing = form.get("action")
    me = request.session.get("owner_id")

    with get_db() as conn:
        rows = query(conn, "select * from motions where motion_id = %s",
                     (motion_id,))
        if not rows:
            return _motions_back(error="No such motion.")
        m = rows[0]
        poll = None
        if m["poll_id"]:
            poll = query(conn, """
                select * from motion_polls where poll_id = %s
            """, (m["poll_id"],))[0]
        state = motion_state(m, poll)

        if doing == "put":
            if state != "draft":
                return _motions_back(
                    error="That motion is already before the league.")
            window = motion_poll_for(conn)
            if not window:
                return _motions_back(
                    error="There is no rule-change vote to put it in. Call "
                          "the vote first.")
            if poll_state(window) == "risen":
                return _motions_back(
                    error="That vote has risen. A motion added now would be "
                          "one the league was never asked about.")
            with conn.cursor() as cur:
                cur.execute("""
                    update motions set poll_id = %s where motion_id = %s
                """, (window["poll_id"], motion_id))
            conn.commit()
            told = ("%s is before the league." % m["title"])

        elif doing == "discard":
            # Deleted rather than withdrawn. Withdrawn means the league was
            # asked and then it was taken away, which the proclamations
            # record; a draft nobody was shown is not part of that record.
            if state != "draft":
                return _motions_back(
                    error="Only a draft can be discarded. Withdraw it "
                          "instead.")
            with conn.cursor() as cur:
                cur.execute("delete from motions where motion_id = %s",
                            (motion_id,))
            conn.commit()
            told = "The draft is discarded."

        elif doing == "withdraw":
            if state in ("withdrawn", "decided"):
                return _motions_back(
                    error="A motion that has been %s cannot be withdrawn."
                          % ("withdrawn" if state == "withdrawn"
                             else "proclaimed"))
            with conn.cursor() as cur:
                cur.execute("""
                    update motions set withdrawn_at = now(), withdrawn_by = %s
                     where motion_id = %s
                """, (me, motion_id))
            conn.commit()
            told = "The motion is withdrawn."

        elif doing == "proclaim":
            if state != "risen":
                return _motions_back(
                    error="A motion is proclaimed once the vote has risen, "
                          "not while it %s." % {
                              "sitting": "is open",
                              "scheduled": "has not opened",
                              "withdrawn": "stands withdrawn",
                              "decided": "is already proclaimed",
                          }.get(state, "is where it is"))
            ensure_motion_electors(conn, poll)
            tally = motion_tally(conn, poll["poll_id"], motion_id)
            outcome, why = motion_verdict(tally["votes_for"],
                                          tally["votes_against"],
                                          tally["votes_abstain"],
                                          poll["quorum"])
            with conn.cursor() as cur:
                cur.execute("""
                    update motions set outcome = %s, votes_for = %s,
                           votes_against = %s, votes_abstain = %s,
                           proclaimed_at = now()
                     where motion_id = %s
                """, (outcome, tally["votes_for"], tally["votes_against"],
                      tally["votes_abstain"], motion_id))
            conn.commit()
            told = "Proclaimed: %s, %s." % (outcome, why)

        elif doing == "written-in":
            if m["outcome"] != "carried" or not m["proclaimed_at"]:
                return _motions_back(
                    error="Only a carried and proclaimed motion is written "
                          "into the rules.")
            with conn.cursor() as cur:
                cur.execute("""
                    update motions set written_in_at = now(),
                           written_in_by = %s
                     where motion_id = %s
                """, (me, motion_id))
            conn.commit()
            told = "Marked as written into the rules."

        else:
            return _motions_back(error="No such action.")

    return _motions_back(told)


@app.get("/admin/yahoo", response_class=HTMLResponse)
def admin_yahoo(request: Request, msg: str = "", error: str = ""):
    """The league's Yahoo connection: connect it, see it, refresh it.

    Yahoo's fantasy API needs OAuth2 where Sleeper's needs nothing, so there
    has to be a page where somebody consents once and a token is kept. This
    is that page and it does nothing else -- pulling scores and rosters is
    work for whatever reads them.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        state = yahooapi.state(conn)
        if state.get("connected_by"):
            rows = query(conn, """
                select username from owners where owner_id = %s
            """, (state["connected_by"],))
            state["by_name"] = rows[0]["username"] if rows else None
    return templates.TemplateResponse(
        request=request, name="admin_yahoo.html",
        context={"yahoo": state, "redirect": yahooapi.REDIRECT,
                 "msg": msg, "error": error})


@app.post("/admin/yahoo")
async def admin_yahoo_act(request: Request):
    """Start the consent, or refresh, or forget the connection."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    doing = form.get("action")

    if doing == "connect":
        if not yahooapi.configured():
            return RedirectResponse(
                url="/admin/yahoo?error=" + quote(
                    "This deployment has no YAHOO_CLIENT_ID and "
                    "YAHOO_CLIENT_SECRET, so it cannot ask Yahoo for "
                    "anything. They live in Render's environment."),
                status_code=303)
        # A one-time value checked when Yahoo sends the browser back. Without
        # it the callback would take an authorization code from anywhere, and
        # a link in an email could attach somebody else's Yahoo account to
        # this league.
        nonce = secrets.token_urlsafe(24)
        request.session["yahoo_state"] = nonce
        return RedirectResponse(url=yahooapi.consent_url(nonce),
                                status_code=303)

    if doing == "refresh":
        try:
            with get_db() as conn:
                yahooapi.refresh(conn)
                conn.commit()
        except yahooapi.YahooError as e:
            return RedirectResponse(
                url="/admin/yahoo?error=" + quote(str(e)), status_code=303)
        return RedirectResponse(
            url="/admin/yahoo?msg=" + quote("The access token is renewed."),
            status_code=303)

    if doing == "forget":
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("delete from yahoo_auth")
            conn.commit()
        return RedirectResponse(
            url="/admin/yahoo?msg=" + quote(
                "The connection is forgotten. Nothing is revoked at Yahoo's "
                "end -- do that in your Yahoo account settings."),
            status_code=303)

    return RedirectResponse(url="/admin/yahoo?error=" +
                            quote("No such action."), status_code=303)


@app.get("/yahoo/callback", response_class=HTMLResponse)
def yahoo_callback(request: Request, code: str = "", state: str = "",
                   error: str = ""):
    """Where Yahoo sends the browser back after consent.

    Not public. The browser arriving here is the one that left, so it still
    carries the admin session -- and a callback that did not check would
    accept a code from anybody who could make this request.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    expected = request.session.pop("yahoo_state", None)
    if error:
        return RedirectResponse(
            url="/admin/yahoo?error=" + quote("Yahoo said: " + error),
            status_code=303)
    if not code:
        return RedirectResponse(
            url="/admin/yahoo?error=" + quote("Yahoo sent no code back."),
            status_code=303)
    if not expected or not state or not hmac.compare_digest(state, expected):
        # Either this did not start on the page, or it started twice and the
        # first one is being replayed. Both mean not trusting the code.
        return RedirectResponse(
            url="/admin/yahoo?error=" + quote(
                "That did not start from this page, so the code was not "
                "used. Press Connect and consent again."),
            status_code=303)
    try:
        with get_db() as conn:
            yahooapi.connect(conn, code, request.session.get("owner_id"))
            conn.commit()
    except yahooapi.YahooError as e:
        return RedirectResponse(url="/admin/yahoo?error=" + quote(str(e)),
                                status_code=303)
    return RedirectResponse(
        url="/admin/yahoo?msg=" + quote("Yahoo is connected."),
        status_code=303)


@app.get("/awake")
def awake():
    """Alive, and nothing more. What a keep-warm ping should ask for.

    /health answers a different question -- it checks the database, which is
    the right thing for a health check and the wrong thing for a heartbeat.
    Neon suspends when idle too, so a cold ping was paying for Render's
    container start *and* a Neon resume before it got an answer, inside a
    pinger's thirty-second patience. This returns as soon as the app is up.

    The sweep still runs: the middleware ticks the retry clock before it
    decides anything about this path, so a heartbeat still drives the ladder.
    """
    return {"awake": True}


@app.get("/health")
def health():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("select 1")
            cur.fetchone()
    return {"status": "ok", "database": "connected"}




def resolve_keeper_phase(conn, season, phase, apply=False):
    """Work out what closing a phase would do. Applies it when apply=True."""
    with conn.cursor() as cur:
        cur.execute("""
            select resolved_at from keeper_windows
            where season_year = %s and phase = %s
        """, (season, phase))
        win = cur.fetchone()
        if not win:
            return [], f"{season} has no window for keeper round {phase}."
        if win["resolved_at"]:
            return [], f"Keeper {phase} was already resolved."
        if phase > 1:
            cur.execute("""
                select resolved_at from keeper_windows
                where season_year = %s and phase = %s
            """, (season, phase - 1))
            prev = cur.fetchone()
            if not prev or not prev["resolved_at"]:
                return [], f"Keeper {phase - 1} has not been resolved yet."

        cur.execute("""
            select distinct owner_id from keeper_eligibility where for_season = %s
        """, (season,))
        owners = [r["owner_id"] for r in cur.fetchall()]

        cur.execute("""
            select owner_id, phase, player_id, cost_round, origin, status
            from keeper_submissions where season_year = %s
        """, (season,))
        subs, taken = {}, {}
        for r in cur.fetchall():
            subs[(r["owner_id"], r["phase"])] = r
            if r["cost_round"] and r["phase"] < phase:
                taken.setdefault(r["owner_id"], set()).add(r["cost_round"])

        cur.execute("""
            select owner_id, penalty_round from keeper_voids
            where season_year = %s and confirmed_at is not null
        """, (season,))
        for r in cur.fetchall():
            taken.setdefault(r["owner_id"], set()).add(r["penalty_round"])

        cur.execute("""
            select owner_id, phase, player_id, contract_id, cost_round
            from keeper_phase_plan where season_year = %s
        """, (season,))
        contracts = {(r["owner_id"], r["phase"]): r for r in cur.fetchall()}

        cur.execute("""
            select owner_id, player_id, term_years from keeper_plans
            where season_year = %s and phase = %s
        """, (season, phase))
        plans = {r["owner_id"]: r for r in cur.fetchall()}

        cur.execute("""
            select owner_id, player_id, cost_round, full_name
            from keeper_eligibility
            where for_season = %s and state in ('free', 'must_sign')
        """, (season,))
        costs = {(r["owner_id"], r["player_id"]): r for r in cur.fetchall()}

        cur.execute("select owner_id, username from owners")
        names = {r["owner_id"]: r["username"] for r in cur.fetchall()}
        cur.execute("select player_id, full_name from players")
        pnames = {r["player_id"]: r["full_name"] for r in cur.fetchall()}

    actions = []
    for oid in sorted(owners, key=lambda o: names.get(o, "")):
        if (oid, phase) in subs:
            s = subs[(oid, phase)]
            actions.append({"owner": names.get(oid), "owner_id": oid,
                            "kind": "leave", "player": pnames.get(s["player_id"], ""),
                            "round": s["cost_round"],
                            "note": f"already submitted ({s['origin']}, {s['status']})"})
            continue

        c = contracts.get((oid, phase))
        if c:
            rd = next_free_round(c["cost_round"], taken.get(oid, set()))
            if rd is None:
                actions.append({"owner": names.get(oid), "owner_id": oid,
                                "kind": "error", "player": pnames.get(c["player_id"], ""),
                                "round": None,
                                "note": f"contract wants R{c['cost_round']}, no free round"})
                continue
            note = "contract"
            if rd != c["cost_round"]:
                note += f", moved from R{c['cost_round']}"
            actions.append({"owner": names.get(oid), "owner_id": oid, "kind": "auto",
                            "player": pnames.get(c["player_id"], ""), "round": rd,
                            "note": note, "player_id": c["player_id"],
                            "contract_id": c["contract_id"]})
            continue

        p = plans.get(oid)
        if p and p["player_id"]:
            e = costs.get((oid, p["player_id"]))
            if not e:
                actions.append({"owner": names.get(oid), "owner_id": oid,
                                "kind": "error",
                                "player": pnames.get(p["player_id"], ""),
                                "round": None, "note": "planned player not eligible"})
                continue
            rd = next_free_round(e["cost_round"], taken.get(oid, set()))
            if rd is None:
                actions.append({"owner": names.get(oid), "owner_id": oid,
                                "kind": "error", "player": e["full_name"],
                                "round": None,
                                "note": f"wants R{e['cost_round']}, no free round"})
                continue
            note = "from plan"
            if rd != e["cost_round"]:
                note += f", moved from R{e['cost_round']}"
            actions.append({"owner": names.get(oid), "owner_id": oid, "kind": "plan",
                            "player": e["full_name"], "round": rd, "note": note,
                            "player_id": p["player_id"],
                            "term_years": p["term_years"]})
            continue

        actions.append({"owner": names.get(oid), "owner_id": oid, "kind": "forfeit",
                        "player": "", "round": None,
                        "note": "no contract, no plan, nothing submitted"})

    if any(a["kind"] == "error" for a in actions):
        return actions, "Errors above. Nothing was written."

    if not apply:
        return actions, None

    with conn.cursor() as cur:
        for a in actions:
            if a["kind"] == "auto":
                cur.execute("""
                    insert into keeper_submissions
                        (season_year, phase, owner_id, player_id, cost_round,
                         contract_id, origin, status, note)
                    values (%s, %s, %s, %s, %s, %s, 'auto', 'approved', %s)
                """, (season, phase, a["owner_id"], a["player_id"], a["round"],
                      a["contract_id"], a["note"]))
            elif a["kind"] == "plan":
                cur.execute("""
                    insert into keeper_submissions
                        (season_year, phase, owner_id, player_id, cost_round,
                         term_years, origin, status, note)
                    values (%s, %s, %s, %s, %s, %s, 'plan', 'pending', %s)
                """, (season, phase, a["owner_id"], a["player_id"], a["round"],
                      a["term_years"], a["note"]))
            elif a["kind"] == "forfeit":
                cur.execute("""
                    insert into keeper_submissions
                        (season_year, phase, owner_id, origin, status, note)
                    values (%s, %s, %s, 'forfeit', 'approved', %s)
                """, (season, phase, a["owner_id"], a["note"]))

        if phase == 1:
            cur.execute("""
                delete from keeper_voids
                where season_year = %s and confirmed_at is null
            """, (season,))

        cur.execute("""
            update keeper_windows set resolved_at = now(), updated_at = now()
            where season_year = %s and phase = %s
        """, (season, phase))
    conn.commit()
    return actions, None


@app.get("/admin/keepers", response_class=HTMLResponse)
def admin_keepers(request: Request, season: int = 0, preview: int = 0,
                  msg: str = "", error: str = ""):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")

    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]

        windows = query(conn, """
            select phase, opens_at, closes_at, resolved_at,
                   (resolved_at is null and now() between opens_at and closes_at) as is_open
            from keeper_windows where season_year = %s order by phase
        """, (season,))

        all_owners = query(conn, """
            select distinct o.owner_id, o.username
            from keeper_eligibility k join owners o on o.owner_id = k.owner_id
            where k.for_season = %s order by o.username
        """, (season,))

        # The ADP round a signing would be priced against comes with the
        # row, so the commissioner locks it at approval with the number in
        # front of them rather than trusting whatever the list says later.
        pending = query(conn, """
            select s.submission_id, s.phase, s.cost_round, s.term_years,
                   s.origin, s.note, s.submitted_at, o.username, p.full_name,
                   a.adp_round, a.adp
            from keeper_submissions s
            join owners o on o.owner_id = s.owner_id
            left join players p on p.player_id = s.player_id
            left join player_adp_rounds a
                   on a.player_id = s.player_id and a.season_year = s.season_year
            where s.season_year = %s and s.status = 'pending'
            order by s.phase, o.username
        """, (season,))

        settled = query(conn, """
            select s.phase, s.cost_round, s.origin, s.status,
                   o.username, p.full_name
            from keeper_submissions s
            join owners o on o.owner_id = s.owner_id
            left join players p on p.player_id = s.player_id
            where s.season_year = %s and s.status <> 'pending'
            order by s.phase, o.username
        """, (season,))

        over = query(conn, """
            select o.username, count(*) as n
            from keeper_eligibility k join owners o on o.owner_id = k.owner_id
            where k.for_season = %s and k.state = 'contract'
            group by o.username having count(*) > 3 order by 2 desc
        """, (season,))

        voids = query(conn, """
            select o.username, p.full_name, v.penalty_round, v.confirmed_at,
                   v.contract_id, v.owner_id
            from keeper_voids v
            join owners o on o.owner_id = v.owner_id
            join keeper_contracts c on c.contract_id = v.contract_id
            join players p on p.player_id = c.player_id
            where v.season_year = %s order by o.username
        """, (season,))

        voidable = query(conn, """
            select k.contract_id, k.owner_id, o.username, k.full_name,
                   k.cost_round, k.void_penalty_round
            from keeper_eligibility k
            join owners o on o.owner_id = k.owner_id
            where k.for_season = %s and k.state = 'contract'
              and k.contract_id not in (
                  select contract_id from keeper_voids where season_year = %s)
            order by o.username, k.cost_round
        """, (season, season))

        actions = []
        if preview:
            actions, err = resolve_keeper_phase(conn, season, preview, apply=False)
            if err and not error:
                error = err

    return templates.TemplateResponse(
        request=request, name="admin_keepers.html",
        context={"years": years, "season": season, "windows": windows,
                 "pending": pending, "settled": settled, "over": over,
                 "voids": voids, "voidable": voidable,
                 "preview": preview, "actions": actions,
                 "all_owners": all_owners,
                 "msg": msg, "error": error})


@app.post("/admin/keepers/windows")
async def admin_keeper_windows(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])

    with get_db() as conn:
        have = {r["phase"]: r for r in query(conn, """
            select phase, opens_at, closes_at, resolved_at
            from keeper_windows where season_year = %s
        """, (season,))}

        # Read the three rows and decide what each one is before writing any
        # of them. A half-filled row used to be skipped in silence and the
        # page still said "Windows saved", which is the same shape as the
        # schedule page saving nothing and claiming it had.
        wanted, clearing, problems = [], [], []
        for n in (1, 2, 3):
            opens = (form.get(f"w{n}_opens") or "").strip()
            closes = (form.get(f"w{n}_closes") or "").strip()
            was = have.get(n)
            if not opens and not closes:
                # Both emptied: the way to take a window off the season.
                if was:
                    if was["resolved_at"]:
                        problems.append(f"Keeper {n} is resolved and cannot be cleared.")
                    else:
                        clearing.append(n)
                continue
            if not opens or not closes:
                problems.append(f"Keeper {n} needs both a start and an end, "
                                "or neither to clear it.")
                continue
            # Read as league time, not as whatever the database session
            # happens to be set to. See league_moment.
            opens, closes = league_moment(opens), league_moment(closes)
            if closes <= opens:
                problems.append(f"Keeper {n} closes before it opens.")
                continue
            # To the minute, which is all a datetime-local shows: a stored
            # instant carrying seconds would otherwise read back as a change
            # on every save and nag about a window nobody touched.
            same = (was
                    and was["opens_at"].replace(second=0, microsecond=0) == opens
                    and was["closes_at"].replace(second=0, microsecond=0) == closes)
            if was and was["resolved_at"]:
                # Moving the dates of a round already settled changes nothing
                # about what it did and only makes the record disagree.
                if not same:
                    problems.append(f"Keeper {n} is resolved. Reset the season "
                                    "to reopen it before changing its dates.")
                continue
            if same:
                continue
            wanted.append((n, opens, closes))

        if problems:
            return RedirectResponse(
                url=f"/admin/keepers?season={season}&error=" +
                    quote(" ".join(problems)), status_code=303)
        if not wanted and not clearing:
            return RedirectResponse(
                url=f"/admin/keepers?season={season}&msg=" +
                    quote("Nothing changed."), status_code=303)

        with conn.cursor() as cur:
            for n, opens, closes in wanted:
                cur.execute("""
                    insert into keeper_windows (season_year, phase, opens_at, closes_at)
                    values (%s, %s, %s, %s)
                    on conflict (season_year, phase) do update set
                        opens_at = excluded.opens_at,
                        closes_at = excluded.closes_at,
                        updated_at = now()
                """, (season, n, opens, closes))
            for n in clearing:
                cur.execute("""
                    delete from keeper_windows where season_year = %s and phase = %s
                """, (season, n))
        conn.commit()

    said = []
    if wanted:
        said.append("%d window%s saved" % (len(wanted), "" if len(wanted) == 1 else "s"))
    if clearing:
        said.append("Keeper %s cleared"
                    % ", ".join(str(n) for n in clearing))
    return RedirectResponse(
        url=f"/admin/keepers?season={season}&msg=" + quote(", ".join(said) + "."),
        status_code=303)


def adp_round_for(conn, season, player_id):
    """The ADP round a contract signed this season would be priced against.

    Thirteen where the season has no list or the player is not on it, which
    is what player_adp_rounds says a missing row means: a capped cost, never
    a cheaper one.
    """
    rows = query(conn, """
        select adp_round from player_adp_rounds
        where season_year = %s and player_id = %s
    """, (season, player_id))
    return rows[0]["adp_round"] if rows else None


def sign_contract(cur, sub, adp_round):
    """Turn an approved signing into the obligation it is, and return its id.

    A contract is created when the commissioner approves the submission that
    signs it -- not when the round resolves, because a plan becomes a pending
    submission that can still be edited or rejected. Nothing in the app wrote
    this table before: the 2026 selection produced six signings that existed
    only as a term_years on a submission, so 2027 would have seen six free
    choices where the league had three-year obligations.

    original_round is what the player costs in the signing season, which is
    the round on the submission after resolution has bumped it clear of the
    manager's other picks. The rows the history import wrote agree: every one
    of them has original_round equal to that season's selection cost.

    contract_round is the price of years two and three, least(original, adp
    round + 2) with the +2 capped at the thirteen rounds a draft has. A one
    year deal has no later year, so it has no later price.
    """
    later = None
    if sub["term_years"] == 3:
        capped = min((adp_round or 13) + 2, 13)
        later = min(sub["cost_round"], capped)
    cur.execute("""
        insert into keeper_contracts
            (player_id, owner_id, original_round, signed_season,
             contract_years, adp_round, contract_round, status)
        values (%s, %s, %s, %s, %s, %s, %s, 'active')
        returning contract_id
    """, (sub["player_id"], sub["owner_id"], sub["cost_round"],
          sub["season_year"], sub["term_years"], adp_round, later))
    return cur.fetchone()["contract_id"]


def sync_keeper_selections(conn, season):
    """Rebuild a season's keeper archive from its approved submissions.

    keeper_selections is what the league kept, and eleven things read it:
    eligibility, the four season maximum, the draft board, Three Oaths
    Sworn. Nothing in the app had ever written it -- only two hand-run
    import scripts -- so 2026 resolved three keeper rounds and left the
    archive empty.

    Derived rather than kept in step. A submission can be approved, edited,
    rejected or deleted from four routes, and a parallel record would have to
    be corrected in all four; miss one and the two drift, which is exactly
    the kind of silence this table failed in. Rebuilding is idempotent, so
    running it twice is running it once and running it after anything is
    always right.

    keeper_year counts seasons before this one, so a rebuild of an earlier
    season does not read its own output.
    """
    rows = query(conn, """
        select s.owner_id, s.player_id, s.cost_round, s.contract_id,
               t.team_id,
               coalesce((select max(ks.keeper_year) from keeper_selections ks
                          where ks.player_id = s.player_id
                            and ks.season_year < %(y)s), 0) + 1 as keeper_year
        from keeper_submissions s
        join teams t on t.owner_id = s.owner_id and t.season_year = s.season_year
        where s.season_year = %(y)s and s.status = 'approved'
          and s.player_id is not null
    """, {"y": season})
    with conn.cursor() as cur:
        cur.execute("delete from keeper_selections where season_year = %s", (season,))
        for r in rows:
            cur.execute("""
                insert into keeper_selections
                    (season_year, team_id, player_id, cost_round,
                     keeper_year, contract_id)
                values (%s, %s, %s, %s, %s, %s)
            """, (season, r["team_id"], r["player_id"], r["cost_round"],
                  r["keeper_year"], r["contract_id"]))
    return len(rows)


def refresh_keeper_crests(conn, season):
    """Two crests are made of keeper data: Oathbreaker counts voids and Three
    Oaths Sworn counts contracts held at once. Both were only ever recomputed
    by score entry, which has nothing to do with either -- so cancelling a
    void in the offseason left the badge standing until somebody entered a
    week, which for a season that has not started is months.

    Called from every route that writes keeper_voids or keeper_selections.
    Swallowed the way the score-entry call is: a crest is a decoration, and
    failing to redraw one must never fail the keeper action that prompted it.
    """
    try:
        crestrules.recompute(conn, season)
    except Exception:
        log.exception("keeper crest refresh failed for %s", season)
    # Three Oaths Sworn is a held crest and rings a sigil, so the avatar
    # registry has to be told. Outside the except, as with the other two.
    bust_owner_caches()


@app.post("/admin/keepers/resolve")
async def admin_keeper_resolve(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    phase = int(form["phase"])

    with get_db() as conn:
        actions, err = resolve_keeper_phase(conn, season, phase, apply=True)
        if not err:
            # Resolution approves the automatic rows outright -- a contract
            # being kept, a forfeit -- so the archive moves with it.
            sync_keeper_selections(conn, season)
            conn.commit()
            # Selections have just become real, so Three Oaths Sworn may have
            # changed for whoever a contract landed on.
            refresh_keeper_crests(conn, season)

    if err:
        return RedirectResponse(
            url=f"/admin/keepers?season={season}&error={quote(err)}", status_code=303)
    written = sum(1 for a in actions if a["kind"] != "leave")
    return RedirectResponse(
        url=f"/admin/keepers?season={season}&msg=" +
            quote(f"Keeper {phase} resolved, {written} rows written"),
        status_code=303)


@app.post("/admin/keepers/review")
async def admin_keeper_review(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    me = request.session.get("owner_id")
    form = await request.form()
    season = int(form["season"])
    approve = form.get("action") == "approve"

    # Rejecting deletes, so an empty selection must not come back saying
    # "0 rejected and reopened" as though it had done the thing asked.
    chosen = form.getlist("submission")
    if not chosen:
        return RedirectResponse(
            url=f"/admin/keepers?season={season}&error=" +
                quote("Nothing was ticked, so nothing was "
                      + ("approved." if approve else "rejected.")),
            status_code=303)

    with get_db() as conn:
        with conn.cursor() as cur:
            for sid in chosen:
                if approve:
                    # A signing becomes a contract here, at the moment
                    # somebody approves it, with the ADP round that was on
                    # screen when they did.
                    rows = query(conn, """
                        select submission_id, season_year, owner_id, player_id,
                               cost_round, term_years, contract_id
                        from keeper_submissions
                        where submission_id = %s and season_year = %s
                    """, (int(sid), season))
                    sub = rows[0] if rows else None
                    if (sub and sub["term_years"] and sub["player_id"]
                            and not sub["contract_id"]):
                        raw = (form.get("adp_%s" % sid) or "").strip()
                        adp = int(raw) if raw.isdigit() else None
                        if adp is not None and not 1 <= adp <= 20:
                            adp = None
                        # term_years and contract_id are exclusive by
                        # constraint, and rightly: a term is a request to
                        # sign and a contract id is the obligation that
                        # request became. Signing turns the one into the
                        # other, and the years live on the contract.
                        cur.execute("""
                            update keeper_submissions
                            set contract_id = %s, term_years = null
                            where submission_id = %s
                        """, (sign_contract(cur, sub, adp), int(sid)))
                    cur.execute("""
                        update keeper_submissions
                        set status = 'approved', reviewed_by = %s, reviewed_at = now()
                        where submission_id = %s and season_year = %s
                    """, (me, int(sid), season))
                else:
                    cur.execute("""
                        delete from keeper_submissions
                        where submission_id = %s and season_year = %s
                    """, (int(sid), season))
        conn.commit()
        # The archive is derived from what is approved, so every route that
        # changes that has to say so. This is one of four.
        sync_keeper_selections(conn, season)
        conn.commit()

    n = len(chosen)
    word = "approved" if approve else "rejected and reopened"
    return RedirectResponse(
        url=f"/admin/keepers?season={season}&msg=" + quote(f"{n} {word}"),
        status_code=303)


@app.post("/admin/keepers/edit")
async def admin_keeper_edit(request: Request):
    """Override one submission, or take it away.

    Everything here arrives from a form and every field of it is checked.
    The database's own constraints were doing that job -- round 1 to 13,
    a term of one year or three, a player that exists -- which meant an
    ordinary typo came back as an unhandled 500 with no message and no way
    out. They stay as the last line; these are the first.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    me = request.session.get("owner_id")
    form = await request.form()
    sid = int(form["submission_id"])
    action = form.get("action")

    with get_db() as conn:
        # The season is the submission's own, not the hidden field's. Posting
        # a season that did not match matched no rows and still reported
        # "Submission updated", which is the worst of both.
        rows = query(conn, """
            select season_year, phase, owner_id, player_id, cost_round,
                   term_years, origin
            from keeper_submissions where submission_id = %s
        """, (sid,))
        if not rows:
            raise HTTPException(status_code=404, detail="No such submission")
        sub = rows[0]
        season = sub["season_year"]

        def bad(msg):
            return RedirectResponse(
                url="/admin/keepers/edit/%d?error=%s" % (sid, quote(msg)),
                status_code=303)

        if action == "delete":
            with conn.cursor() as cur:
                cur.execute("""
                    delete from keeper_submissions where submission_id = %s
                """, (sid,))
            conn.commit()
            sync_keeper_selections(conn, season)
            conn.commit()
            return RedirectResponse(
                url=f"/admin/keepers?season={season}&msg=" +
                    quote("Submission removed, that keeper round is open again"),
                status_code=303)

        raw = (form.get("player_id") or "").strip()
        rd = (form.get("cost_round") or "").strip()
        term = (form.get("term_years") or "").strip()
        status = form.get("status") or "approved"
        note = (form.get("note") or "").strip() or "edited by admin"

        if status not in ("approved", "pending"):
            return bad("That is not a status this page sets.")
        if term and term not in ("1", "3"):
            return bad("A contract is one year or three.")

        if not raw:
            with conn.cursor() as cur:
                cur.execute("""
                    update keeper_submissions
                    set player_id = null, cost_round = null, term_years = null,
                        contract_id = null, origin = 'forfeit', status = 'approved',
                        note = %s, reviewed_by = %s, reviewed_at = now()
                    where submission_id = %s
                """, (note, me, sid))
            conn.commit()
            sync_keeper_selections(conn, season)
            conn.commit()
            return RedirectResponse(
                url=f"/admin/keepers?season={season}&msg=" +
                    quote("Submission updated"), status_code=303)

        if not rd:
            return bad("A round is required when a player is set.")
        if not rd.isdigit() or not 1 <= int(rd) <= 13:
            return bad("A round is a number from 1 to 13.")

        # The player has to be one this page offered. The dropdown is built
        # from that manager's eligibility, and without checking it the id was
        # taken on trust: another manager's keeper saved happily, which is
        # the same hole the assembly ballot closes by name.
        allowed = {r["player_id"] for r in query(conn, """
            select player_id from keeper_eligibility
            where for_season = %s and owner_id = %s
        """, (season, sub["owner_id"]))}
        if sub["player_id"]:
            allowed.add(sub["player_id"])   # whoever is on it already
        if not raw.isdigit() or int(raw) not in allowed:
            return bad("That player is not one of this manager's to keep.")

        # An admin who actually changed the pick owns it. Leaving origin as
        # 'plan' after one meant the Settled table credited a manager with a
        # keeper they never chose. Approving one unaltered is not a change
        # and keeps whatever it was.
        picked = (int(raw), int(rd), int(term) if term else None)
        origin = sub["origin"]
        if picked != (sub["player_id"], sub["cost_round"], sub["term_years"]):
            origin = "manual"
        elif origin == "forfeit":
            origin = "manual"

        with conn.cursor() as cur:
            cur.execute("""
                update keeper_submissions
                set player_id = %s, cost_round = %s, term_years = %s,
                    origin = %s, status = %s, note = %s,
                    reviewed_by = %s, reviewed_at = now()
                where submission_id = %s
            """, picked + (origin, status, note, me, sid))
        conn.commit()
        sync_keeper_selections(conn, season)
        conn.commit()

    return RedirectResponse(
        url=f"/admin/keepers?season={season}&msg=" + quote("Submission updated"),
        status_code=303)


@app.get("/admin/keepers/edit/{sid}", response_class=HTMLResponse)
def admin_keeper_edit_form(request: Request, sid: int):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")

    with get_db() as conn:
        rows = query(conn, """
            select s.*, o.username, p.full_name
            from keeper_submissions s
            join owners o on o.owner_id = s.owner_id
            left join players p on p.player_id = s.player_id
            where s.submission_id = %s
        """, (sid,))
        if not rows:
            raise HTTPException(status_code=404, detail="No such submission")
        sub = rows[0]

        options = query(conn, """
            select player_id, full_name, position, state, cost_round
            from keeper_eligibility
            where for_season = %s and owner_id = %s
            order by state, cost_round nulls last, full_name
        """, (sub["season_year"], sub["owner_id"]))

        used = query(conn, """
            select phase, cost_round, player_id from keeper_submissions
            where season_year = %s and owner_id = %s and submission_id <> %s
            order by phase
        """, (sub["season_year"], sub["owner_id"], sid))

    # The round this pick costs, against the rounds their other picks cost.
    # A duplicate is allowed here on purpose -- an override is the one place
    # the rule bends -- but the page used to carry a standing caveat saying
    # it was not checked, which is not the same as telling anybody they have
    # just done it. Named, it is worth reading.
    clash = [u for u in used if u["cost_round"]
             and u["cost_round"] == sub["cost_round"]]
    return templates.TemplateResponse(
        request=request, name="admin_keeper_edit.html",
        context={"sub": sub, "options": options, "used": used,
                 "clash": clash})


def _save_plans(cur, season, target, me, form):
    cur.execute("""
        select phase, resolved_at from keeper_windows where season_year = %s
    """, (season,))
    resolved = {r["phase"] for r in cur.fetchall() if r["resolved_at"]}

    cur.execute("""
        select phase from keeper_submissions
        where season_year = %s and owner_id = %s
    """, (season, target))
    submitted = {r["phase"] for r in cur.fetchall()}

    for n in (1, 2, 3):
        if n in resolved or n in submitted:
            continue
        raw = (form.get(f"p{n}_player") or "").strip()
        term = (form.get(f"p{n}_term") or "").strip()
        cur.execute("""
            delete from keeper_plans
            where season_year = %s and phase = %s and owner_id = %s
        """, (season, n, target))
        if raw:
            cur.execute("""
                insert into keeper_plans
                    (season_year, phase, owner_id, player_id, term_years, updated_by)
                values (%s, %s, %s, %s, %s, %s)
            """, (season, n, target, int(raw), int(term) if term else None, me))

    if 1 not in resolved and 1 not in submitted:
        cur.execute("""
            delete from keeper_voids
            where season_year = %s and owner_id = %s and confirmed_at is null
        """, (season, target))
        for cid in form.getlist("void"):
            cur.execute("""
                insert into keeper_voids
                    (season_year, contract_id, owner_id, penalty_round)
                select %s, k.contract_id, k.owner_id, k.void_penalty_round
                from keeper_eligibility k
                where k.for_season = %s and k.contract_id = %s and k.owner_id = %s
                on conflict do nothing
            """, (season, season, int(cid), target))


def _rounds_taken(cur, season, target, before_phase):
    taken = set()
    cur.execute("""
        select phase, cost_round from keeper_submissions
        where season_year = %s and owner_id = %s and cost_round is not null
    """, (season, target))
    for r in cur.fetchall():
        if r["phase"] < before_phase:
            taken.add(r["cost_round"])
    cur.execute("""
        select phase, cost_round from keeper_phase_plan
        where season_year = %s and owner_id = %s
    """, (season, target))
    for r in cur.fetchall():
        if r["phase"] < before_phase:
            taken.add(r["cost_round"])
    cur.execute("""
        select penalty_round from keeper_voids
        where season_year = %s and owner_id = %s
    """, (season, target))
    for r in cur.fetchall():
        taken.add(r["penalty_round"])
    return taken


@app.post("/keepers/submit")
async def submit_phase(request: Request):
    from urllib.parse import quote
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))
    form = await request.form()
    season = int(form["season"])
    target = int(form.get("owner") or me)
    phase = int(form["phase"])

    if target != me and not is_admin:
        raise HTTPException(status_code=403, detail="Not your selection")

    err = None
    with get_db() as conn:
        with conn.cursor() as cur:
            _save_plans(cur, season, target, me, form)

            cur.execute("""
                select resolved_at, (now() between opens_at and closes_at) as is_open
                from keeper_windows where season_year = %s and phase = %s
            """, (season, phase))
            win = cur.fetchone()
            if not win:
                err = "No such keeper round."
            elif win["resolved_at"]:
                err = f"Keeper Round {phase} has already closed."
            elif not win["is_open"] and not is_admin:
                err = f"The Keeper Round {phase} window is not open."

            if not err:
                cur.execute("""
                    select 1 from keeper_submissions
                    where season_year = %s and phase = %s and owner_id = %s
                """, (season, phase, target))
                if cur.fetchone():
                    err = f"Keeper Round {phase} is already submitted."

            if not err and phase == 1:
                cur.execute("""
                    select count(*) as n from keeper_voids
                    where season_year = %s and owner_id = %s and confirmed_at is null
                """, (season, target))
                if cur.fetchone()["n"]:
                    err = ("Submit or clear your void first. Voiding changes which "
                           "rounds are available.")

            if not err:
                cur.execute("""
                    select player_id from keeper_phase_plan
                    where season_year = %s and owner_id = %s and phase = %s
                """, (season, target, phase))
                if cur.fetchone():
                    err = (f"Keeper Round {phase} is filled by a contract. "
                           "It submits itself when the window closes.")

            planned = None
            elig = None
            if not err:
                cur.execute("""
                    select player_id, term_years from keeper_plans
                    where season_year = %s and owner_id = %s and phase = %s
                """, (season, target, phase))
                planned = cur.fetchone()
                if not planned or not planned["player_id"]:
                    err = f"Choose a player for Keeper Round {phase} first."

            if not err:
                cur.execute("""
                    select full_name, state, cost_round from keeper_eligibility
                    where for_season = %s and owner_id = %s and player_id = %s
                """, (season, target, planned["player_id"]))
                elig = cur.fetchone()
                if not elig or elig["state"] not in ("free", "must_sign"):
                    err = "That player is not eligible."
                elif elig["state"] == "must_sign" and not planned["term_years"]:
                    err = f"Choose a contract term for {elig['full_name']}."

            if not err:
                taken = _rounds_taken(cur, season, target, phase)
                want = elig["cost_round"]
                rd = next_free_round(want, taken)
                if rd is None:
                    err = (f"{elig['full_name']} cannot be kept, "
                           f"no free round at or below R{want}.")
                else:
                    note = "submitted manually"
                    if rd != want:
                        note += f", moved from R{want} which is taken"
                    cur.execute("""
                        insert into keeper_submissions
                            (season_year, phase, owner_id, player_id, cost_round,
                             term_years, origin, status, note)
                        values (%s, %s, %s, %s, %s, %s, 'manual', 'pending', %s)
                    """, (season, phase, target, planned["player_id"], rd,
                          planned["term_years"], note))
        conn.commit()

    url = f"/keepers?season={season}&owner={target}"
    url += ("&error=" + quote(err) if err
            else "&msg=" + quote(f"Keeper Round {phase} submitted and locked"))
    return RedirectResponse(url=url, status_code=303)



@app.post("/keepers/forfeit")
async def forfeit_phase(request: Request):
    """Give up one round on purpose, rather than by missing it.

    A forfeit already existed, but only as something resolution did to you
    when a window shut with nothing in it. There was no way to say "I am not
    keeping anyone this round" and have it recorded, which an owner with one
    player worth keeping and three rounds to fill wants to do.

    **It settles one round and nothing else.** Rounds are filled
    independently -- contracts take the earliest ones, free choices fill what
    is left -- so giving up round two leaves round three exactly as it was.
    The same guards as a submission, because it is one: a row with no player
    against it, auto-approved the way resolution's own forfeits are.
    """
    from urllib.parse import quote
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))
    form = await request.form()
    season = int(form["season"])
    target = int(form.get("owner") or me)
    phase = int(form["phase"])

    if target != me and not is_admin:
        raise HTTPException(status_code=403, detail="Not your selection")

    err = None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select resolved_at, (now() between opens_at and closes_at) as is_open
                from keeper_windows where season_year = %s and phase = %s
            """, (season, phase))
            win = cur.fetchone()
            if not win:
                err = "No such round."
            elif win["resolved_at"]:
                err = f"Keeper Round {phase} has already closed."
            elif not win["is_open"] and not is_admin:
                err = f"The Keeper Round {phase} window is not open."

            if not err:
                cur.execute("""
                    select 1 from keeper_submissions
                    where season_year = %s and phase = %s and owner_id = %s
                """, (season, phase, target))
                if cur.fetchone():
                    err = f"Keeper Round {phase} is already submitted."

            if not err:
                cur.execute("""
                    select player_id from keeper_phase_plan
                    where season_year = %s and owner_id = %s and phase = %s
                """, (season, target, phase))
                if cur.fetchone():
                    err = (f"Keeper Round {phase} is filled by a contract. "
                           "A contract is an obligation; void it instead.")

            if not err and phase == 1:
                cur.execute("""
                    select count(*) as n from keeper_voids
                    where season_year = %s and owner_id = %s and confirmed_at is null
                """, (season, target))
                if cur.fetchone()["n"]:
                    err = ("Submit or clear your void first. Voiding changes "
                           "which rounds are available.")

            if not err:
                cur.execute("""
                    insert into keeper_submissions
                        (season_year, phase, owner_id, origin, status, note)
                    values (%s, %s, %s, 'forfeit', 'approved', %s)
                """, (season, phase, target, "forfeited deliberately"))
                # The plan for this round is spent. The others are untouched:
                # forfeiting one round is not forfeiting the rest.
                cur.execute("""
                    delete from keeper_plans
                    where season_year = %s and phase = %s and owner_id = %s
                """, (season, phase, target))
        conn.commit()

    url = f"/keepers?season={season}&owner={target}"
    url += ("&error=" + quote(err) if err
            else "&msg=" + quote(f"Keeper Round {phase} forfeited"))
    return RedirectResponse(url=url, status_code=303)


@app.post("/admin/keepers/reset")
async def admin_keeper_reset(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    scope = form.get("scope")
    owner_id = form.get("owner_id")

    if not form.get("confirm"):
        return RedirectResponse(
            url=f"/admin/keepers?season={season}&error=" +
                quote("Tick the confirm box first"), status_code=303)

    # The manager list is built from keeper_eligibility, which is empty for a
    # season that predates keepers. An empty <select> posts no owner_id at
    # all, and `scope == "owner" and owner_id` then fell through to the else
    # -- so "Reset this manager" quietly reset the whole season. Refuse
    # instead: the two buttons say different things and must do them.
    if scope == "owner" and not owner_id:
        return RedirectResponse(
            url=f"/admin/keepers?season={season}&error=" +
                quote(f"No manager to reset: {season} has no keeper "
                      "eligibility of its own."), status_code=303)

    with get_db() as conn:
        with conn.cursor() as cur:
            if scope == "owner":
                oid = int(owner_id)
                cur.execute("""
                    delete from keeper_submissions
                    where season_year = %s and owner_id = %s
                """, (season, oid))
                cur.execute("""
                    delete from keeper_plans
                    where season_year = %s and owner_id = %s
                """, (season, oid))
                cur.execute("""
                    delete from keeper_voids
                    where season_year = %s and owner_id = %s
                """, (season, oid))
                cur.execute("select username from owners where owner_id = %s", (oid,))
                row = cur.fetchone()
                what = f"{row['username'] if row else oid} reset"
            else:
                cur.execute("delete from keeper_submissions where season_year = %s",
                            (season,))
                cur.execute("delete from keeper_plans where season_year = %s",
                            (season,))
                cur.execute("delete from keeper_voids where season_year = %s",
                            (season,))
                cur.execute("""
                    update keeper_windows set resolved_at = null, updated_at = now()
                    where season_year = %s
                """, (season,))
                what = f"all of {season} reset, keeper rounds reopened"
        conn.commit()

    return RedirectResponse(
        url=f"/admin/keepers?season={season}&msg=" + quote(what), status_code=303)



@app.get("/draft-order", response_class=HTMLResponse)
def draft_order(request: Request, season: int = 0, msg: str = "", error: str = ""):
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))

    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]

        rows = query(conn, """
            select * from draft_order_state
            where season_year = %s order by lottery_position
        """, (season,))

        size = query(conn, "select team_count from seasons where season_year = %s",
                     (season,))
        team_count = size[0]["team_count"] if size else 12

        # Shown so the weighting is checkable rather than taken on trust.
        _, _, finishes, weights, newcomers = lottery_entry(conn, season)

        # The same as the draft prep and season pages: a sigil here wears
        # what its manager held when the season being looked at closed, not
        # what they hold today.
        rings = season_rings(conn, season)

    for r in rows:
        r["finish"] = finishes.get(r["owner_id"])
        r["ballots"] = weights.get(r["owner_id"])
        r["is_new"] = r["owner_id"] in newcomers
    ballot_total = sum(weights.values())

    taken = {r["slot"]: r["username"] for r in rows if r["slot"]}
    on_clock = next((r for r in rows if r["is_on_the_clock"]), None)
    my_turn = bool(on_clock and on_clock["owner_id"] == me)

    # Who follows, so the room knows who to look at next. The next unfilled
    # row rather than simply the next row, because an admin can set a slot
    # out of order and that row is already done.
    on_deck = None
    if on_clock:
        at = next(i for i, r in enumerate(rows) if r["is_on_the_clock"])
        on_deck = next((r for r in rows[at + 1:] if not r["slot"]), None)

    token = _page_rings.set(rings) if rings else None
    try:
        return templates.TemplateResponse(
            request=request, name="draft_order.html",
            context={"years": years, "season": season, "rows": rows,
                     "slots": list(range(1, team_count + 1)), "taken": taken,
                     "on_clock": on_clock, "on_deck": on_deck,
                     "my_turn": my_turn, "chosen": len(taken),
                     "entrants": len(rows), "ballot_total": ballot_total,
                     "prev_season": season - 1, "is_admin": is_admin,
                     "me": me, "msg": msg, "error": error})
    finally:
        if token is not None:
            _page_rings.reset(token)


@app.post("/draft-order/pick")
async def draft_order_pick(request: Request):
    from urllib.parse import quote
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))
    form = await request.form()
    season = int(form["season"])
    target = int(form.get("owner_id") or me)

    # The radio carries required, so an empty confirm is refused by the
    # browser. A post that arrives without one came from somewhere else.
    slot = int(form["slot"]) if form.get("slot") else 0
    if not slot:
        return RedirectResponse(
            url=f"/draft-order?season={season}&error=" + quote("Choose a slot first"),
            status_code=303)

    err = None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select owner_id, slot, is_on_the_clock from draft_order_state
                where season_year = %s and owner_id = %s
            """, (season, target))
            row = cur.fetchone()
            if not row:
                err = "That manager is not in the draft order."
            elif row["slot"]:
                err = "They have already chosen."
            elif not row["is_on_the_clock"] and not is_admin:
                err = "It is not their turn."
            elif target != me and not is_admin:
                err = "You can only pick for yourself."

            if not err:
                cur.execute("""
                    select username from draft_order_state
                    where season_year = %s and slot = %s
                """, (season, slot))
                clash = cur.fetchone()
                if clash:
                    err = f"Slot {slot} is already taken by {clash['username']}."

            if not err:
                cur.execute("""
                    update draft_order
                    set slot = %s, chosen_at = now(), chosen_by = %s
                    where season_year = %s and owner_id = %s
                """, (slot, me, season, target))
        conn.commit()

    url = f"/draft-order?season={season}"
    url += "&error=" + quote(err) if err else "&msg=" + quote(f"Slot {slot} taken")
    return RedirectResponse(url=url, status_code=303)


# Ballots by last season's finish: 1 for a top-three finish, 2 for 4th-6th,
# 3 for 7th and below. Twelve managers put 27 ballots in the hat.
LOTTERY_TIERS = ((3, 1), (6, 2))
LOTTERY_TAIL_BALLOTS = 3


def lottery_ballots(finish):
    """None means no finish to go on -- a new manager, who does not draw."""
    if finish is None:
        return None
    for limit, ballots in LOTTERY_TIERS:
        if finish <= limit:
            return ballots
    return LOTTERY_TAIL_BALLOTS


def draw_lottery(ballots, rng):
    """Pull names from the hat weighted by ballots, without replacement.

    Once a manager is drawn they are placed, and their remaining ballots
    leave the hat with them.
    """
    pool = list(ballots)
    order = []
    while pool:
        total = sum(ballots[o] for o in pool)
        pick = rng.randrange(total)
        run = 0
        for o in pool:
            run += ballots[o]
            if pick < run:
                order.append(o)
                pool.remove(o)
                break
    return order


def lottery_entry(conn, season):
    """Who is drawing, how many ballots each, and who skips the draw."""
    entrants = query(conn, """
        select t.owner_id, o.username
        from teams t join owners o on o.owner_id = t.owner_id
        where t.season_year = %s order by o.username
    """, (season,))
    finishes = {r["owner_id"]: r["final_rank"] for r in query(conn, """
        select t.owner_id, fs.final_rank
        from final_standings fs
        join teams t on t.team_id = fs.team_id
        where fs.season_year = %s
    """, (season - 1,))}

    ids = [e["owner_id"] for e in entrants]
    names = {e["owner_id"]: e["username"] for e in entrants}

    # With no ranked previous season there is nothing to weight by, and
    # nobody is meaningfully new, so everyone draws on equal terms.
    if not finishes:
        return ids, names, {}, {o: 1 for o in ids}, {}

    newcomers = [o for o in ids if finishes.get(o) is None]
    weights = {o: lottery_ballots(finishes[o]) for o in ids if o not in newcomers}
    return ids, names, finishes, weights, newcomers


@app.post("/admin/draft-order/lottery")
async def admin_draft_lottery(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])

    with get_db() as conn:
        # Drawing over an existing order was its own quiet way to lose one.
        # Removing and then drawing is the same thing in two visible steps,
        # and the page only offers whichever of the two applies.
        drawn = query(conn, "select count(*) as n from draft_order "
                            "where season_year = %s", (season,))[0]["n"]
        if drawn:
            return RedirectResponse(
                url=f"/draft-order?season={season}&error=" +
                    quote(f"{season} already has a lottery. Remove it first."),
                status_code=303)

        ids, names, _, weights, newcomers = lottery_entry(conn, season)
        if not ids:
            return RedirectResponse(
                url=f"/draft-order?season={season}&error=" +
                    quote(f"No teams entered for {season}."), status_code=303)

        rng = _random.Random()
        # A new manager skips the draw entirely and chooses first. More than
        # one, and they settle it between themselves at random.
        newcomers = list(newcomers)
        rng.shuffle(newcomers)
        order = newcomers + draw_lottery(weights, rng)

        with conn.cursor() as cur:
            cur.execute("delete from draft_order where season_year = %s", (season,))
            for position, oid in enumerate(order, start=1):
                cur.execute("""
                    insert into draft_order
                        (season_year, owner_id, lottery_position)
                    values (%s, %s, %s)
                """, (season, oid, position))
        conn.commit()

    msg = f"Lottery drawn for {len(order)} managers"
    if newcomers:
        msg += f". {', '.join(names[o] for o in newcomers)} first, as new"
    return RedirectResponse(
        url=f"/draft-order?season={season}&msg=" + quote(msg), status_code=303)


@app.post("/admin/draft-order/clear")
async def admin_draft_clear(request: Request):
    """Remove the lottery entirely, back to a season that has not drawn one.

    Distinct from drawing again, which replaces the order and keeps twelve
    rows. This deletes them, which is what you want when the lottery was run
    for the wrong season or run too early.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])

    with get_db() as conn:
        # Counted before the delete, so the message can say what was actually
        # lost rather than implying slots went with it when none had been
        # chosen.
        had = query(conn, """
            select count(*) as entrants, count(slot) as picked
            from draft_order where season_year = %s
        """, (season,))[0]
        with conn.cursor() as cur:
            cur.execute("delete from draft_order where season_year = %s",
                        (season,))
        conn.commit()

    if not had["entrants"]:
        msg = f"No lottery to remove for {season}."
    elif had["picked"]:
        msg = (f"Lottery removed for {season}. {had['entrants']} entrants, "
               f"{had['picked']} of whom had chosen a slot.")
    else:
        msg = (f"Lottery removed for {season}. {had['entrants']} entrants, "
               f"none of whom had chosen yet.")
    return RedirectResponse(
        url=f"/draft-order?season={season}&msg=" + quote(msg), status_code=303)


@app.post("/admin/draft-order/set")
async def admin_draft_set(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    me = request.session.get("owner_id")
    form = await request.form()
    season = int(form["season"])

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                update draft_order set slot = null, chosen_at = null, chosen_by = null
                where season_year = %s
            """, (season,))
            for key in form.keys():
                if not key.startswith("slot_"):
                    continue
                raw = (form.get(key) or "").strip()
                if not raw:
                    continue
                oid = int(key.split("_", 1)[1])
                cur.execute("""
                    update draft_order
                    set slot = %s, chosen_at = now(), chosen_by = %s
                    where season_year = %s and owner_id = %s
                """, (int(raw), me, season, oid))
        conn.commit()

    return RedirectResponse(
        url=f"/draft-order?season={season}&msg=" + quote("Slots updated"),
        status_code=303)



@app.get("/draft-prep", response_class=HTMLResponse)
def draft_prep(request: Request, season: int = 0, msg: str = "", error: str = ""):
    # No is_admin here. Nothing on this page is gated: what it shows is the
    # league's own record, and what it lets you change is your own session.
    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]

        # Everyone in the lottery, whether or not they have taken a slot.
        # Filtering on a slot here was the page's central fault: a manager
        # who had not chosen yet vanished from both grids, keepers and all,
        # and keepers have nothing to do with choosing a draft slot.
        entrants = query(conn, """
            select d.owner_id, o.username, d.slot, d.lottery_position
            from draft_order d join owners o on o.owner_id = d.owner_id
            where d.season_year = %s
            order by d.lottery_position
        """, (season,))

        size = query(conn, """
            select team_count, keeper_count, is_complete
            from seasons where season_year = %s
        """, (season,))
        team_count = size[0]["team_count"] if size else 12
        # The league's own number rather than a 3 written in here. 2022 ran
        # with no keepers at all and the column says so.
        keeper_count = (size[0]["keeper_count"] if size else 3) or 0
        # A finished season is a record, not a plan. Its keepers live in
        # keeper_selections, written when the year closed. keeper_eligibility
        # only ever holds the season being prepped and keeper_submissions is
        # the queue for it, which is why reading those for 2023 drew a board
        # with nothing on it.
        finished = bool(size and size[0]["is_complete"])

        voided = {r["contract_id"] for r in query(conn, """
            select contract_id from keeper_voids where season_year = %s
        """, (season,))}

        elig = query(conn, """
            select k.owner_id, o.username, k.player_id, k.full_name, k.position,
                   k.state, k.cost_round, k.contract_id, k.final_season,
                   k.contract_price_later
            from keeper_eligibility k
            join owners o on o.owner_id = k.owner_id
            where k.for_season = %s and k.state in ('free', 'must_sign', 'contract')
            order by o.username, k.cost_round, k.full_name
        """, (season,))

        if finished:
            real = query(conn, """
                select t.owner_id, ks.cost_round, ks.player_id, ks.keeper_year,
                       p.full_name, p.position, null::smallint as term_years
                from keeper_selections ks
                join teams t on t.team_id = ks.team_id
                            and t.season_year = ks.season_year
                join players p on p.player_id = ks.player_id
                where ks.season_year = %s
            """, (season,))
        else:
            real = query(conn, """
                select s.owner_id, s.cost_round, s.term_years, s.player_id,
                       p.full_name, p.position, null::smallint as keeper_year
                from keeper_submissions s
                join players p on p.player_id = s.player_id
                where s.season_year = %s and s.status = 'approved'
                  and s.player_id is not null
            """, (season,))

        # Every sigil on the page wears what its manager held when this
        # season closed, the way the season page does. Without it a board
        # from 2023 came out wearing today's crowns, which is a different
        # story about a draft that happened three years ago. A season still
        # being played returns nothing here and keeps today's rings, which
        # is the right answer for it.
        rings = season_rings(conn, season)

        # Placeholders live in the reader's own session, not the database.
        # They are a what-if -- "say Chris keeps Mahomes at R1, where does
        # that leave my third round" -- and a what-if one person is trying
        # should not appear on eleven other screens, let alone be deletable
        # from them. Nothing shared means nothing to authorise.
        #
        # The round trip stays, so the board's numbering is still worked out
        # once, in Python, rather than a second copy of it in the browser.
        held_ids = [] if finished else [int(x) for x in
                    (request.session.get("prep") or {}).get(str(season), [])]
        holds = query(conn, """
            select k.owner_id, k.player_id, k.full_name, k.position, k.cost_round
            from keeper_eligibility k
            where k.for_season = %s and k.player_id = any(%s)
        """, (season, held_ids)) if held_ids else []

        voids = query(conn, """
            select v.owner_id, v.penalty_round, p.full_name, v.confirmed_at
            from keeper_voids v
            join keeper_contracts c on c.contract_id = v.contract_id
            join players p on p.player_id = c.player_id
            where v.season_year = %s
        """, (season,))

    contracts = [e for e in elig
                 if e["state"] == "contract" and e["contract_id"] not in voided]

    # Two keepers wanting one round is not an error, it is a rule: the later
    # arrival moves up to the next free, more expensive round, and a player
    # already under contract never moves. Up the board is down the number,
    # and there is nothing above round one -- which is why two round-one
    # keepers are impossible and say so on /rules.
    #
    # setdefault used to drop the loser of a collision on the floor, so a
    # second waiver pickup at R13 simply never appeared.
    cells = {}
    taken = {}
    placed = {}

    def claim(oid, want, payload, movable):
        """Put a keeper on the board, moving it up if its round is spoken for."""
        seats = taken.setdefault(oid, set())
        got = next_free_round(want, seats) if movable else want
        if got is None:
            return None
        seats.add(got)
        cells[(oid, got)] = dict(payload, round=got, wanted=want)
        return got

    # Contracts and the defence a void forces are fixed points: an existing
    # obligation does not shuffle to make room for a new idea.
    for c in contracts:
        claim(c["owner_id"], c["cost_round"],
              {"name": c["full_name"], "kind": "real", "tag": "contract"}, False)
    for v in voids:
        claim(v["owner_id"], v["penalty_round"],
              {"name": "DEF (void)", "kind": "void", "tag": "void"}, False)
    for r in real:
        placed[("keeper", r["player_id"])] = claim(
            r["owner_id"], r["cost_round"],
            {"name": r["full_name"], "kind": "real", "tag": "keeper"}, True)
    # In the order they were added, so "later" means something.
    for h in sorted(holds, key=lambda x: held_ids.index(x["player_id"])):
        placed[("hold", h["player_id"])] = claim(
            h["owner_id"], h["cost_round"],
            {"name": h["full_name"], "kind": "hold", "tag": "placeholder"}, True)

    # The board is one column per draft slot, not per manager who has taken
    # one. A slot nobody holds still exists and still costs picks; it just
    # does not know yet whose keepers will sit in it.
    slots = list(range(1, team_count + 1))
    holder = {e["slot"]: e for e in entrants if e["slot"]}
    taken_by = {e["owner_id"] for e in entrants if e["slot"]}

    # Slots the reader has put someone in to see how it would look. Session
    # only, like the placeholders, and only ever over an empty slot: a slot
    # a manager has actually chosen is settled and is not the reader's to
    # move. Anything that has since been really taken -- the slot or the
    # manager -- drops out here rather than quietly overriding the truth.
    mock = {}
    for s, oid in ((request.session.get("prepslots") or {}).get(str(season), {})).items():
        s, oid = int(s), int(oid)
        if s in holder or oid in taken_by or s not in slots:
            continue
        who = next((e for e in entrants if e["owner_id"] == oid), None)
        if who and oid not in mock.values():
            mock[s] = oid

    seated = dict(holder)
    for s, oid in mock.items():
        seated[s] = next(e for e in entrants if e["owner_id"] == oid)

    columns = [{"slot": s,
                "owner_id": seated[s]["owner_id"] if s in seated else None,
                "username": seated[s]["username"] if s in seated else None}
               for s in slots]

    # The slots still free to be tried. One someone has really chosen never
    # appears: that one is settled.
    free_slots = [s for s in slots if s not in holder]

    board, n = [], 0
    for rnd in range(1, 14):
        seq = slots if rnd % 2 == 1 else list(reversed(slots))
        row = {}
        for s in seq:
            who = seated.get(s)
            c = cells.get((who["owner_id"], rnd)) if who else None
            if c:
                row[s] = dict(c, pick=None)
            else:
                n += 1
                row[s] = {"name": None, "pick": n,
                          "kind": "open" if who else "unclaimed"}
        board.append({"round": rnd, "cells": [row[s] for s in slots]})

    used = {r["player_id"] for r in real} | {h["player_id"] for h in holds}
    used |= {c["player_id"] for c in contracts}

    # Keyed on managers in lottery order, because every one of them has
    # keepers and only some of them have a slot. The board beside it is keyed
    # on slots; the two answer different questions and do not line up.
    by_owner = []
    for o in entrants:
        oid = o["owner_id"]
        by_owner.append({
            "username": o["username"], "slot": o["slot"], "owner_id": oid,
            "mock_slot": next((s for s, m in mock.items() if m == oid), None),
            "contracts": [c for c in contracts if c["owner_id"] == oid],
            "voids": [v for v in voids if v["owner_id"] == oid],
            "keepers": sorted([dict(r, round=placed.get(("keeper", r["player_id"])))
                               for r in real if r["owner_id"] == oid],
                              key=lambda x: (x["round"] is None, x["round"] or 0)),
            "holds": sorted([dict(h, round=placed.get(("hold", h["player_id"])))
                              for h in holds if h["owner_id"] == oid],
                             key=lambda x: (x["round"] is None, x["round"] or 0)),
            "options": [e for e in elig
                        if e["owner_id"] == oid
                        and e["state"] != "contract"
                        and e["player_id"] not in used],
        })
        # Contracts and approved keepers fill the same slots a placeholder
        # would, so a what-if has to respect the limit the season sets --
        # otherwise the board it draws is one that could never happen. Voids
        # do not count: voiding frees the slot, and the forced defence it
        # costs is a pick, not a keeper.
        row = by_owner[-1]
        row["kept"] = len(row["contracts"]) + len(row["keepers"]) + len(row["holds"])
        row["room"] = max(0, keeper_count - row["kept"])

    token = _page_rings.set(rings) if rings else None
    try:
        return templates.TemplateResponse(
            request=request, name="draft_prep.html",
            context={"years": years, "season": season, "entrants": entrants,
                     "columns": columns, "board": board, "by_owner": by_owner,
                     "chosen": len(holder), "team_count": team_count,
                     "held_count": len(holds),
                     "free_slots": free_slots, "mock": mock,
                     "keeper_count": keeper_count, "finished": finished,
                     "msg": msg, "error": error})
    finally:
        if token is not None:
            _page_rings.reset(token)


@app.post("/draft-prep/placeholder")
async def draft_prep_placeholder(request: Request):
    """Add, drop or clear the reader's own what-ifs.

    Nothing here is shared and nothing is written to the database, so there
    is nobody to authorise against: every path touches one session and that
    session is the caller's. What it used to do -- write a row any of the
    twelve could then delete, with a Clear all that took every manager's
    work in one unconfirmed click -- had no gate of any kind.

    It still posts and redirects rather than doing the work in the browser,
    because the board's pick numbering belongs in one place and that place
    is Python.
    """
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    action = form.get("action")
    key = str(season)

    prep = dict(request.session.get("prep") or {})
    held = [int(x) for x in prep.get(key, [])]
    err = None

    if action == "clear":
        held = []
    elif action == "remove":
        pid = int(form["player_id"])
        held = [x for x in held if x != pid]
    else:
        raw = (form.get("player_id") or "").strip()
        if not raw:
            err = "Pick a player first."
        else:
            pid = int(raw)
            with get_db() as conn:
                rows = query(conn, """
                    select owner_id, cost_round, full_name
                    from keeper_eligibility
                    where for_season = %s and player_id = %s
                """, (season, pid))
                mine = rows[0] if rows else None
                # What that manager already holds, against what the season
                # allows. The template hides the control at the limit; this
                # is the half that cannot be got round.
                limit, kept = 3, 0
                if mine:
                    seats = query(conn, """
                        select keeper_count from seasons where season_year = %s
                    """, (season,))
                    limit = (seats[0]["keeper_count"] if seats else 3) or 0
                    kept = query(conn, """
                        select count(*) n from keeper_eligibility k
                        where k.for_season = %s and k.owner_id = %s
                          and k.state = 'contract'
                          and k.contract_id not in (
                              select contract_id from keeper_voids
                              where season_year = %s)
                    """, (season, mine["owner_id"], season))[0]["n"]
                    kept += query(conn, """
                        select count(*) n from keeper_submissions
                        where season_year = %s and owner_id = %s
                          and status = 'approved' and player_id is not null
                    """, (season, mine["owner_id"]))[0]["n"]
                    kept += len(query(conn, """
                        select 1 from keeper_eligibility
                        where for_season = %s and owner_id = %s
                          and player_id = any(%s)
                    """, (season, mine["owner_id"], held)) if held else [])
                # Where this one would actually land. A round already spoken
                # for is not a refusal -- the newcomer moves up -- but if
                # every round above it is taken as well there is nowhere for
                # him to go, and round one has nothing above it at all.
                landing = mine["cost_round"] if mine else None
                if mine:
                    seats = set()
                    for r in query(conn, """
                        select cost_round from keeper_eligibility k
                        where k.for_season = %s and k.owner_id = %s
                          and k.state = 'contract'
                          and k.contract_id not in (
                              select contract_id from keeper_voids
                              where season_year = %s)
                        union all
                        select penalty_round from keeper_voids
                        where season_year = %s and owner_id = %s
                    """, (season, mine["owner_id"], season, season,
                          mine["owner_id"])):
                        seats.add(r["cost_round"])
                    movers = query(conn, """
                        select s.cost_round from keeper_submissions s
                        where s.season_year = %s and s.owner_id = %s
                          and s.status = 'approved' and s.player_id is not null
                    """, (season, mine["owner_id"]))
                    order = {p: i for i, p in enumerate(held)}
                    movers += sorted(query(conn, """
                        select player_id, cost_round from keeper_eligibility
                        where for_season = %s and owner_id = %s
                          and player_id = any(%s)
                    """, (season, mine["owner_id"], held)) if held else [],
                        key=lambda x: order.get(x["player_id"], 0))
                    for m in movers:
                        got = next_free_round(m["cost_round"], seats)
                        if got:
                            seats.add(got)
                    landing = next_free_round(mine["cost_round"], seats)
            if not mine:
                err = "That player is not eligible."
            elif pid in held:
                err = f"{mine['full_name']} is already on the board."
            elif kept >= limit:
                err = (f"That manager already has {kept} of {limit} keepers. "
                       "Take one off first.")
            elif landing is None:
                err = (f"Nowhere to put {mine['full_name']}. R"
                       f"{mine['cost_round']} and every round above it are "
                       "taken for that manager.")
            else:
                held.append(pid)

    if not err:
        prep[key] = held
        request.session["prep"] = prep

    url = f"/draft-prep?season={season}"
    if err:
        url += "&error=" + quote(err)
    return RedirectResponse(url=url, status_code=303)


@app.post("/draft-prep/slot")
async def draft_prep_slot(request: Request):
    """Seat a manager in an empty slot, or clear one, in the reader's session.

    A slot a manager has actually chosen is settled: it belongs to the draft
    order page, where taking it is a real act in front of eleven other people.
    This only ever fills a slot nobody has taken, and only for a manager who
    has not taken one, so nothing here can contradict the record.
    """
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    key = str(season)
    # Either side may be blank, and either blank means the same thing: take
    # whoever is in this seat out of it. The keeper grid posts a manager and
    # asks for a slot; a board column would post a slot and ask for a
    # manager. One route answers both.
    slot_raw = (form.get("slot") or "").strip()
    raw = (form.get("owner_id") or "").strip()

    book = dict(request.session.get("prepslots") or {})
    here = {int(s): int(o) for s, o in (book.get(key) or {}).items()}
    err = None

    with get_db() as conn:
        real = query(conn, """
            select owner_id, slot from draft_order where season_year = %s
        """, (season,))
    fixed_slots = {r["slot"] for r in real if r["slot"]}
    fixed_owners = {r["owner_id"] for r in real if r["slot"]}
    entered = {r["owner_id"] for r in real}

    slot = int(slot_raw) if slot_raw else None
    oid = int(raw) if raw else None

    if slot is not None and slot in fixed_slots:
        err = f"Slot {slot} has been chosen. That one is settled."
    elif oid is not None and oid in fixed_owners:
        err = "They have already chosen a slot."
    elif slot is None and oid is not None:
        here = {s: o for s, o in here.items() if o != oid}
    elif slot is not None and oid is None:
        here.pop(slot, None)
    elif slot is None and oid is None:
        err = "Nothing to seat."
    else:
        if oid not in entered:
            err = "That manager is not in the draft order."
        else:
            # One seat each, and one manager per seat: putting someone
            # somewhere takes them out of wherever the reader had them, and
            # turfs out whoever the reader had here.
            here = {s: o for s, o in here.items() if o != oid and s != slot}
            here[slot] = oid

    if not err:
        book[key] = {str(s): o for s, o in here.items()}
        request.session["prepslots"] = book

    url = f"/draft-prep?season={season}"
    if err:
        url += "&error=" + quote(err)
    return RedirectResponse(url=url, status_code=303)


@app.post("/keepers/void-submit")
async def submit_voids(request: Request):
    from urllib.parse import quote
    me = request.session.get("owner_id")
    is_admin = bool(request.session.get("is_admin"))
    form = await request.form()
    season = int(form["season"])
    target = int(form.get("owner") or me)

    if target != me and not is_admin:
        raise HTTPException(status_code=403, detail="Not your selection")

    err = None
    n = 0
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select resolved_at from keeper_windows
                where season_year = %s and phase = 1
            """, (season,))
            w = cur.fetchone()
            if w and w["resolved_at"]:
                err = "Keeper 1 has closed. Voids can no longer be submitted."
            else:
                wanted = [int(c) for c in form.getlist("void")]
                if not wanted:
                    err = "No contracts are marked for voiding."
                else:
                    cur.execute("""
                        delete from keeper_voids
                        where season_year = %s and owner_id = %s
                          and confirmed_at is null
                    """, (season, target))
                    for cid in wanted:
                        cur.execute("""
                            insert into keeper_voids
                                (season_year, contract_id, owner_id,
                                 penalty_round, confirmed_at)
                            select %s, k.contract_id, k.owner_id,
                                   k.void_penalty_round, now()
                            from keeper_eligibility k
                            where k.for_season = %s and k.contract_id = %s
                              and k.owner_id = %s
                            on conflict (season_year, contract_id) do update
                                set confirmed_at = now()
                        """, (season, season, cid, target))
                    cur.execute("""
                        delete from keeper_plans
                        where season_year = %s and owner_id = %s
                    """, (season, target))
                    cur.execute("""
                        select count(*) as n from keeper_voids
                        where season_year = %s and owner_id = %s
                          and confirmed_at is not null
                    """, (season, target))
                    n = cur.fetchone()["n"]
        conn.commit()
        # Voids just became binding, so Oathbreaker may have been earned.
        refresh_keeper_crests(conn, season)

    url = f"/keepers?season={season}&owner={target}"
    if err:
        url += "&error=" + quote(err)
    else:
        url += "&msg=" + quote(f"{n} void(s) submitted and now binding")
    return RedirectResponse(url=url, status_code=303)







def _plan_conflicts(cur, season, target, form):
    """Return a list of problems with the plan as submitted."""
    taken = set()
    cur.execute("""
        select cost_round from keeper_submissions
        where season_year = %s and owner_id = %s and cost_round is not null
    """, (season, target))
    for r in cur.fetchall():
        taken.add(r["cost_round"])

    cur.execute("""
        select phase, cost_round from keeper_phase_plan
        where season_year = %s and owner_id = %s
    """, (season, target))
    contract_rounds = {r["phase"]: r["cost_round"] for r in cur.fetchall()}
    taken |= set(contract_rounds.values())

    cur.execute("""
        select penalty_round from keeper_voids
        where season_year = %s and owner_id = %s
    """, (season, target))
    for r in cur.fetchall():
        taken.add(r["penalty_round"])

    problems, seen = [], {}
    for n in (1, 2, 3):
        raw = (form.get(f"p{n}_player") or "").strip()
        if not raw:
            continue
        pid = int(raw)
        cur.execute("""
            select full_name, cost_round, state from keeper_eligibility
            where for_season = %s and owner_id = %s and player_id = %s
        """, (season, target, pid))
        e = cur.fetchone()
        if not e:
            problems.append(f"Keeper {n}: that player is not eligible.")
            continue
        if pid in seen:
            problems.append(
                f"{e['full_name']} is planned in Keeper {seen[pid]} and Keeper {n}.")
            continue
        seen[pid] = n

        rd = next_free_round(e["cost_round"], taken)
        if rd is None:
            problems.append(
                f"{e['full_name']} costs R{e['cost_round']} and every round "
                "at or below it is already used. Free one up first.")
            continue
        taken.add(rd)
    return problems





@app.post("/admin/keepers/void")
async def admin_keeper_void(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    action = form.get("action")

    with get_db() as conn:
        with conn.cursor() as cur:
            if action == "cancel":
                cid = int(form["contract_id"])
                cur.execute("""
                    delete from keeper_voids
                    where season_year = %s and contract_id = %s
                """, (season, cid))
                what = "Void cancelled. The contract stands again."
            elif action == "unconfirm":
                cid = int(form["contract_id"])
                cur.execute("""
                    update keeper_voids set confirmed_at = null
                    where season_year = %s and contract_id = %s
                """, (season, cid))
                what = "Void reopened. The manager can now change or resubmit it."
            else:
                cid = int(form["contract_id"])
                cur.execute("""
                    select owner_id from keeper_eligibility
                    where for_season = %s and contract_id = %s
                """, (season, cid))
                row = cur.fetchone()
                oid = row["owner_id"] if row else None
                if oid is None:
                    conn.rollback()
                    return RedirectResponse(
                        url=f"/admin/keepers?season={season}&error=" +
                            quote("That contract is not active this season"),
                        status_code=303)
                cur.execute("""
                    insert into keeper_voids
                        (season_year, contract_id, owner_id, penalty_round, confirmed_at)
                    select %s, k.contract_id, k.owner_id, k.void_penalty_round, now()
                    from keeper_eligibility k
                    where k.for_season = %s and k.contract_id = %s and k.owner_id = %s
                    on conflict (season_year, contract_id) do update
                        set confirmed_at = now()
                """, (season, season, cid, oid))
                cur.execute("""
                    delete from keeper_plans where season_year = %s and owner_id = %s
                """, (season, oid))
                what = "Void added and confirmed. Their plans were cleared."
        conn.commit()
        # The route that prompted all this: cancelling a void leaves
        # Oathbreaker standing until something recomputes, and before this
        # the only thing that did was entering a week's scores.
        refresh_keeper_crests(conn, season)

    return RedirectResponse(
        url=f"/admin/keepers?season={season}&msg=" + quote(what), status_code=303)







RIVAL_WEIGHTS = {
    "regular": 1.0,
    "consolation": 2.0,
    "eleventh_place": 2.5,
    "ninth_place": 2.5,
    "seventh_place": 3.0,
    "fifth_place": 3.5,
    "quarterfinal": 5.0,
    "semifinal": 6.0,
    "third_place": 6.0,
    "championship": 10.0,
}
RIVAL_PRIOR_BONUS = 4.0
RIVAL_CLOSE_BONUS = 2.0
RIVAL_CLOSE_MARGIN = 10.0


def rivalry_scores(conn, season):
    """Pairwise rivalry score for every pair of owners active in `season`."""
    owners = query(conn, """
        select t.owner_id, o.username
        from teams t join owners o on o.owner_id = t.owner_id
        where t.season_year = %s order by o.username
    """, (season,))
    ids = [o["owner_id"] for o in owners]
    names = {o["owner_id"]: o["username"] for o in owners}

    games = query(conn, """
        select g.owner_id, g.opponent_owner_id, g.game_type,
               abs(g.points_for - g.points_against) as margin
        from game_log g
        where g.season_year <= %s
    """, (season,))

    priors = query(conn, """
        select owner_id, rival_owner_id, count(*) as n
        from rivalries where season_year < %s
        group by owner_id, rival_owner_id
    """, (season,))

    score = {}
    detail = {}
    for g in games:
        a, b = g["owner_id"], g["opponent_owner_id"]
        if a not in names or b not in names or a >= b:
            continue
        w = RIVAL_WEIGHTS.get(g["game_type"], 1.0)
        if g["margin"] is not None and float(g["margin"]) <= RIVAL_CLOSE_MARGIN:
            w += RIVAL_CLOSE_BONUS
        key = (a, b)
        score[key] = score.get(key, 0.0) + w
        d = detail.setdefault(key, {"games": 0, "playoff": 0, "close": 0})
        d["games"] += 1
        if g["game_type"] != "regular":
            d["playoff"] += 1
        if g["margin"] is not None and float(g["margin"]) <= RIVAL_CLOSE_MARGIN:
            d["close"] += 1

    for p in priors:
        a, b = sorted((p["owner_id"], p["rival_owner_id"]))
        if a in names and b in names:
            key = (a, b)
            score[key] = score.get(key, 0.0) + RIVAL_PRIOR_BONUS * p["n"]
            detail.setdefault(key, {"games": 0, "playoff": 0, "close": 0})
            detail[key]["prior"] = p["n"]

    return ids, names, score, detail


def best_pairing(ids, score):
    """Highest total score across every perfect matching. 12 owners = 10,395."""
    best = {"total": None, "pairs": None}

    def walk(remaining, pairs, total):
        if not remaining:
            if best["total"] is None or total > best["total"]:
                best["total"] = total
                best["pairs"] = list(pairs)
            return
        a = remaining[0]
        for i in range(1, len(remaining)):
            b = remaining[i]
            key = (a, b) if a < b else (b, a)
            pairs.append((a, b))
            walk(remaining[1:i] + remaining[i + 1:], pairs,
                 total + score.get(key, 0.0))
            pairs.pop()

    if len(ids) % 2:
        return None, None
    walk(list(ids), [], 0.0)
    return best["pairs"], best["total"]


def season_setup_steps(conn, year):
    """The eight steps that stand up a league year, in the order the code
    forces, with what is done and what is in the way.

    Written from docs/features/season-setup.md. The dependencies are real
    rather than stylistic: each generator reads the output of the one before
    it, which is why the page reports a blocked step instead of hiding it.
    """
    n = query(conn, """
        select
          (select count(*) from seasons     where season_year = %(y)s) as season_row,
          (select team_count   from seasons where season_year = %(y)s) as team_count,
          (select keeper_count from seasons where season_year = %(y)s) as keeper_count,
          (select count(*) from teams       where season_year = %(y)s) as teams,
          (select count(*) from player_adp  where season_year = %(y)s) as adp,
          (select count(*) from rivalries   where season_year = %(y)s) as rivalries,
          (select count(*) from matchups    where season_year = %(y)s and week <= 14) as sched,
          (select count(*) from draft_order where season_year = %(y)s) as lottery,
          (select count(slot) from draft_order where season_year = %(y)s) as slots,
          (select count(*) from keeper_windows where season_year = %(y)s) as windows,
          (select count(resolved_at) from keeper_windows where season_year = %(y)s) as resolved,
          (select count(*) from draft_picks where season_year = %(y)s) as picks,
          (select count(*) from rosters     where season_year = %(y)s - 1) as prev_rosters
    """, {"y": year})[0]

    size = n["team_count"] or 12
    full_schedule = size // 2 * 14
    teams_done = n["teams"] and n["teams"] == size

    def step(num, title, where, link, state, detail, blockers=()):
        return {"n": num, "title": title, "where": where, "link": link,
                "state": state, "detail": detail, "blockers": list(blockers)}

    steps = []

    steps.append(step(
        1, "The season row", "On this page", None,
        "done" if n["season_row"] else "ready",
        ("%s teams, %s keepers each" % (size, n["keeper_count"])
         if n["season_row"] else
         "Nothing exists for %s yet. Everything below hangs off this row." % year)))

    no_season = ["The season row has to exist first"] if not n["season_row"] else []
    steps.append(step(
        2, "Owners and teams", "On this page", None,
        "blocked" if no_season else ("done" if teams_done else "ready"),
        ("%s of %s teams" % (n["teams"], size) if n["teams"] else
         "No owner is assigned to %s yet." % year),
        no_season))

    steps.append(step(
        3, "Import ADP", "/admin/adp", "/admin/adp",
        "blocked" if no_season else ("done" if n["adp"] else "ready"),
        ("%s players priced" % n["adp"] if n["adp"] else
         "Needed before keeper rounds resolve, not just before the draft."),
        no_season))

    not_teams = [] if teams_done else ["Every team has to be assigned first"]
    steps.append(step(
        4, "Rivalries", "/admin/rivals", "/admin/rivals",
        "blocked" if (no_season or not_teams) else
        ("done" if n["rivalries"] >= size else "ready"),
        ("%s pairings" % n["rivalries"] if n["rivalries"] else
         "One rival each, mutual, nobody is two managers' rival."),
        no_season + not_teams))

    no_rivals = [] if n["rivalries"] >= size else ["Rivalries decide week 10"]
    steps.append(step(
        5, "Schedule", "/admin/schedule", "/admin/schedule",
        "blocked" if (no_season or not_teams or no_rivals) else
        ("done" if n["sched"] >= full_schedule else "ready"),
        ("%s of %s games" % (n["sched"], full_schedule) if n["sched"] else
         "Fourteen weeks, with week 10 pinned to the rivalries above."),
        no_season + not_teams + no_rivals))

    if not n["lottery"]:
        six = "ready", "Nobody has drawn a ballot yet."
    elif n["slots"] < size:
        six = "part", "Lottery drawn. %s of %s slots chosen." % (n["slots"], size)
    else:
        six = "done", "All %s slots chosen." % size
    steps.append(step(
        6, "Draft order: lottery, then slots", "/draft-order", "/draft-order",
        "blocked" if (no_season or not_teams) else six[0], six[1],
        no_season + not_teams))

    slots_done = n["slots"] >= size and n["lottery"] >= size
    seven_block = list(no_season + not_teams)
    if not n["adp"]:
        seven_block.append(
            "ADP is missing, and a 3-year contract signed without it prices "
            "its later years at round 13 for good")
    if not slots_done:
        seven_block.append("Slots are chosen before keepers, so an owner "
                           "knows where they draft from")
    if not n["prev_rosters"]:
        seven_block.append("Keeper eligibility is drawn from the %s "
                           "end-of-season rosters, which are not loaded" % (year - 1))
    if n["windows"] and n["resolved"] >= n["windows"]:
        seven = "done", "All %s rounds resolved." % n["windows"]
    elif n["windows"]:
        seven = "part", "%s rounds set, %s resolved." % (n["windows"], n["resolved"])
    else:
        seven = "ready", "Three rounds, each with its own window."
    steps.append(step(
        7, "Keeper rounds", "/admin/keepers", "/admin/keepers",
        "blocked" if seven_block else seven[0], seven[1], seven_block))

    eight_block = list(no_season + not_teams)
    if not slots_done:
        eight_block.append("The board needs every slot chosen")
    steps.append(step(
        8, "Import the draft", "/admin/draft", "/admin/draft",
        "blocked" if eight_block else ("done" if n["picks"] else "ready"),
        ("%s picks" % n["picks"] if n["picks"] else
         "After the draft happens, not during setup."),
        eight_block))

    return steps, n


def write_summary(conn, season, kind, body, model, week=None, matchup_id=None):
    """Store a generated summary, unpublished. Returns its id.

    Replaces the draft that was there, if there was one. Two per thing
    written about is the whole allowance -- one draft and one published --
    and a unique index enforces it, so writing without clearing the old draft
    first is not a lost row, it is an error. See migration 045.

    What has not changed is the part that mattered: a draft is still
    invisible to the league, and publishing is still a separate act.
    """
    with conn.cursor() as cur:
        cur.execute("""
            delete from summaries
            where season_year = %s and kind = %s
              and week is not distinct from %s
              and matchup_id is not distinct from %s
              and published_at is null
        """, (season, kind, week, matchup_id))
        cur.execute("""
            insert into summaries (season_year, kind, week, matchup_id, body, model)
            values (%s, %s, %s, %s, %s, %s)
            returning summary_id
        """, (season, kind, week, matchup_id, body, model))
        new_id = cur.fetchone()["summary_id"]
    conn.commit()
    return new_id


def summary_writer(conn):
    """The `q` a fact gatherer wants: a query that returns dicts.

    app/summaries.py never sees a connection or psycopg -- it is handed this
    and does its own SQL, which is what keeps the domain module free of the
    web app.
    """
    def q(sql, params):
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    return q


def write_one_summary(conn, season, kind, week=None):
    """Generate and store one, unpublished. Returns (id, managers missed)."""
    q = summary_writer(conn)
    if kind == "preview":
        body, missed = summaries.generate_preview(q, season)
    elif kind == "season":
        body, missed = summaries.generate_season(q, season)
    elif kind == "week":
        body, missed = summaries.generate_week(q, season, week)
    else:
        raise summaries.SummaryError("%s summaries are not written yet." % kind)
    return write_summary(conn, season, kind, body, summaries.MODEL,
                         week=week), missed


def week_is_complete(conn, season, week):
    """Every contested game of a week has both scores.

    A bye is not a game and is not waited on. It used to be half excepted --
    the missing opponent was allowed for, the team on bye was still required
    to have a score -- so a playoff week saved with those left blank, which
    is the right thing to leave blank, never counted as finished and the
    account was never written. That is what happened to week 15 of 2026.

    A team on bye does still score, and the league has recorded it every
    season; it is simply not something the week waits for.
    """
    rows = query(conn, """
        select count(*) filter (where team_b_id is not null) as games,
               count(*) filter (where team_b_id is not null
                                  and team_a_points is not null
                                  and team_b_points is not null) as scored
        from matchups where season_year = %s and week = %s
    """, (season, week))
    return bool(rows and rows[0]["games"] and
                rows[0]["games"] == rows[0]["scored"])


# Which weeks are being written at this moment. Process-local on purpose: it
# exists so the admin who just saved a week is told something is happening
# rather than that nothing was written, and if the process is restarted
# mid-sentence then nothing was written, which is what an empty set says.
#
# What *failed* used to be a dict beside this one, and a restart forgot that
# too -- which was wrong in a way this is not. A write that is no longer
# running is news that outlives the process, so it lives in summary_jobs now.
_writing = set()
_writing_lock = threading.Lock()

# Soon once, then hourly. A 503 is usually over in minutes, so the first
# retry sits close behind the failure; after that there is nothing to be
# gained by asking often, and rather a lot to be lost -- every call is
# billed against the day's allowance whether or not it returns anything,
# which is the lesson of 22 September.
FIRST_RETRY = datetime.timedelta(minutes=10)
THEN_RETRY = datetime.timedelta(hours=1)

# A reset is a boundary somebody else is crossing. Landing on it to the
# second is asking to be refused one more time for the sake of three minutes.
QUOTA_CUSHION = datetime.timedelta(minutes=3)


def retry_at(attempts, now=None):
    """When to try again after a failure, or None to stop for the night.

    Nothing carries into tomorrow. A week's account is worth reading the
    evening the week finished, and these retries exist to get it written
    before anyone looks rather than to get it written eventually -- a job
    still ticking on Tuesday about Sunday's games is noise.

    It also disposes of the daily quota without a rule of its own: the free
    tier resets at midnight Pacific, which is three in the morning here, so
    there is no hour left in the league's day when a spent quota could come
    back anyway.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    nxt = now + (FIRST_RETRY if attempts <= 1 else THEN_RETRY)
    return nxt if nxt < league_midnight(now) else None


def league_midnight(now=None):
    """The end of the league's own day, as an instant.

    The league's, not the server's: the difference is five hours and the
    wrong one of them stops the retries at seven in the evening.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now.astimezone(LEAGUE_TZ) + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)


def resume_at(resets, now=None):
    """When a spent day's allowance can be tried again, or None if not today.

    A quota is not a failure to back away from but a wait for a known hour,
    and the two want opposite handling. Backing off doubles towards a moment
    it cannot see; this schedules straight to it.

    It earns its place from 22 September, when the allowance went at 15:53
    and came back at eight in the evening. The job stopped at the first
    refusal and the four working hours after the reset went unused, so the
    week's account was written by hand at half past eleven.
    """
    if not resets:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    when = max(resets, now) + QUOTA_CUSHION
    return when if when < league_midnight(now) else None


def begin_attempt(conn, season, week, source):
    """Open the record of one call, and return its id.

    Written and committed before the call rather than after it, so that a
    process which goes away mid-sentence -- the ordinary end of a quiet
    quarter of an hour here -- leaves a row with a start and no finish. That
    is a fact worth having; the alternative is no row at all and a gap
    nobody can tell from nothing having been tried.
    """
    with conn.cursor() as cur:
        cur.execute("""
            insert into summary_attempts (season_year, kind, week,
                                          attempt_no, source)
            values (%(season)s, 'week', %(week)s,
                    (select attempts from summary_jobs
                      where season_year = %(season)s and kind = 'week'
                        and week = %(week)s),
                    %(source)s)
            returning attempt_id
        """, {"season": season, "week": week, "source": source})
        return cur.fetchone()["attempt_id"]


def end_attempt(conn, attempt_id, err=None):
    """Close the record of one call. `err` is the failure, or None if it wrote."""
    if attempt_id is None:
        return
    with conn.cursor() as cur:
        cur.execute("""
            update summary_attempts
               set finished_at = now(), outcome = %s, error = %s,
                   retryable = %s, resets_at = %s, calls = %s
             where attempt_id = %s
        """, ("failed" if err is not None else "written",
              str(err)[:300] if err is not None else None,
              getattr(err, "retryable", None) if err is not None else None,
              getattr(err, "resets_at", None) if err is not None else None,
              getattr(err, "calls", None) if err is not None else None,
              attempt_id))


def final_week(conn, season):
    """The week a season ends in, or None if its bracket is not drawn.

    Read off the championship game rather than by taking the highest week
    with fixtures. Mid-season, before the bracket exists, the highest week
    with fixtures is the fourteenth, and skipping that one would lose an
    account somebody wants. The bracket is identical every year, so the
    championship game is the marker that means what it says.
    """
    rows = query(conn, """
        select min(week) as week from matchups
        where season_year = %s and game_type = 'championship'
    """, (season,))
    return rows[0]["week"] if rows and rows[0]["week"] else None


# The seven anchors on /rules, which is every entry its .sectionnav rail
# has and as many as the rail survives. A motion names the section it
# touches so a carried change can be noted inside it; the backlog records
# that an eighth rail entry breaks the page, which is why the note goes in
# the section rather than in the rail.
RULES_SECTIONS = ("league", "playoffs", "keepers", "draft", "rivalries",
                  "crests", "joining")


def offseason_bounds(conn):
    """When a rule change may be put to the league.

    Returns (begun, ends_at, latest_season): whether the off-season has
    started, when it ends or None if nothing bounds it yet, and the season
    the league has just played.

    Rule changes happen only in the off-season and always take effect from
    the next season, so the window a motion sits in has to fall inside it.

    It begins when the latest season played has a scored championship, which
    is the marker final_week reads and means the same thing: that season is
    over. It ends at the following season's week one Sunday.

    ends_at is None when the next season has no row yet, or has one with no
    week one Sunday on it. That is not an off-season without an end; it is a
    rule-change vote that cannot be held, because the vote is the first act
    of the season it sets the rules for and that season has to exist to be
    acted on. offseason_problems refuses it and says which of the two is
    missing.

    The season played is found by asking which championship has a score, not
    by taking max(season_year). Those differ exactly when it matters: setting
    up next season creates its row mid-off-season, and keying off the highest
    year would then demand a championship a year away and refuse every motion
    during the one window motions are for. It also gives the right answer
    mid-season, where the newest scored championship is last year's and the
    off-season has long since ended.
    """
    played = query(conn, """
        select max(season_year) as y from matchups
        where game_type = 'championship'
          and team_a_points is not null and team_b_points is not null
    """)[0]["y"]
    if played is None:
        return False, None, None
    nxt = query(conn, """
        select week_one_sunday from seasons where season_year = %s
    """, (played + 1,))
    ends = nxt[0]["week_one_sunday"] if nxt else None
    return True, ends, played


def offseason_problems(conn, opens, closes):
    """Why this voting window is not in the off-season, as sentences.

    Empty means it is allowed. Asked both when a motion is tabled and again
    when it opens, because a window tabled legally in January is not
    necessarily legal once somebody enters next season's week one Sunday.

    Says which of the two bounds it broke rather than one refusal covering
    both, in the style the keeper windows use -- a sentence an admin can act
    on, not "invalid dates".
    """
    begun, ends, played = offseason_bounds(conn)
    problems = []
    if not begun:
        return ["No season has a scored championship yet, so there is no "
                "off-season to change the rules in."]
    if ends is None:
        # The vote is the first act of the season it sets the rules for, so
        # that season has to exist before anybody can be asked. It is also
        # what bounds the off-season: without a week one there is nothing
        # the vote has to finish before.
        exists = query(conn, """
            select week_one_sunday from seasons where season_year = %s
        """, (played + 1,))
        if not exists:
            return ["The %d season has not been set up yet. The rule-change "
                    "vote is where %d begins, so create the season first -- "
                    "it is also what says when the vote has to rise by."
                    % (played + 1, played + 1)]
        return ["The %d season has no week one Sunday yet. Set it on the "
                "season, and the vote has to rise before it."
                % (played + 1)]
    if ends is not None:
        # Compared in league time. The stored value is a date, and week one
        # Sunday means that whole day is already the season.
        start_of_week_one = datetime.datetime.combine(
            ends, datetime.time.min, tzinfo=LEAGUE_TZ)
        now = datetime.datetime.now(datetime.timezone.utc)
        if now >= start_of_week_one:
            # Said separately from the clause below, because "rise before a
            # date in September" reads as a scheduling nit when the real
            # answer is that this off-season is spent. Reached mid-season,
            # when the newest scored championship is last year's.
            problems.append(
                f"The off-season ended when {played + 1} began on "
                f"{day_month(ends)}. Rule changes are made between the "
                f"final and the first Sunday of the next season, so the "
                f"next chance is after the {played + 1} championship.")
        elif closes >= start_of_week_one:
            problems.append(
                f"The vote has to rise before week one of {played + 1}, "
                f"which is {day_month(ends)}. A rule adopted after the "
                "season has started would be changing the rules of a season "
                "in progress.")
    return problems


def motion_poll_for(conn, season=None):
    """The rule-change window: the one for a season, or the latest there is.

    One per off-season, which effective_season enforces with a unique
    constraint, so "the window for 2027" and "the newest window" are the same
    question asked two ways.
    """
    if season:
        rows = query(conn, """
            select * from motion_polls where effective_season = %s
        """, (season,))
    else:
        rows = query(conn, """
            select * from motion_polls order by effective_season desc limit 1
        """)
    return rows[0] if rows else None


def motion_state(motion, poll):
    """Where a motion is: draft, withdrawn, decided, or wherever its window is.

    Three of these belong to the motion. A motion with no window is a draft
    -- entered and editable, not put to anybody -- and one that is withdrawn
    or proclaimed is finished on its own account. Everything in between is
    the window's business, and the window answers through poll_state, the
    same function the honours ballot uses, rather than a second definition of
    "sitting" free to disagree with it.
    """
    if motion["withdrawn_at"]:
        return "withdrawn"
    if motion["proclaimed_at"]:
        return "decided"
    if not poll or not motion["poll_id"]:
        return "draft"
    return poll_state(poll)


def elector_season(poll):
    """The season whose managers vote in this window.

    effective_season is frozen when the window opens, so this is frozen with
    it: the season just played, not whatever offseason_bounds would say
    today. A window open for a fortnight must not change its electorate
    because somebody entered a score in the middle of it.
    """
    return poll["effective_season"] - 1


def ensure_motion_electors(conn, poll):
    """Snapshot who may vote, once, on the first read after the window opens.

    Decided here rather than at the admin pressing Open the vote, because a
    window also opens by its own clock: poll_state sits and rises on the
    dates with nobody present. A window that opened at nine on a Sunday would
    otherwise sit with an empty electorate and refuse every vote.

    Idempotent, so every read can call it. The insert is the whole of the
    decision -- there is no flag saying it has been done, because the rows in
    motion_electors are that flag.
    """
    if not poll or poll_state(poll) not in ("sitting", "risen"):
        return
    with conn.cursor() as cur:
        cur.execute("""
            insert into motion_electors (poll_id, owner_id)
            select %s, t.owner_id from teams t where t.season_year = %s
            on conflict (poll_id, owner_id) do nothing
        """, (poll["poll_id"], elector_season(poll)))


def motion_tally(conn, poll_id, motion_id):
    """For, against, abstain on one motion, and the size of the electorate.

    Counts only. The manager-facing routes may have this; who voted which way
    is a separate query that only /admin/motions makes, so a template that is
    never handed the names cannot leak them by a stray loop.

    The electorate comes from the window and the votes from the motion, which
    is the whole point of the shape: one roll of voters, several questions.
    """
    return query(conn, """
        select count(v.owner_id) filter (where v.choice = 'for')     as votes_for,
               count(v.owner_id) filter (where v.choice = 'against') as votes_against,
               count(v.owner_id) filter (where v.choice = 'abstain') as votes_abstain,
               count(e.owner_id)                                     as electors
          from motion_electors e
          left join motion_votes v
                 on v.poll_id = e.poll_id and v.owner_id = e.owner_id
                and v.motion_id = %s
         where e.poll_id = %s
    """, (motion_id, poll_id))[0]


def motion_verdict(votes_for, votes_against, votes_abstain, quorum):
    """What a count decides, and the sentence saying why.

    The league's rule, and worth spelling out because it is unusual: all
    three choices count toward the quorum, and only For and Against decide
    it. So 2 For, 1 Against and 5 Abstain is eight votes cast and carried two
    to one. A tie is defeated, including nought-all with every vote an
    abstention. Fewer than the quorum is defeated whatever the split.

    The reason comes back with the outcome because "defeated, four for and
    four against" and "defeated, six votes cast, no quorum" are different
    things to read on a proclamation, and a page with only the outcome had to
    guess which had happened.
    """
    cast = votes_for + votes_against + votes_abstain
    if cast < quorum:
        return "defeated", ("%d vote%s cast, no quorum of %d"
                            % (cast, "" if cast == 1 else "s", quorum))
    if votes_for > votes_against:
        return "carried", "%d for and %d against" % (votes_for, votes_against)
    if votes_for == votes_against:
        return "defeated", ("tied %d for and %d against"
                            % (votes_for, votes_against))
    return "defeated", "%d for and %d against" % (votes_for, votes_against)


def sitting_motions(conn, me):
    """Motions open for votes now, with this manager's own vote and nothing
    about anyone else's.

    No counts. A manager sees the totals once the window rises; while it sits
    they see only what they said themselves, so a late voter cannot read the
    room before speaking.

    One window governs all of them, so "is it sitting" is asked once of
    poll_state rather than once per motion.
    """
    poll = motion_poll_for(conn)
    if not poll or poll_state(poll) != "sitting":
        return []
    ensure_motion_electors(conn, poll)
    elector, mine = False, {}
    if me:
        elector = bool(query(conn, """
            select 1 from motion_electors where poll_id = %s and owner_id = %s
        """, (poll["poll_id"], me)))
        mine = {r["motion_id"]: r["choice"] for r in query(conn, """
            select motion_id, choice from motion_votes
             where poll_id = %s and owner_id = %s
        """, (poll["poll_id"], me))}
    return [{"m": m, "poll": poll, "elector": elector,
             "mine": mine.get(m["motion_id"]),
             "season": elector_season(poll)}
            for m in query(conn, """
                select * from motions
                 where poll_id = %s and withdrawn_at is null
                 order by motion_id
            """, (poll["poll_id"],))]


def decided_motions(conn):
    """Every motion the league has settled, newest first. Counts, never names.

    The reason is worked out again from the stored counts rather than kept in
    a column. They cannot drift: the quorum lives on the window precisely so
    a past vote still reads correctly if the league ever changes it, and the
    three totals are frozen at proclamation. So "why" is a function of what is
    already here, and a column for it would be a second copy to disagree.

    Withdrawn motions are included. The league was asked and then it was taken
    away, which is part of the record rather than something to tidy.
    """
    out = []
    for m in query(conn, """
        select m.*, p.effective_season, p.quorum,
               i.username as written_in_by_name
          from motions m
          join motion_polls p on p.poll_id = m.poll_id
          left join owners i on i.owner_id = m.written_in_by
         where m.proclaimed_at is not null or m.withdrawn_at is not null
         order by coalesce(m.proclaimed_at, m.withdrawn_at) desc
    """):
        electors = query(conn, """
            select count(*) as n from motion_electors where poll_id = %s
        """, (m["poll_id"],))[0]["n"]
        why = None
        if m["proclaimed_at"]:
            _, why = motion_verdict(m["votes_for"], m["votes_against"],
                                    m["votes_abstain"], m["quorum"])
        out.append({
            "m": m, "why": why, "electors": electors,
            "voted": ((m["votes_for"] or 0) + (m["votes_against"] or 0)
                      + (m["votes_abstain"] or 0)) if m["proclaimed_at"] else 0,
            "withdrawn": bool(m["withdrawn_at"]),
        })
    return out


def assembly_clash(conn, opens, closes):
    """Why this rule-change window collides with an honours assembly.

    The league's rule, and the reason the two can share a page: the honours
    vote closes as the season ends and rule voting does not open until it
    has, so the two never sit at once. Enforced rather than assumed, because
    an assembly left open by accident would otherwise put two different
    deadlines on /assembly under one heading, each using the same words --
    sits, rises -- for a different clock.

    An assembly's real end is closed_at if it was risen early, otherwise
    closes_at. Overlap is the ordinary test: it begins before this ends and
    ends after this begins.
    """
    rows = query(conn, """
        select season_year,
               opens_at,
               coalesce(closed_at, closes_at) as ends_at
          from crest_polls
         where opens_at < %s and coalesce(closed_at, closes_at) > %s
         order by season_year
    """, (closes, opens))
    return ["The %d honours assembly sits from %s until %s, and rule voting "
            "cannot overlap it. The assembly closes as the season ends; rule "
            "changes are voted on after it." % (
                r["season_year"], league_clock(r["opens_at"]),
                league_clock(r["ends_at"]))
            for r in rows]


def summary_exists(conn, season, week):
    return bool(query(conn, """
        select 1 from summaries
        where season_year = %s and kind = 'week' and week = %s limit 1
    """, (season, week)))


def open_summary_job(conn, season, week, reset=False, rewrite=False):
    """Record that this week's account is wanted, and due now.

    `reset` is the admin pressing the button: it puts the job back to how it
    looked the moment the scores were saved, so a week that gave up at eleven
    last night gets the whole ladder again rather than one more go.

    `rewrite` says an account is already there and another was asked for
    anyway, which is the only thing that gets a claim past the guard
    treating the week as finished. Never cleared here -- a job that is a
    rewrite stays one until something is written. See migration 070.
    """
    with conn.cursor() as cur:
        cur.execute("""
            insert into summary_jobs (season_year, kind, week, next_try_at,
                                      rewrite)
            values (%(season)s, 'week', %(week)s, now(), %(rewrite)s)
            on conflict (season_year, kind, week) do update
               set next_try_at = case when %(reset)s then now()
                        else coalesce(summary_jobs.next_try_at, now()) end,
                   attempts   = case when %(reset)s then 0
                        else summary_jobs.attempts end,
                   last_error = case when %(reset)s then null
                        else summary_jobs.last_error end,
                   rewrite    = summary_jobs.rewrite or %(rewrite)s,
                   done_at    = null
        """, {"season": season, "week": week, "reset": reset,
              "rewrite": rewrite})


def claim_summary_jobs(conn, season=None, week=None):
    """Take every job that is due, in one statement, and say what was taken.

    The claim and the has-it-been-written check are deliberately the same
    statement. Read, decide, then call leaves a gap that two processes can
    both walk through -- the pinger and an admin pressing save in the same
    second -- and each of them spends a call writing the same week.

    Claiming advances the schedule rather than clearing it. A process that
    dies mid-write -- which on this host means any quarter of an hour nobody
    is looking -- then leaves the job due again at the next slot, instead of
    stranded with nothing left to wake it.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    where, args = "", {"soon": retry_at(1, now), "later": retry_at(2, now)}
    if season is not None:
        where = " and j.season_year = %(season)s and j.week = %(week)s"
        args.update(season=season, week=week)
    with conn.cursor() as cur:
        cur.execute("""
            update summary_jobs j
               set attempts = j.attempts + 1,
                   last_tried_at = now(),
                   next_try_at = case when j.attempts = 0
                                      then %(soon)s::timestamptz
                                      else %(later)s::timestamptz end
             where j.next_try_at is not null
               and j.next_try_at <= now()
               and (j.rewrite
                    or not exists (select 1 from summaries s
                                    where s.season_year = j.season_year
                                      and s.kind = j.kind and s.week = j.week))
        """ + where + """
            returning j.season_year, j.week, j.attempts
        """, args)
        return cur.fetchall()


def finish_summary_job(conn, season, week, error=None, again=True, at=None):
    """Record how an attempt went.

    Success closes the job. Three ways a failure can end:

      - `at` names an hour to resume from, which is the spent daily quota
        saying when it comes back. Straight to it, rather than laddering
        towards a moment that is already known.
      - a failure worth repeating keeps the schedule the claim advanced.
      - one that is not -- a refused prompt, a bug in the prompt builder --
        stops there, because the next twenty-five attempts would be the same
        refusal twenty-five times over and the only thing they would fill is
        the log.
    """
    with conn.cursor() as cur:
        if error is None:
            cur.execute("""
                update summary_jobs
                   set next_try_at = null, last_error = null, done_at = now(),
                       rewrite = false
                 where season_year = %s and kind = 'week' and week = %s
            """, (season, week))
        elif at is not None:
            cur.execute("""
                update summary_jobs
                   set last_error = %s, next_try_at = %s
                 where season_year = %s and kind = 'week' and week = %s
            """, (error, at, season, week))
        else:
            cur.execute("""
                update summary_jobs
                   set last_error = %s""" +
                ("" if again else ", next_try_at = null") + """
                 where season_year = %s and kind = 'week' and week = %s
            """, (error, season, week))


def week_summary_state(conn, season, week):
    """What there is to say about a week's account, for the scores page.

    One of four: it is being written, there is a draft to read, one has been
    published, or there is nothing -- and in that last case whether the week
    is finished decides between "not yet" and "not going to happen on its
    own".

    The job's side of it rides along, because "that failed" and "it goes
    again at twenty past" are one sentence to read and were two things to
    look up.
    """
    rows = query(conn, """
        select summary_id, body, model, generated_at, published_at
        from summaries
        where season_year = %s and kind = 'week' and week = %s
        order by (published_at is not null) desc, generated_at desc
        limit 1
    """, (season, week))
    jobs = query(conn, """
        select attempts, last_error, last_tried_at, next_try_at
        from summary_jobs
        where season_year = %s and kind = 'week' and week = %s
    """, (season, week))
    job = jobs[0] if jobs else None
    with _writing_lock:
        busy = (season, week) in _writing
    row = rows[0] if rows else None
    if row:
        state = "published" if row["published_at"] else "draft"
    else:
        state = "writing" if busy else "none"
    # The job is only worth reporting while there is nothing written. A week
    # that has an account does not want a stale failure above it, whatever
    # eventually wrote it.
    return {"state": state, "row": row, "writing": busy,
            "failed": job["last_error"] if job and not row else None,
            "retry_at": job["next_try_at"] if job and not row else None,
            "attempts": job["attempts"] if job else 0,
            "complete": week_is_complete(conn, season, week),
            "final": week == final_week(conn, season),
            "have_key": summaries.available()}


def start_writing(season, week):
    """Mark a week as being written, unless it already is. True if taken.

    The mark is what stops the two writers colliding. write_summary clears
    the old draft before inserting the new one, so two calls in flight at
    once are not a crash but something worse to diagnose: two calls paid
    for, and whichever finishes second silently deletes the other's work.
    """
    with _writing_lock:
        if (season, week) in _writing:
            return False
        _writing.add((season, week))
        return True


def stop_writing(season, week):
    with _writing_lock:
        _writing.discard((season, week))


def note_failed_attempt(conn, season, week, err, attempt=None):
    """Record a hand-written attempt that failed, as a scheduled one would be.

    The summaries page calls Gemini on the request and hands the error
    straight back, which is exactly why it is the page an admin notices a
    failure on. Until now that was the whole of what it did: the same 503
    that starts a retry ladder from the scores page died here without a
    trace, and the only record of the attempt was a line in the log.

    Open, claim, fail -- the three steps a scheduled attempt takes, so the
    week ends up in the state it would have been in had the clock made the
    call instead of a person.
    """
    # An account already there is not a reason to stop. Somebody pressed the
    # button on this week knowing what was on it, so the ladder carries on
    # asking -- which is the whole point of having one. It used to return
    # here instead, and week 15 of 2026 spent an evening with two recorded
    # failures and next_try_at null.
    #
    # reset because a hand-made attempt is the admin asking for the whole
    # ladder again rather than one more go, and rewrite so the claim is
    # allowed past the guard that would otherwise call the week finished.
    rewrite = summary_exists(conn, season, week)
    open_summary_job(conn, season, week, reset=True, rewrite=rewrite)
    claim_summary_jobs(conn, season, week)
    end_attempt(conn, attempt, err)
    finish_summary_job(conn, season, week, error=str(err)[:300],
                       again=getattr(err, "retryable", False),
                       at=resume_at(getattr(err, "resets_at", None)))


def run_summary_job(season, week, source="schedule"):
    """Take the week and write it. False if something else already holds it."""
    if not start_writing(season, week):
        return False
    spawn_summary_write(season, week, source)
    return True


def spawn_summary_write(season, week, source="schedule"):
    """Write one week's account on a thread, and record how it went.

    Off the request thread wherever it is called from. The call takes the
    best part of a minute; the admin who entered the scores would otherwise
    sit through it, and Render would very likely time the request out first.

    The caller must already hold the mark. Taking it and writing are separate
    steps because between them sits a database round trip that must not
    happen for a write which cannot start -- see queue_week_summary. The
    thread releases the mark on its way out.
    """
    def run():
        attempt = None
        try:
            with get_db() as conn:
                attempt = begin_attempt(conn, season, week, source)
        except Exception:
            # A missing record is not a reason to skip the write it would
            # have described.
            log.exception("could not open the attempt record for %s week %s",
                          season, week)
        try:
            with get_db() as conn:
                write_one_summary(conn, season, "week", week)
            with get_db() as conn:
                end_attempt(conn, attempt)
                finish_summary_job(conn, season, week)
            log.info("wrote the week %s summary for %s", week, season)
        except Exception as e:
            # summaries.ask() has already decided which failures are worth
            # repeating and spent its own goes on them. Anything else -- a
            # 400, a blocked prompt, a bug in here -- fails the same way every
            # time, so it is not asked again. The exception is a spent day's
            # allowance, which is not retryable now and perfectly retryable
            # after eight, and says so by carrying the hour it comes back.
            again = (isinstance(e, summaries.SummaryError)
                     and getattr(e, "retryable", False))
            at = resume_at(getattr(e, "resets_at", None))
            log.exception("could not write the week %s summary for %s (%s)",
                          week, season,
                          "waiting for the quota" if at else
                          "will try again" if again else "giving up")
            try:
                with get_db() as conn:
                    end_attempt(conn, attempt, e)
                    finish_summary_job(conn, season, week,
                                       error=str(e)[:300], again=again, at=at)
            except Exception:
                log.exception("could not record the failed week %s summary "
                              "for %s", week, season)
        finally:
            stop_writing(season, week)

    threading.Thread(target=run, name="summary-%s-w%s" % (season, week),
                     daemon=True).start()


def queue_week_summary(season, week, force=False, source="scores"):
    """Write a week's account off the back of the scores that finished it.

    Entering scores is the moment a week becomes something there is anything
    to say about, so it is the moment this fires -- nobody should have to
    remember a second step, and the whole point of generating it now is that
    it is ready to read long before anyone asks for it.

    Three guards, each of which has a cost behind it:

      - a key must be configured, or there is nothing to call;
      - the week must be complete, so a half-entered week does not get an
        account of the three games that were in it;
      - and there must be no summary for that week already. Scores get
        corrected, and without this an afternoon of fixing a typo would
        write twelve accounts of the same six games.

    `force` is the admin asking again: it skips the third guard, puts the
    retry ladder back to the beginning, and marks the job a rewrite so the
    claim allows it past the same guard. A rewrite replaces the draft and
    leaves anything published alone, so the league cannot lose an account it
    has already read.
    """
    if not summaries.available():
        return False
    # The mark first, before anything is written down. Claiming is not a
    # question but a change -- it counts an attempt and moves the schedule on
    # -- and doing that for an attempt that then cannot be made leaves a
    # phantom behind: a week that reads as tried and due again at twenty
    # past, when nothing was ever called. Which is precisely what the admin
    # button did while a write was already in flight.
    if not start_writing(season, week):
        return False
    started = False
    try:
        with get_db() as conn:
            if not week_is_complete(conn, season, week):
                return False
            # Not the week the season ends in. A week's account appears on
            # the following week's page and the last week has no following
            # week, so 2025's week seventeen was written, published, and read
            # by nobody -- while the season recap covers the same afternoon
            # at three times the length, the finals being the story of the
            # year rather than merely of the week. Generating it anyway cost
            # a call, a retry ladder when that call failed, and a draft in
            # the nav clearable only by publishing something invisible.
            if week == final_week(conn, season):
                return False
            if not force and summary_exists(conn, season, week):
                return False
            # rewrite=force for the same reason the guard above is skipped:
            # forcing is asking for another account on a week that has one.
            # Without it the claim below refused every forced rewrite -- the
            # guard it carries is the same one -- and the page said "already
            # being written, give it a moment", which was neither true nor
            # ever going to become true.
            open_summary_job(conn, season, week, reset=force, rewrite=force)
            if not claim_summary_jobs(conn, season, week):
                return False
        spawn_summary_write(season, week, source)
        started = True
        return True
    finally:
        # Every path out of here that did not start a thread has to give the
        # mark back, or the week reads as "being written" until a restart.
        if not started:
            stop_writing(season, week)


def run_due_summaries(source="schedule"):
    """Start every account that is due. What the pinger calls.

    Returns what it started rather than a count, because the one thing worth
    seeing in a task log is which week it was.

    The caller names itself, because two clocks reach this and they are worth
    telling apart in the attempt record -- see migration 063. The default is
    the old undifferentiated value, so a caller that says nothing is recorded
    as exactly what it is: a clock that did not identify itself.
    """
    if not summaries.available():
        return []
    # This one claims before checking the mark, and that is all right: the
    # mark is process-local, so a week that fails run_summary_job here is one
    # this same process is writing at this moment, and that write will finish
    # the job when it lands. The claim it walked past is corrected seconds
    # later rather than left standing.
    with get_db() as conn:
        due = claim_summary_jobs(conn)
    return [{"season": j["season_year"], "week": j["week"],
             "attempt": j["attempts"]}
            for j in due
            if run_summary_job(j["season_year"], j["week"], source)]


# How often traffic is allowed to go looking for a due account. The ladder it
# serves is hourly, so a minute is far finer than it needs and costs one
# indexed update during a browsing session -- and nothing at all when nobody
# is on the site, which is the point.
SWEEP_EVERY = 60
_last_sweep = {"at": 0.0}
_sweep_lock = threading.Lock()


def sweep_due_summaries():
    """Let a page request drive the retry clock.

    The GitHub Action was meant to be the clock and is not one. It asks for a
    run every five minutes and GitHub delivers about one a day: across the
    newest hundred runs, one every 427 minutes, every one of them succeeding.
    Scheduled workflows are deprioritised and a high-frequency cron on a free
    runner is throttled hardest. The effect is visible in the attempt record
    -- on 29 September the ladder fired hourly and the account landed; on 2
    December a retry fell due at 10:49 and nothing ran for nineteen hours.

    Twelve managers reading the site are a better clock than that. Any
    request now looks for work, which was the first idea and was dismissed
    for the wrong reason: "nothing runs if nobody visits" is true, and still
    leaves this firing more often than the scheduler does.

    Off the request thread, so a page never waits on it, and behind a lock so
    a burst of requests makes one sweep rather than twenty. Failure here is
    silent on purpose: a reader asking for the standings must never see a
    page break because a recap could not be retried.
    """
    def run():
        try:
            started = run_due_summaries("traffic")
            if started:
                log.info("traffic sweep started %d: %s", len(started), started)
        except Exception:
            log.exception("traffic sweep failed")

    # The whole of it, not only the thread. Every request passes through here,
    # so anything that can raise takes the site down with it -- and the one
    # thing this must never do is break a page.
    try:
        now = time.time()
        with _sweep_lock:
            if now - _last_sweep["at"] < SWEEP_EVERY:
                return
            _last_sweep["at"] = now
        threading.Thread(target=run, name="summary-sweep", daemon=True).start()
    except Exception:
        log.exception("could not start the traffic sweep")


# How long the clock waits when there is nothing to wait for, and when there
# is. Both are generous: the ladder it serves retries after ten minutes and
# then hourly, so a minute of slack either side of a due time is invisible,
# and the cost of looking is one indexed read of a table with two dozen rows.
CLOCK_IDLE = 600
CLOCK_BUSY = 60


def next_summary_due(conn):
    """When the ladder next wants attention, or None if it does not."""
    rows = query(conn, """
        select min(next_try_at) as due
          from summary_jobs
         where next_try_at is not null
    """)
    return rows[0]["due"]


def summary_clock():
    """The clock the free tier would not let this app keep.

    Render does not provide a scheduler, and for most of this season the app
    could not be one either: a free instance stops fifteen minutes after the
    last request, so any thread holding a timer died with it. The clock was
    therefore borrowed from outside, three times and badly -- a GitHub Action
    that asks for every five minutes and is throttled to one run per 427; a
    cron service whose maximum timeout is thirty seconds against a cold start
    measured at 32.7, failing every morning and disabling itself twice; and
    page traffic, which is twelve people a couple of times a week.

    On a paid instance the process stays up, so the clock comes home. What
    the external ones were approximating, this does directly.

    It sleeps until the next due time rather than polling on a fixed beat.
    The ladder is idle most of the week -- a job exists only between the
    evening scores are entered and league midnight that night -- and a thread
    waking every minute to find nothing would keep the database awake around
    the clock for it. Neon suspends when idle and its allowance is metered,
    so the quiet weeks should be quiet here too.

    Failure never escapes: this thread stopping would stop the ladder, so
    every lap is wrapped, and the sleep happens even when the body raised.
    """
    while True:
        wait = CLOCK_IDLE
        try:
            with get_db() as conn:
                due = next_summary_due(conn)
            if due is None:
                # Nothing is pending. A job can only appear from a request --
                # scores entered, or retry pressed -- so there is nothing to
                # watch for closely.
                wait = CLOCK_IDLE
            else:
                now = datetime.datetime.now(datetime.timezone.utc)
                ahead = (due - now).total_seconds()
                if ahead <= 0:
                    started = run_due_summaries("clock")
                    if started:
                        log.info("clock started %d: %s", len(started), started)
                    # Claiming has already moved next_try_at an hour out. Look
                    # again shortly rather than trusting that arithmetic here.
                    wait = CLOCK_BUSY
                else:
                    wait = max(CLOCK_BUSY, min(CLOCK_IDLE, ahead))
        except Exception:
            log.exception("summary clock lap failed")
        time.sleep(wait)


@app.on_event("startup")
def _start_summary_clock():
    """One clock per process, daemon so it never holds up a shutdown."""
    threading.Thread(target=summary_clock, name="summary-clock",
                     daemon=True).start()
    log.info("summary clock started")


# What can be written, in the order the page offers it. The label is what an
# admin calls it; the kind is what the summaries table calls it. Two of the
# five are absent -- a matchup summary needs per-player results the league
# does not keep, and the chat audit needs the chat -- and they are named on
# the page rather than left off it.
SUMMARY_KINDS = (("preview", "Preview"),
                 ("week", "Weekly recap"),
                 ("season", "Recap"))


def summary_target(conn, season, kind, week):
    """The draft and the published summary for one thing written about.

    At most one of each exists -- migration 045 -- so this is two rows at the
    outside, and the page shows whichever of them are there.
    """
    rows = query(conn, """
        select summary_id, kind, week, body, model, generated_at, published_at
        from summaries
        where season_year = %s and kind = %s
          and week is not distinct from %s and matchup_id is null
    """, (season, kind, week))
    return (next((r for r in rows if not r["published_at"]), None),
            next((r for r in rows if r["published_at"]), None))


def summaries_url(season, kind, week=None, msg="", error=""):
    """Back to the thing that was being looked at, not to the top of the page."""
    from urllib.parse import quote
    url = "/admin/summaries?season=%d&kind=%s" % (season, kind)
    if week:
        url += "&week=%d" % week
    if msg:
        url += "&msg=" + quote(msg)
    if error:
        url += "&error=" + quote(error)
    return url


@app.get("/admin/summaries", response_class=HTMLResponse)
def admin_summaries(request: Request, season: int = 0, kind: str = "",
                    week: int = 0, msg: str = "", error: str = ""):
    """One thing written about at a time: what exists for it, and what can be
    done to it.

    The page used to list everything a season had and put a writer for each
    kind above it, which meant the answer to "what is week nine doing" was a
    scroll. It asks now: pick the kind, pick the week if the kind wants one,
    and the page is that target and nothing else.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    # An empty kind is not a bad kind: it is the nav link, which does not
    # say, and the season chooses below. Anything else unrecognised is a
    # typo in a URL and lands on the preview as it always did.
    if kind and kind not in dict(SUMMARY_KINDS):
        kind = "preview"

    with get_db() as conn:
        years = [r["season_year"] for r in query(conn, """
            select season_year from seasons order by season_year desc
        """)]
        if not season:
            season = years[0] if years else 0
        # Which weeks can be written about, and what state each is in. A week
        # with no scores has nothing to say, and offering it would only spend
        # a call finding that out.
        weeks = [r["week"] for r in query(conn, """
            select distinct week from matchups
            where season_year = %s and team_a_points is not null
            order by week
        """, (season,))]
        # Every week the season has, played or not. Which weeks can be
        # written about and where a write ends up are different questions:
        # an account appears on the following week's page, and that page
        # exists as soon as the fixture does.
        scheduled = [r["week"] for r in query(conn, """
            select distinct week from matchups
            where season_year = %s order by week
        """, (season,))]
        # Draft and published are different answers to "is this week done
        # with", and one word for both made the picker useless for finding
        # the weeks that still want reading.
        week_state = {}
        for r in query(conn, """
            select week, published_at is not null as live from summaries
            where season_year = %s and kind = 'week' and week is not null
        """, (season,)):
            week_state.setdefault(r["week"], set()).add(
                "published" if r["live"] else "draft")
        written_weeks = {w: " and ".join(sorted(v)) for w, v in week_state.items()}

        # What the season has, as a whole. One target at a time is the right
        # way to work on these and the wrong way to find out which ones still
        # want work, so the count of both goes above the picker.
        tally = {"preview": None, "season": None}
        for r in query(conn, """
            select kind, published_at is not null as live from summaries
            where season_year = %s and kind in ('preview', 'season')
              and matchup_id is null
        """, (season,)):
            tally[r["kind"]] = "published" if r["live"] else "draft"
        weeks_live = sum(1 for v in written_weeks.values() if "published" in v)
        weeks_draft = sum(1 for v in written_weeks.values() if "draft" in v)

        # Whether the year is finished decides whether a recap is a thing that
        # can be written or a thing to wait for. season_results reads the
        # champion off the championship game, so "no champion" has two quite
        # different causes -- the game has not been scored, or the bracket has
        # not been drawn and there is no such game. Saying which saves the
        # reader inferring the wrong one.
        final = query(conn, """
            select count(*) as drawn,
                   count(*) filter (where team_a_points is not null
                                      and team_b_points is not null) as played
            from matchups
            where season_year = %s and game_type = 'championship'
        """, (season,))
        final = final[0] if final else {"drawn": 0, "played": 0}
        finished = bool(final["played"])

        # The week this season ends in, wanted twice below: the landing rule
        # must not open on a week it would then refuse to write, and the
        # blocked reason further down has to say why it refuses.
        last = final_week(conn, season)

        # Which target to open on, when the link did not say. The page
        # used to open on the preview every time, which is the right answer
        # in August and the wrong one from September on: by then the preview
        # has been published for a month and what actually wants doing is
        # last week's account.
        #
        # The newest week not finished with -- nothing written about it, or
        # a draft nobody has published yet -- because that is what somebody
        # came here to deal with. Then the recap, once there is a finished
        # year to recap. Then the preview, which is where a season with no
        # scores starts anyway.
        if not kind:
            kind = "preview"
            wants = [w for w in weeks
                     if (w not in week_state or "draft" in week_state[w])
                     and w != last]
            if wants:
                kind, week = "week", wants[-1]
            elif finished and tally["season"] != "published":
                kind = "season"

        # A week has to be chosen before there is a target at all. Landing on
        # the newest week with scores beats landing on nothing.
        if kind == "week" and week not in weeks:
            week = weeks[-1] if weeks else 0
        if kind != "week":
            week = 0

        draft = published = None
        if kind != "week" or week:
            draft, published = summary_target(conn, season, kind, week or None)
        # A week is the only kind with a retry behind it, so it is the only
        # kind that has anything to say between "that failed" and "it will
        # go again by itself". The other two are written by somebody
        # standing here waiting, and there is nobody to retry on behalf of.
        account = (week_summary_state(conn, season, week)
                   if kind == "week" and week else None)

    # What this target is called, said once so the heading, the buttons and
    # the toast cannot drift apart. The heading is capitalised here rather
    # than by Jinja's capitalize, which lowercases everything after the first
    # letter -- harmless while no name holds a proper noun, and silent the day
    # one does.
    if kind == "preview":
        name = "the %s preview" % season
    elif kind == "season":
        name = "the %s recap" % season
    elif week:
        name = "the week %s recap" % week
    else:
        # No week of this season has scores, so there is no week to name.
        name = "a weekly recap"

    # The season at a glance, in one line above the picker.
    def said(state):
        return {"published": "published",
                "draft": "waiting to be read"}.get(state, "not written")

    if not weeks:
        weeks_said = "no week has scores yet"
    else:
        weeks_said = "%d of %d weeks published" % (weeks_live, len(weeks))
        if weeks_draft:
            weeks_said += ", %d waiting to be read" % weeks_draft
    at_a_glance = "Preview %s &middot; %s &middot; recap %s" % (
        said(tally["preview"]), weeks_said, said(tally["season"]))

    # Where a published summary can be read in place. A week's account sits on
    # the page of the week after it -- week nine's read is on the week ten
    # page -- which leaves the last week of a season with nowhere to appear.
    # Said plainly rather than linked to a page that does not exist.
    shown_on = None
    if kind == "preview" and scheduled:
        shown_on = "/season/%d?week=%d" % (season, scheduled[0])
    elif kind == "season":
        shown_on = "/season/%d?week=season" % season
    elif kind == "week" and week:
        # The week after this one on the calendar, not the week after it with
        # scores in. 2026 week one's account has been on the season page since
        # it was written -- week two is where it reads -- and this said it was
        # on no page, because nobody has played week two yet.
        nxt = next((w for w in scheduled if w > week), None)
        shown_on = "/season/%d?week=%d" % (season, nxt) if nxt else None

    # A recap needs a champion and a week needs scores. Saying which is
    # missing beats a button that fails after thirty seconds.
    blocked = ""
    if not summaries.available():
        blocked = "No GEMINI_API_KEY is set in this environment."
    elif kind == "season" and not finished:
        blocked = ("%s has no bracket yet, so there is no championship game "
                   "to read a champion from. A recap is written from the "
                   "final table and the bracket." % season
                   if not final["drawn"] else
                   "%s's championship game has no score yet. A recap is "
                   "written from the final table and the bracket." % season)
    elif kind == "week" and not weeks:
        blocked = "No week of %s has scores yet." % season
    elif kind == "week" and week and week == last:
        # Blocked rather than removed from the picker. 2025's week seventeen
        # account exists and is published, and a week taken off the list is a
        # week nobody can reach to read or discard.
        blocked = ("Week %d is the week %s ends in, and the season recap "
                   "covers it. A week's account is read on the following "
                   "week's page and this one has no following week, so "
                   "nothing is written for it." % (week, season))

    return templates.TemplateResponse(
        request=request, name="admin_summaries.html",
        context={"years": years, "season": season, "kinds": SUMMARY_KINDS,
                 "kind": kind, "week": week, "weeks": weeks,
                 "written_weeks": written_weeks, "name": name,
                 "heading": name[:1].upper() + name[1:],
                 "draft": draft, "published": published, "blocked": blocked,
                 "at_a_glance": at_a_glance, "shown_on": shown_on,
                 "account": account, "model": summaries.MODEL})


@app.post("/admin/summaries/generate")
async def admin_summary_generate(request: Request):
    """Write one, unpublished. Slow on purpose: the call takes twenty seconds
    or so and the admin is standing here waiting for it, which is the whole
    reason the weekly ones are fired by score entry instead."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    kind = form.get("kind") or "preview"
    week = int(form.get("week") or 0) or None
    back = "/admin/summaries?season=%d" % season

    if kind not in dict(SUMMARY_KINDS):
        return RedirectResponse(
            url=summaries_url(season, "preview",
                              error="%s summaries are not written yet."
                                    % kind.title()), status_code=303)
    if kind == "week" and not week:
        return RedirectResponse(
            url=summaries_url(season, kind, error="Choose a week to write about."),
            status_code=303)
    if kind == "week":
        with get_db() as conn:
            if week == final_week(conn, season):
                return RedirectResponse(
                    url=summaries_url(season, kind, week,
                                      error="Week %d is the week %s ends in. "
                                            "The season recap covers it."
                                            % (week, season)),
                    status_code=303)

    # The same week can be on its way from the clock at this moment. Refused
    # rather than run alongside: two calls would be paid for and the slower
    # one's draft would delete the faster one's on the way in.
    attempt = None
    if kind == "week" and not start_writing(season, week):
        return RedirectResponse(
            url=summaries_url(season, kind, week,
                              error="Week %d is being written right now. Give "
                                    "it a moment and look again." % week),
            status_code=303)
    if kind == "week":
        try:
            with get_db() as conn:
                attempt = begin_attempt(conn, season, week, "summaries")
        except Exception:
            log.exception("could not open the attempt record for %s week %s",
                          season, week)
    try:
        with get_db() as conn:
            try:
                _, missed = write_one_summary(conn, season, kind, week)
            except summaries.SummaryError as e:
                # The toast says this once and then deletes itself from the
                # URL, so without this line a failure leaves no trace at all
                # -- the background writer logs its own and this path did not.
                log.warning("could not write the %s summary for %s%s: %s",
                            kind, season, " week %s" % week if week else "", e)
                if kind == "week":
                    note_failed_attempt(conn, season, week, e, attempt)
                return RedirectResponse(
                    url=summaries_url(season, kind, week, error=str(e)),
                    status_code=303)
            # Written by hand is still written: a week with an account has
            # nothing left to retry, and a job still ticking would put a
            # stale failure above it on the scores page.
            if kind == "week":
                end_attempt(conn, attempt)
                finish_summary_job(conn, season, week)
    finally:
        if kind == "week":
            stop_writing(season, week)

    what = {"preview": "the %s preview" % season,
            "season": "the %s recap" % season}.get(kind, "the week %s recap" % week)
    note = "Wrote %s. Read it before publishing." % what
    if missed:
        # Reported rather than hidden: the retry already had its go, and an
        # admin deciding whether to publish should know who was left out.
        note += " Not mentioned: %s." % ", ".join(missed)
    return RedirectResponse(url=summaries_url(season, kind, week, msg=note),
                            status_code=303)


def _scores_url(season, week, mode="", msg="", error=""):
    """Back to the week that was being worked on, at the account.

    Built here rather than passed through a form field: a redirect target
    taken from a request is a redirect somebody else can aim.
    """
    from urllib.parse import quote
    url = "/admin/scores?season=%d&week=%d" % (season, week)
    if mode:
        url += "&mode=%s" % quote(mode)
    if msg:
        url += "&msg=" + quote(msg)
    if error:
        url += "&error=" + quote(error)
    return url + "#account"


@app.post("/admin/scores/draw")
async def admin_scores_draw(request: Request):
    """Draw a playoff week by hand.

    The backup. Saving the week before draws the next one automatically, and
    this is here for when that did not happen -- a save that failed halfway,
    a bracket cleared to be redrawn, or a season whose playoff weeks were
    imported before any of this existed.

    It is the same function the save calls, so the two cannot disagree about
    what the bracket is.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    week = int(form["week"])
    mode = form.get("mode") or "quarterfinal"

    with get_db() as conn:
        made, why = generate_playoff_week(conn, season, week)
        if made:
            conn.commit()
    back = f"/admin/scores?season={season}&week={week}&mode={mode}"
    if why:
        return RedirectResponse(back + "&error=" + quote(why), status_code=303)
    return RedirectResponse(
        back + "&msg=" + quote("Week %d drawn: %d game%s."
                               % (week, len(made),
                                  "" if len(made) == 1 else "s")),
        status_code=303)


@app.post("/admin/scores/summary")
async def admin_scores_summary(request: Request):
    """Write the week's account again, from the page the scores were entered on.

    Deliberately not the same thing as the automatic one: this skips the
    guard that stops a corrected week writing itself twice, because asking
    for it again is the whole point. It still runs off the request thread,
    so the answer is the page reloading rather than a minute of nothing.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    season, week = int(form["season"]), int(form["week"])
    mode = form.get("mode") or ""

    if not summaries.available():
        return RedirectResponse(
            url=_scores_url(season, week, mode,
                            error="No GEMINI_API_KEY is set, so nothing can "
                                  "be written."), status_code=303)
    started = queue_week_summary(season, week, force=True)
    if not started:
        with get_db() as conn:
            done = week_is_complete(conn, season, week)
            last = week == final_week(conn, season)
        return RedirectResponse(
            url=_scores_url(season, week, mode,
                            error="Week %d is the week the season ends in. "
                                  "The season recap covers it, and a week's "
                                  "account has nowhere to appear after the "
                                  "last week." % week if last else
                            "Already being written, give it a moment."
                            if done else
                            "Week %d is not finished, so there is nothing to "
                            "write about yet." % week), status_code=303)
    return RedirectResponse(
        url=_scores_url(season, week, mode,
                        msg="Writing the week %d account. It takes about half "
                            "a minute." % week), status_code=303)


@app.post("/admin/summaries/publish")
async def admin_summary_publish(request: Request):
    """Make one visible. The season page reads published rows only, so this
    is the moment a summary becomes something the league can see."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    sid = int(form["summary_id"])
    # "scores" is the only other page these can be pressed from, and it is
    # matched rather than followed: a redirect target read out of a form is a
    # redirect somebody else can aim.
    from_scores = form.get("back") == "scores"
    week_back = int(form.get("week") or 0)
    back = "/admin/summaries?season=%d" % season

    # Publishing replaces whatever was published for the same thing. Two
    # statements rather than one: a data-modifying CTE that deletes and then
    # updates the same table gives no ordering guarantee, and the unique
    # index would reject the pair in whichever order it did not like.
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                select season_year, kind, week, matchup_id from summaries
                where summary_id = %s and published_at is null
            """, (sid,))
            target = cur.fetchone()
            row = None
            if target:
                cur.execute("""
                    delete from summaries
                    where season_year = %(season_year)s and kind = %(kind)s
                      and week is not distinct from %(week)s
                      and matchup_id is not distinct from %(matchup_id)s
                      and published_at is not null
                """, target)
                cur.execute("""
                    update summaries set published_at = now()
                    where summary_id = %s
                    returning kind, week
                """, (sid,))
                row = cur.fetchone()
        conn.commit()

    if not row:
        if from_scores:
            return RedirectResponse(
                url=_scores_url(season, week_back,
                                error="That account is already published."),
                status_code=303)
        return RedirectResponse(
            url=back + "&error=" + quote("That summary is already published."),
            status_code=303)
    what = ("the week %s recap" % row["week"]) if row["week"] else            ("the %s %s" % (season, "preview" if row["kind"] == "preview" else "recap"))
    if from_scores:
        return RedirectResponse(
            url=_scores_url(season, week_back,
                            msg="Published the week %s account. The league can "
                                "see it now." % row["week"]), status_code=303)
    return RedirectResponse(
        url=summaries_url(season, row["kind"], row["week"],
                          msg="Published %s. The league can see it now." % what),
        status_code=303)


@app.post("/admin/summaries/discard")
async def admin_summary_discard(request: Request):
    """Throw one away.

    A draft by preference: it has never been seen and nothing is lost. The
    published one only when there is no draft left to remove instead, and only
    because there is otherwise no way to unsay something -- publishing replaces
    a published summary but nothing withdraws one. That is a deletion the
    league will notice, so the button that sends it says which it is about to
    do and asks first.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    sid = int(form["summary_id"])
    from_scores = form.get("back") == "scores"
    week_back = int(form.get("week") or 0)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                delete from summaries where summary_id = %s
                returning kind, week, published_at is not null as was_live
            """, (sid,))
            row = cur.fetchone()
        conn.commit()

    if not row:
        if from_scores:
            return RedirectResponse(
                url=_scores_url(season, week_back,
                                error="Nothing to remove: it is already gone."),
                status_code=303)
        return RedirectResponse(
            url="/admin/summaries?season=%d" % season + "&error="
                + quote("Nothing to remove: it is already gone."),
            status_code=303)
    note = ("Removed the published summary. The season page has nothing there "
            "now." if row["was_live"] else "Draft removed.")
    if from_scores:
        return RedirectResponse(
            url=_scores_url(season, week_back, msg=note), status_code=303)
    return RedirectResponse(
        url=summaries_url(season, row["kind"], row["week"], msg=note),
        status_code=303)


@app.get("/admin/season-setup", response_class=HTMLResponse)
def admin_season_setup(request: Request, season: int = 0):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    with get_db() as conn:
        rows = query(conn, "select season_year, is_complete from seasons order by season_year desc")
        known = [r["season_year"] for r in rows]
        # The year to offer next is one past the newest, so a season with no
        # row of its own can still be chosen and stood up.
        nxt = (max(known) + 1) if known else 2022
        years = [nxt] + known

        steps = counts = None
        if not season:
            # Where the work is, rather than the oldest season still running.
            # The old rule landed on a year whose eight steps were all long
            # done -- in October that is the season being played, a page of
            # ticks -- and left the year somebody actually came to start
            # hidden in the picker behind it.
            #
            # The loop stops at the first season with something outstanding
            # and keeps what it worked out, so the common case costs nothing:
            # the page needs those steps anyway.
            for y in sorted(r["season_year"] for r in rows
                            if not r["is_complete"]):
                st, ct = season_setup_steps(conn, y)
                if any(x["state"] != "done" for x in st):
                    season, steps, counts = y, st, ct
                    break
            else:
                season = nxt
        if steps is None:
            steps, counts = season_setup_steps(conn, season)

        # Defaults for a season that does not exist yet, cloned from the most
        # recent one that does. team_count has been 12 and keeper_count 3
        # every year, so cloning is right nearly always and retyping it is
        # only a chance to get it wrong.
        prev = query(conn, """
            select season_year, team_count, keeper_count from seasons
            where season_year < %s order by season_year desc limit 1
        """, (season,))
        prev = prev[0] if prev else {"season_year": None, "team_count": 12,
                                     "keeper_count": 3}

        # The dates this season holds, if it exists, and the Sunday the NFL
        # pattern says week one falls on. The pattern is offered as the value
        # rather than enforced: it has held for every season the league has
        # run, and the admin confirming it beats the admin working out which
        # Sunday it was from nothing. Unlike a team count these are editable
        # after creation -- a deadline is a decision the league can revise,
        # and every season that existed before the column did needed its week
        # one filling in.
        dates = query(conn, """
            select week_one_sunday, trade_deadline, draft_at from seasons
            where season_year = %s
        """, (season,))
        dates = dates[0] if dates else {"week_one_sunday": None,
                                        "trade_deadline": None,
                                        "draft_at": None}
        suggested = nfl_first_sunday(season)

        # Every owner, with last season's team name carried forward. An owner
        # who held a team last year is ticked; a retired one never is. The
        # roster changes by a manager or two a year, so starting from last
        # year's twelve and editing the exceptions is less work than starting
        # from an empty page.
        roster = query(conn, """
            select o.owner_id, o.username, o.is_retired,
                   prev.team_name as carried,
                   now_t.team_name as current_name,
                   (now_t.team_id is not null) as assigned
            from owners o
            left join teams prev on prev.owner_id = o.owner_id
                                and prev.season_year = %s
            left join teams now_t on now_t.owner_id = o.owner_id
                                 and now_t.season_year = %s
            order by o.is_retired, o.username
        """, (prev["season_year"], season))

    done = sum(1 for s in steps if s["state"] == "done")
    return templates.TemplateResponse(
        request=request, name="admin_season_setup.html",
        context={"years": years, "season": season, "steps": steps,
                 "counts": counts, "done": done, "total": len(steps),
                 "prev": prev, "roster": roster, "dates": dates,
                 "suggested": suggested, "known": known})


@app.post("/admin/season-setup/season")
async def admin_create_season(request: Request):
    """Step 1: the seasons row. Every other step hangs off it."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    teams = int(form.get("team_count") or 12)
    keepers = int(form.get("keeper_count") or 3)
    back = "/admin/season-setup?season=%d" % season

    dates, err = _read_season_dates(form, season)
    if err:
        return RedirectResponse(url=back + "&error=" + quote(err),
                                status_code=303)

    if teams % 2:
        # The rivalry and schedule generators both pair the league up.
        err = "An odd team count cannot be paired for rivalries or a schedule."
    elif not 2 <= teams <= 32:
        err = "That team count is not a league."

    if not err:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("select 1 from seasons where season_year = %s", (season,))
                if cur.fetchone():
                    err = "%s already exists." % season
                else:
                    cur.execute("""
                        insert into seasons (season_year, team_count,
                                             keeper_count, is_complete,
                                             week_one_sunday, trade_deadline,
                                             draft_at)
                        values (%s, %s, %s, false, %s, %s, %s)
                    """, (season, teams, keepers, dates["week_one_sunday"],
                          dates["trade_deadline"], dates["draft_at"]))
            if not err:
                conn.commit()
                # nav_seasons caches the year list for five minutes and
                # nothing clears it, so without this the season just created
                # is missing from the nav, the season page's year picker and
                # the calendar until the window runs out. Which does not read
                # as a stale list -- it reads as the create having failed, on
                # the one page whose whole job is saying what exists.
                #
                # Only here. The dates route changes columns this query does
                # not select, and reset_season.py runs in its own process.
                _season_cache["at"] = 0.0

    if err:
        return RedirectResponse(url=back + "&error=" + quote(err), status_code=303)
    return RedirectResponse(
        url=back + "&msg=" + quote("%s created, %d teams, %d keepers each, "
                                   "week one %s"
                                   % (season, teams, keepers,
                                      dates["week_one_sunday"])),
        status_code=303)


@app.post("/admin/season-setup/dates")
async def admin_season_dates(request: Request):
    """The two dates of an existing season.

    Separate from creation because these are the only part of step one that
    moves. A team count is structural and changing it after the schedule is
    drawn breaks things downstream; a deadline is a decision the league can
    revise, and week one needed correcting for every season that existed
    before the column did.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    back = "/admin/season-setup?season=%d" % season

    dates, err = _read_season_dates(form, season)
    if err:
        return RedirectResponse(url=back + "&error=" + quote(err),
                                status_code=303)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                update seasons set week_one_sunday = %s, trade_deadline = %s,
                       draft_at = %s, updated_at = now()
                 where season_year = %s
            """, (dates["week_one_sunday"], dates["trade_deadline"],
                  dates["draft_at"], season))
            changed = cur.rowcount
    if not changed:
        return RedirectResponse(
            url=back + "&error=" + quote("%s does not exist yet." % season),
            status_code=303)
    return RedirectResponse(
        url=back + "&msg=" + quote(
            "Week one is %s, trading closes %s%s"
            % (dates["week_one_sunday"], dates["trade_deadline"],
               ", drafting %s" % league_hour(dates["draft_at"])
               if dates["draft_at"] else "")),
        status_code=303)


@app.post("/admin/season-setup/teams")
async def admin_season_teams(request: Request):
    """Step 2: who is in the league this year, and what their team is called.

    Adding and renaming are free. Removing is the careful half: a team_id is
    referenced by matchups, rosters, draft picks, keeper selections and
    transactions, so an owner who already has results against their name is
    kept and reported rather than cascaded away.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    back = "/admin/season-setup?season=%d" % season
    picked = [int(o) for o in form.getlist("owner")]

    with get_db() as conn:
        rows = query(conn, "select team_count from seasons where season_year = %s", (season,))
        if not rows:
            return RedirectResponse(
                url=back + "&error=" + quote("Create the season row first."),
                status_code=303)
        want = rows[0]["team_count"]
        if len(picked) != want:
            return RedirectResponse(
                url=back + "&error=" + quote(
                    "%s needs exactly %d teams and %d were chosen. The rivalry "
                    "and schedule generators both pair the league up."
                    % (season, want, len(picked))), status_code=303)

        existing = {r["owner_id"]: r for r in query(conn, """
            select owner_id, team_id, team_name from teams where season_year = %s
        """, (season,))}

        blocked = []
        added = renamed = removed = 0
        with conn.cursor() as cur:
            for oid in picked:
                name = (form.get("name_%d" % oid) or "").strip()
                if not name:
                    return RedirectResponse(
                        url=back + "&error=" + quote("Every team needs a name."),
                        status_code=303)
                if oid in existing:
                    if existing[oid]["team_name"] != name:
                        cur.execute("""update teams set team_name = %s, updated_at = now()
                                       where season_year = %s and owner_id = %s""",
                                    (name, season, oid))
                        renamed += 1
                else:
                    # team_id is generated always as identity -- never supplied.
                    cur.execute("""insert into teams (season_year, owner_id, team_name)
                                   values (%s, %s, %s)""", (season, oid, name))
                    added += 1

            for oid, row in existing.items():
                if oid in picked:
                    continue
                cur.execute("""
                    select (select count(*) from matchups
                              where team_a_id = %(t)s or team_b_id = %(t)s)
                         + (select count(*) from rosters where team_id = %(t)s)
                         + (select count(*) from draft_picks where team_id = %(t)s)
                         + (select count(*) from keeper_selections where team_id = %(t)s)
                         + (select count(*) from transactions
                              where to_team_id = %(t)s or from_team_id = %(t)s)
                """, {"t": row["team_id"]})
                if cur.fetchone()[0]:
                    blocked.append(row["team_name"])
                else:
                    cur.execute("delete from teams where team_id = %s", (row["team_id"],))
                    removed += 1
        conn.commit()

    if blocked:
        return RedirectResponse(
            url=back + "&error=" + quote(
                "Kept %s: there are already results against that team this "
                "season. Clear those first if the owner really is leaving."
                % ", ".join(blocked)), status_code=303)

    said = []
    for n, word in ((added, "added"), (renamed, "renamed"), (removed, "removed")):
        if n:
            said.append("%d %s" % (n, word))
    return RedirectResponse(
        url=back + "&msg=" + quote("%s teams: %s" % (season, ", ".join(said) or "no change")),
        status_code=303)


@app.get("/admin/rivals", response_class=HTMLResponse)
def admin_rivals(request: Request, season: int = 0, preview: int = 0):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")

    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]

        current = query(conn, """
            select r.owner_id, o.username, r.rival_owner_id, ro.username as rival,
                   r.score, r.source
            from rivalries r
            join owners o on o.owner_id = r.owner_id
            join owners ro on ro.owner_id = r.rival_owner_id
            where r.season_year = %s order by o.username
        """, (season,))

        ids, names, score, detail = rivalry_scores(conn, season)

    proposed = []
    total = None
    if preview:
        pairs, total = best_pairing(ids, score)
        for a, b in (pairs or []):
            key = (a, b) if a < b else (b, a)
            d = detail.get(key, {})
            proposed.append({
                "a": names[a], "b": names[b], "a_id": a, "b_id": b,
                "score": round(score.get(key, 0.0), 1),
                "games": d.get("games", 0), "playoff": d.get("playoff", 0),
                "close": d.get("close", 0), "prior": d.get("prior", 0)})
        proposed.sort(key=lambda x: -x["score"])

    grid = []
    for a in ids:
        row = {"name": names[a], "cells": []}
        for b in ids:
            if a == b:
                row["cells"].append(None)
            else:
                key = (a, b) if a < b else (b, a)
                row["cells"].append(round(score.get(key, 0.0), 1))
        grid.append(row)

    return templates.TemplateResponse(
        request=request, name="admin_rivals.html",
        context={"years": years, "season": season, "current": current,
                 "proposed": proposed, "total": total,
                 "preview": preview,
                 # Generating throws away a hand-made pairing without saying
                 # so. Counted here so the page can warn before it happens
                 # rather than after.
                 "handmade": sum(1 for c in current
                                 if c["source"] == "manual") // 2,
                 "owners": [{"owner_id": i, "username": names[i]} for i in ids],
                 "grid": grid, "headers": [names[i] for i in ids]})


@app.post("/admin/rivals/generate")
async def admin_rivals_generate(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    me = request.session.get("owner_id")
    form = await request.form()
    season = int(form["season"])

    with get_db() as conn:
        ids, names, score, _ = rivalry_scores(conn, season)
        pairs, total = best_pairing(ids, score)
        if not pairs:
            return RedirectResponse(
                url=f"/admin/rivals?season={season}&error=" +
                    quote("Need an even number of managers"), status_code=303)
        with conn.cursor() as cur:
            cur.execute("delete from rivalries where season_year = %s", (season,))
            for a, b in pairs:
                key = (a, b) if a < b else (b, a)
                s = round(score.get(key, 0.0), 2)
                cur.execute("""
                    insert into rivalries
                        (season_year, owner_id, rival_owner_id, score, source, created_by)
                    values (%s, %s, %s, %s, 'auto', %s), (%s, %s, %s, %s, 'auto', %s)
                """, (season, a, b, s, me, season, b, a, s, me))
        conn.commit()

    return RedirectResponse(
        url=f"/admin/rivals?season={season}&msg=" +
            quote(f"{len(pairs)} rivalries generated"), status_code=303)


@app.post("/admin/rivals/set")
async def admin_rivals_set(request: Request):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    me = request.session.get("owner_id")
    form = await request.form()
    season = int(form["season"])

    picks = {}
    for key in form.keys():
        if key.startswith("rival_"):
            raw = (form.get(key) or "").strip()
            if raw:
                picks[int(key.split("_", 1)[1])] = int(raw)

    problems = []
    with get_db() as conn:
        ids, names, score, _ = rivalry_scores(conn, season)
        for a in ids:
            if a not in picks:
                problems.append(f"{names[a]} has no rival.")
        for a, b in picks.items():
            if a == b:
                problems.append(f"{names.get(a, a)} cannot rival themselves.")
            elif b not in names:
                problems.append(f"{names.get(a, a)} picks somebody who is "
                                f"not in the {season} league.")
            elif picks.get(b) != a:
                problems.append(
                    f"{names[a]} picks {names[b]}, "
                    f"but not the other way round.")

        if problems:
            return RedirectResponse(
                url=f"/admin/rivals?season={season}&error=" +
                    quote(" ".join(sorted(set(problems)))), status_code=303)

        with conn.cursor() as cur:
            cur.execute("delete from rivalries where season_year = %s", (season,))
            for a, b in picks.items():
                key = (a, b) if a < b else (b, a)
                cur.execute("""
                    insert into rivalries
                        (season_year, owner_id, rival_owner_id, score, source, created_by)
                    values (%s, %s, %s, %s, 'manual', %s)
                """, (season, a, b, round(score.get(key, 0.0), 2), me))
        conn.commit()

    return RedirectResponse(
        url=f"/admin/rivals?season={season}&msg=" + quote("Rivalries saved"),
        status_code=303)



import collections as _collections
import itertools as _itertools
import random as _random


def _pk(a, b):
    return (a, b) if a < b else (b, a)


def meeting_history(conn, season):
    """Regular-season meetings between each pair, all seasons before `season`."""
    rows = query(conn, """
        select g.owner_id, g.opponent_owner_id, count(*) as n
        from game_log g
        where g.season_year < %s and g.game_type = 'regular'
        group by g.owner_id, g.opponent_owner_id
    """, (season,))
    hist = {}
    for r in rows:
        k = _pk(r["owner_id"], r["opponent_owner_id"])
        hist[k] = max(hist.get(k, 0), r["n"])
    return hist


def _choose_doubles(ids, hist, rng, tries=4000):
    best = None
    for _ in range(tries):
        deg = {i: 0 for i in ids}
        chosen = []
        pairs = [_pk(a, b) for a, b in _itertools.combinations(ids, 2)]
        rng.shuffle(pairs)
        pairs.sort(key=lambda p: hist.get(p, 0) + rng.random() * 0.5)
        for p in pairs:
            a, b = p
            if deg[a] < 3 and deg[b] < 3:
                chosen.append(p)
                deg[a] += 1
                deg[b] += 1
        if all(v == 3 for v in deg.values()):
            cost = sum(hist.get(p, 0) for p in chosen)
            if best is None or cost < best[0]:
                best = (cost, chosen)
    return best[1] if best else None


def _greedy_matching(ids, pool, rng):
    """As many disjoint pairs from `pool` as will fit, not necessarily all.

    _one_matching insists on covering everybody, which is right for a week
    drawn from one pool and wrong for a week that takes what it can from the
    doubled pairs and fills the rest from elsewhere.
    """
    avail = [p for p, c in pool.items() if c > 0]
    rng.shuffle(avail)
    out, used = [], set()
    for a, b in avail:
        if a not in used and b not in used:
            out.append(_pk(a, b))
            used.add(a)
            used.add(b)
    return out


def _one_matching(ids, pool, rng):
    adj = _collections.defaultdict(list)
    for p, c in pool.items():
        if c > 0:
            adj[p[0]].append(p[1])
            adj[p[1]].append(p[0])
    out = []

    def rec(remaining):
        if not remaining:
            return True
        remaining.sort(key=lambda x: len([y for y in adj[x] if y in remaining]))
        a = remaining[0]
        opts = [y for y in adj[a] if y in remaining]
        rng.shuffle(opts)
        for b in opts:
            out.append(_pk(a, b))
            rest = [x for x in remaining if x != a and x != b]
            if rec(rest):
                return True
            out.pop()
        return False

    return out if rec(list(ids)) else None



def generate_schedule(ids, hist, rival_pairs, seed, weeks=14, rival_week=10,
                      min_gap=4):
    """Fourteen weeks, built so that a rematch is never close behind.

    The old version scattered the doubled pairs anywhere across the round
    robin and then checked afterwards that no pair met within min_gap weeks,
    retrying until one stuck. It worked for a gap of two and could not reach
    five at all -- eight hundred attempts, every one refused. 2026 came out
    with Curtis meeting David in weeks 11 and 13, and Niall meeting Tom in
    the same two: played, a week off, played again.

    So the rematches are placed rather than searched for. The three weeks of
    rematches at the end are decided first and their pairings are played
    again at the start of the season, which puts nine to thirteen weeks
    between the two meetings instead of hoping for four:

        weeks 1-3     the doubled pairs, first meeting
        weeks 4-9, 11 the pairs that meet once
        week 10       the rivalries, every one of them
        weeks 12-14   the doubled pairs again

    A rival pair that is also doubled is the exception, and it is a real one:
    the rivalry is pinned to week 10, so that *is* their first meeting and
    they cannot also open the season against each other. Their second falls
    in week 14, the furthest away the season has -- a gap of four. Rivals get
    doubled more often than you would guess, because the rivalry weighting
    and the doubling weighting are both drawn to a pair who matter to each
    other and rarely meet: across two hundred draws Tulio and Joey were
    doubled every single time.

    Each rival pair taken out of weeks 1-3 leaves a slot there, filled by a
    pair who meet once. The counts still land exactly: 18 doubled pairs and
    48 single ones is 84 games, which is fourteen weeks of six.
    """
    ids = sorted(ids)
    rng = _random.Random(seed)
    rp = [_pk(a, b) for a, b in rival_pairs]
    rivals = set(rp)
    # Doubled pairs who are also rivals: week 10 and week 14, and out of the
    # opening weeks entirely.
    rr = len(ids) - 1
    # The rematch weeks, and the same number of weeks at the front for their
    # first meetings. Derived from each other rather than counted twice: the
    # first attempt worked one out from the squad size and got four where
    # there were three to mirror.
    closing = list(range(rr + 1, weeks + 1))             # weeks 12..14
    opening = list(range(1, len(closing) + 1))           # weeks 1..3

    # Which opponents a manager plays twice is drawn inside the loop, not
    # once outside it. Some draws cannot be scheduled at all -- a set with a
    # single doubled rivalry is much harder to place than one with two, and
    # every seed that produced one failed, a third of them, with all four
    # hundred attempts beating against the same impossible set. Re-drawing
    # rescued every one of them on the first alternative tried.
    # Two loops, and both are needed. Which opponents a manager plays
    # twice is drawn in the outer one: some draws cannot be scheduled at
    # all -- a set with a single doubled rivalry is far harder to place
    # than one with two -- and every seed that produced one failed with
    # all four hundred attempts beating against the same impossible set.
    #
    # Drawing a fresh set every attempt is not the fix either, and that
    # was tried: it gives each set a single go, and the construction is
    # random enough to fail a workable set. Ten sets, forty goes each.
    for _ in range(10):
        doubles = _choose_doubles(ids, hist, rng, tries=400)
        if not doubles:
            continue
        doubleset = set(doubles)
        late = [p for p in doubles if p in rivals]
        free = [p for p in doubles if p not in rivals]
        if len(late) > len(ids) // 2:
            continue

        single = _collections.Counter(
            _pk(a, b) for a, b in _itertools.combinations(ids, 2))
        for p in doubles:
            single[p] -= 1      # a doubled pair's second meeting is not a single
        if any(single[p] < 0 for p in rp):
            return None, "Rivalry pairings are not valid matchups."


        for _ in range(40):
            # The closing weeks first, because everything else is arranged around
            # them. The rival rematches are pinned to the last of them.
            tail = {w: [] for w in closing}
            tail[closing[-1]] = list(late)
            pool = _collections.Counter(free)
            ok = True
            for w in closing:
                need = len(ids) // 2 - len(tail[w])
                if need:
                    taken = {x for p in tail[w] for x in p}
                    rest = [i for i in ids if i not in taken]
                    m = _one_matching(rest, pool, rng)
                    if m is None or len(m) != need:
                        ok = False
                        break
                    tail[w] += m
                    for p in m:
                        pool[p] -= 1
            if not ok or sum(pool.values()):
                continue

            # The same doubled pairs open the season, but not in the same
            # arrangement. Copying each closing week verbatim looks tidy and does
            # not work: a doubled rival is pinned to weeks ten and fourteen, so
            # it drops out of the copy, and the two managers it frees are each
            # other's opponent -- a doubled pair, who cannot be paired again, and
            # there is no other way to pair exactly two people. Every seed that
            # doubled exactly one rival failed on that, which was a third of
            # them. Two doubled rivals frees four managers and three ways to pair
            # them, which is why those seeds worked and hid it.
            #
            # So the opening weeks take the doubled pairs greedily and fill the
            # gaps with pairs who meet once. The rematch gap is nine to thirteen
            # weeks rather than a flat eleven, and the season no longer opens
            # with a verbatim rehearsal of its last three weeks.
            out = dict(tail)
            spare = _collections.Counter(single)
            open_pool = _collections.Counter(free)
            head = {}
            for w in opening:
                got = _greedy_matching(ids, open_pool, rng)
                for p in got:
                    open_pool[p] -= 1
                taken = {x for p in got for x in p}
                rest = [i2 for i2 in ids if i2 not in taken]
                if rest:
                    m = _one_matching(rest, spare, rng)
                    if m is None:
                        got = None
                    else:
                        got = got + m
                        for p in m:
                            spare[p] -= 1
                if got is None:
                    break
                head[w] = got
            # Every doubled pair has to have had its first meeting by now.
            if len(head) != len(opening) or sum(open_pool.values()):
                continue
            out.update(head)

            # Week ten is the rivalries, and the rest of the single meetings fill
            # what is left between.
            out[rival_week] = list(rp)
            for p in rp:
                # Only the rivals who meet once. A doubled rival's two games are
                # already spoken for -- week ten here and week fourteen above --
                # and taking one from the single pool as well drove it negative,
                # which rejected every attempt a rival happened to be doubled in.
                # Rivals are doubled in most draws, so that was nearly all of them.
                if p not in doubleset:
                    spare[p] -= 1
            if any(v < 0 for v in spare.values()):
                continue

            middle = [w for w in range(1, rr + 1)
                      if w not in out and w != rival_week]
            fail = False
            for w in middle:
                m = _one_matching(ids, spare, rng)
                if m is None:
                    fail = True
                    break
                out[w] = m
                for p in m:
                    spare[p] -= 1
            if fail or sum(spare.values()):
                continue

            when = _collections.defaultdict(list)
            for w, ms in out.items():
                for p in ms:
                    when[p].append(w)
            if all(len(ws) < 2 or (max(ws) - min(ws)) >= min_gap
                   for ws in when.values()):
                return out, None

    if not _choose_doubles(ids, hist, rng, tries=400):
        return None, "Could not build the doubled-opponent set."
    return None, ("Could not fit a schedule with the rematches far enough "
                  "apart. Generate again.")


@app.get("/admin/schedule", response_class=HTMLResponse)
def admin_schedule(request: Request, season: int = 0, seed: int = 0):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")

    with get_db() as conn:
        years = query(conn, "select season_year from seasons order by season_year desc")
        if not season:
            season = years[0]["season_year"]

        teams_list = query(conn, """
            select t.team_id, t.owner_id, t.team_name, o.username
            from teams t join owners o on o.owner_id = t.owner_id
            where t.season_year = %s order by o.username
        """, (season,))

        rivals = query(conn, """
            select owner_id, rival_owner_id from rivalries
            where season_year = %s and owner_id < rival_owner_id
        """, (season,))

        # What saving would actually destroy, and what it would leave. Saying
        # "weeks with scores are left alone" is true and is not a number.
        standing = query(conn, """
            select count(*) filter (where team_a_points is null) as replaceable,
                   count(*) filter (where team_a_points is not null) as kept
            from matchups
            where season_year = %s and game_type = 'regular'
        """, (season,))[0]

        # The schedule that is actually in the table. Rolling one and saving it
        # used to be the only way to see anything here, so the answer to "what
        # does 2026 look like" was to roll a fresh one and hope it matched.
        saved_rows = query(conn, """
            select m.week, oa.username as a, ob.username as b
            from matchups m
            join teams ta on ta.team_id = m.team_a_id
            join teams tb on tb.team_id = m.team_b_id
            join owners oa on oa.owner_id = ta.owner_id
            join owners ob on ob.owner_id = tb.owner_id
            where m.season_year = %s and m.game_type = 'regular'
            order by m.week, oa.username
        """, (season,))

        hist = meeting_history(conn, season)

    # A schedule is a whole-season object. The generator lays out fourteen
    # weeks at once and the save has no way to fit that around weeks already
    # played: it deletes only the unscored rows, so a new pairing in a played
    # week lands beside the played one instead of replacing it. Run against
    # 2025 that turns 84 matchups into 159, with twelve games in a week and
    # managers playing twice. So once a score is in, this page stops offering.
    played = bool(query(conn, """
        select 1 from matchups
        where season_year = %s and game_type = 'regular'
          and team_a_points is not null limit 1
    """, (season,)))

    saved = []
    for r in saved_rows:
        if not saved or saved[-1]["week"] != r["week"]:
            saved.append({"week": r["week"], "rival": r["week"] == 10,
                          "games": []})
        saved[-1]["games"].append((r["a"], r["b"]))

    ids = [t["owner_id"] for t in teams_list]
    names = {t["owner_id"]: t["username"] for t in teams_list}
    rival_pairs = [(r["owner_id"], r["rival_owner_id"]) for r in rivals]

    problem = None
    if not ids:
        problem = f"No teams entered for {season}."
    elif len(ids) % 2:
        problem = f"{len(ids)} managers. An even number is required."
    elif len(rival_pairs) * 2 != len(ids):
        problem = ("Rivalries are not set for this season. "
                   "Generate them on the Rivals page first.")

    team_of = {t["owner_id"]: t["team_id"] for t in teams_list}

    weeks, err, counts, pairing_code = None, None, None, ""
    if seed and not problem and not played:
        sched, err = generate_schedule(ids, hist, rival_pairs, seed)
        if sched:
            weeks = []
            for w in sorted(sched):
                weeks.append({"week": w, "rival": w == 10,
                              "games": [(names[a], names[b]) for a, b in sched[w]]})
            pair_n = _collections.Counter()
            for w in sched:
                for p in sched[w]:
                    pair_n[p] += 1
            counts = []
            for p, c in sorted(pair_n.items(), key=lambda x: (-x[1], names[x[0][0]])):
                if c > 1:
                    counts.append({"a": names[p[0]], "b": names[p[1]],
                                   "times": c, "before": hist.get(p, 0)})
            # The pairings themselves go into the form. The seed was only a
            # recipe, re-cooked at save time against whatever the meeting
            # history, teams and rivalries were by then -- change a rivalry in
            # another tab and you would have saved a schedule you never saw.
            pairing_code = ",".join(
                "%d:%d-%d" % ((w,) + tuple(sorted((team_of[a], team_of[b]))))
                for w in sorted(sched) for a, b in sched[w])

    return templates.TemplateResponse(
        request=request, name="admin_schedule.html",
        context={"years": years, "season": season, "seed": seed,
                 "weeks": weeks, "counts": counts, "error": err or problem,
                 "teams": teams_list, "saved": saved, "played": played,
                 "pairing_code": pairing_code,
                 "replaceable": standing["replaceable"], "kept": standing["kept"]})


@app.post("/admin/schedule/save")
async def admin_schedule_save(request: Request):
    """Write the schedule that was on screen.

    It used to write the seed instead and regenerate from it here, which made
    the saved schedule a function of the teams, the rivalries and the meeting
    history as they stood at save time rather than at preview time. The
    pairings come through the form now and this route only checks them.
    """
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admins only")
    from urllib.parse import quote
    form = await request.form()
    season = int(form["season"])
    seed = int(form.get("seed") or 0)

    def back(err):
        return RedirectResponse(
            url=f"/admin/schedule?season={season}&seed={seed}&error=" + quote(err),
            status_code=303)

    if not form.get("confirm"):
        return back("Tick the confirm box first")

    with get_db() as conn:
        # The rule the page is built around, enforced where it cannot be got
        # round -- a stale seeded tab, or a post by hand.
        if query(conn, """
            select 1 from matchups
            where season_year = %s and game_type = 'regular'
              and team_a_points is not null limit 1
        """, (season,)):
            return back("%d has scores entered. A schedule cannot be rolled over "
                        "a season that has started." % season)

        teams = {t["team_id"] for t in query(conn, """
            select team_id from teams where season_year = %s
        """, (season,))}

        # Parse and check what came back rather than trust it: it arrived
        # through a browser, and a bad pairing here becomes a season nobody
        # can score.
        rows, by_week = [], {}
        for token in (form.get("pairs") or "").split(","):
            try:
                week, pair = token.split(":")
                a, b = (int(x) for x in pair.split("-"))
                week = int(week)
            except ValueError:
                return back("The schedule on the page could not be read. "
                            "Roll another and save that.")
            if a >= b or a not in teams or b not in teams or not 1 <= week <= 14:
                return back("That schedule has a matchup that is not %d's. "
                            "Roll another and save that." % season)
            seen = by_week.setdefault(week, set())
            if a in seen or b in seen:
                return back("Week %d has a manager playing twice. Roll another "
                            "and save that." % week)
            seen.update((a, b))
            rows.append((season, week, "regular", a, b))

        want = len(teams) // 2
        if len(by_week) != 14 or any(len(v) != len(teams) for v in by_week.values()):
            return back("That schedule is not fourteen full weeks of %d games. "
                        "Roll another and save that." % want)

        with conn.cursor() as cur:
            # Nothing has been played -- checked above -- so the whole regular
            # season goes, rather than the unscored part of it.
            cur.execute("""
                delete from matchups
                where season_year = %s and game_type = 'regular'
            """, (season,))
            cur.executemany("""
                insert into matchups
                    (season_year, week, game_type, team_a_id, team_b_id)
                values (%s, %s, %s, %s, %s)
            """, rows)
        conn.commit()

    # No seed: the page that returns shows the saved schedule, which is now
    # the thing that was just written, rather than the proposal it came from.
    return RedirectResponse(
        url=f"/admin/schedule?season={season}&msg=" +
            quote(f"{len(rows)} matchups saved"), status_code=303)


@app.post("/tasks/summaries")
async def tasks_summaries(request: Request):
    """Start whatever week's account is due. Called by a clock, not a person.

    Render's free tier has no scheduler, so the clock is outside: a GitHub
    Action posts here every five minutes. That it also wakes the app from its
    spin-down is a second benefit rather than the point -- a cold start adds
    half a minute to whichever ping lands first and nothing else changes.

    Behind a shared secret rather than the admin session, because there is
    nobody signed in. The secret is compared in constant time; it guards a
    thing that spends money, and an endpoint that answers a wrong token
    faster than a nearly-right one is an endpoint that will eventually tell
    somebody the token.

    Nothing here decides anything. Whether a week is due, and whether it has
    already been written, are settled by the claim in claim_summary_jobs --
    so a ping that arrives twice, or two that arrive at once, cost one call
    between them.
    """
    token = os.environ.get("TASKS_TOKEN")
    if not token:
        # Not an error worth alarming about: it means this deployment has no
        # clock wired up, which is the normal state of a laptop.
        raise HTTPException(status_code=503,
                            detail="No TASKS_TOKEN is set in this environment")
    sent = request.headers.get("x-tasks-token") or ""
    if not hmac.compare_digest(sent, token):
        raise HTTPException(status_code=403, detail="Bad task token")
    started = run_due_summaries("task")
    if started:
        log.info("task: started %d summar%s: %s", len(started),
                 "y" if len(started) == 1 else "ies", started)
    return {"started": started}


@app.get("/health-check-tail")
def _tail_marker():
    return {"ok": True}


