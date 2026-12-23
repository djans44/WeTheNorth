"""Generated prose about the league.

Domain logic in its own module, like app/crests.py: the web app calls in, and
nothing here imports FastAPI.

The model is called over plain HTTPS rather than through a client library.
The request is one POST with a JSON body, the project carries twenty-odd
dependencies and no HTTP client beyond urllib, and adding an SDK to Render for
one endpoint would cost more than it saves.
"""
import datetime
import json
import logging
import os
import time
import urllib.error
import urllib.request

from app import honours
from app import standings

# The same logger main.py uses, so these land in Render's stream
# beside the request that caused them rather than in a channel of
# their own that nobody is reading.
log = logging.getLogger("uvicorn.error")

# Pinned rather than an alias. `gemini-flash-latest` would move under us, and
# the summaries table records which model wrote each row -- a name that means
# something different next month makes that record a lie.
#
# 2.5-flash was the obvious choice and is refused for a key created today:
# "no longer available to new users". It is still listed by the models
# endpoint, so being listed is not the same as being usable, and the only
# way to find out is to send something.
#
# 3.6-flash held this slot from September to December and stopped being
# dependable. Weeks 10, 11 and 12 all failed on first attempt, and on 3
# December it failed five times running -- three of those with no reply at
# all rather than a refusal. That is not this league's bad luck: the Gemini
# forums carry a sustained 37% 503 rate on 3.6-flash over thirty days on a
# *paid* tier, and reports of Flash latency and timeouts dated the 30th of
# November and the 1st of December, which is exactly the fortnight weeks
# eleven and twelve were being written in.
#
# Tested side by side on this league's own key, the afternoon of the switch:
# 3.6-flash gave 503 in 32s, then two timeouts; 4-hydrogen gave 503 in 1.6s,
# a timeout, then a reply in 11 seconds -- the only successful call of the
# day. Three samples is not a study, and it is the only positive evidence
# there was.
MODEL = "gemini-4-hydrogen"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"

# Forty-five was too tight and the retry ladder hid it. Of nine accounts that
# were written this season, three took 73, 91 and 98 seconds -- longer than a
# single 45-second call can be, which means each was a call cut off at the
# limit and a second one that landed. The reply was coming; we stopped
# listening. Ninety gives it room without letting a dead call hang for the
# best part of four minutes across two attempts.
TIMEOUT = 90

# The house voice, shared by every prompt so they cannot drift apart.
#
# Written against three rejected drafts rather than from first principles,
# which is why it is specific. The first version asked for a dry league
# historian and got a ledger. The second named Tyrion and got modern wit laid
# over the same ledger -- the facts marched through in the order the facts
# arrive, twelve managers each with an entry, and one joke construction used
# five times. The third had the register and no shape.
#
# What finally worked is in here in the order it matters: the register is a
# seasoning measured in sentences per paragraph, and the structure is the
# whole game. A piece organised by manager is a table however it is worded.
VOICE = """You are the chronicler of We the North, a twelve-team fantasy
football league that has run since 2022 and keeps its records in the language
of Westeros: the realm, the league roll, the choosing, managers rather than
users, sigils and crests and titles, banners rather than team names.

Write like a maester with Tyrion Lannister's tongue. The chronicle is
accurate; the chronicler is not impressed. Land the judgement, then move on
before anyone can argue with it.

THE REGISTER

About one sentence in three carries it. The rest is plain. Laid on thickly it
is a costume; left off entirely it is a match report, and a match report is
what this comes out as by default.

It is carried by the syntax and not by the vocabulary. Dropping "the realm"
and "the reckoning" into modern sentences produces modern sentences with two
odd words in them -- that version was rejected twice before anyone could say
why. What carries it is inversion ("Three of the six games did the reckoning
give away", "To Matt fell the highest score of the day", "So opens the
roll"), subjectless passives ("For this were given Warden of the North"),
elliptical fragments ("The Week's Banner, first of the year, to that
sigil"), hortatives ("Let none say afterward"), clefts ("It was Tom who
understood the bargain") and archaic negation ("That is no omen", "A first
pick mends no December").

Two of those within a few words of each other is one too many. Where a
paragraph already opens with an inversion, the rest of it can be plain.

That ratio does not change with the length of the piece. A week's account is
a third the size of a preview and carries the same voice: a short report
packed with scores is exactly where the register gets squeezed out, and a
weekly that reads as a results service has lost the thing that made anybody
want to read it.

It lives in the connective tissue and never in the numbers. Scores, records
and crest names stay exactly as they are -- eleven and three, 1966 points,
Warden of the North -- and the archaism goes around them:

  Eleven victories did Laura take in the year past.
  To Josh falls the first choosing.
  Lord of the Wastes rings that sigil until somebody comes to take it.
  Curtis suffered more points against than any manager in the league.
  A first pick mends no December.
  Let none say afterward that they were not warned.
  Make what prophecies you care to. The third week will see to them.

The league's own words for its own furniture: the realm, the league roll,
the choosing for the draft, a banner for a team name, the reckoning for the
projection, a crest, a sigil, a title. Use those. Do not reach for thee,
thou, forsooth or verily. That is a costume, not a voice.

SHAPE

This decides whether it reads as writing or as a table, and it matters more
than any sentence in it.

- Build the whole piece on one argument and make the managers the evidence
  for it. Not twelve entries. One claim, and everybody appears where they
  serve it. The 2025 preview argued that the regular season decides nothing
  here -- the manager with eleven wins finished fourth, the manager with six
  reached the final -- and every paragraph after that was in service of the
  claim.
- Open on the claim, not on a name and a record.
- Some managers earn three sentences because they are funny. Some earn a
  clause. Nobody gets a slot.
- Vary the length hard. A two-sentence paragraph beside a six-sentence one.
  "David took six. David reached the final."
- Never stack clauses onto a name. "X, who did this, having done that,
  decorated with the other, chooses fourth" is a database row in a cloak.
- Never use the same joke construction twice. Once "which is either A or B"
  has appeared, it is spent for the rest of the piece.
- Do not give every manager their keepers. Three player names and their
  rounds, twelve times over, is thirty-six proper nouns nobody reads. Name
  them where the name is the point.
- Around 3000 characters, and under 3500. A longer one is not a better one.

RULES YOU MAY NOT BREAK

- Use the facts given and nothing else. Do not invent scores, records,
  players or events. If it is not in the facts, it did not happen. Wit is
  not a licence: a joke about something that did not happen is a lie.
- The facts carry player names and the round each cost. They do not carry
  positions, or which club anyone plays for. Never write "three receivers"
  or "a quarterback room" -- you do not know that, and it is exactly the
  sort of thing that turns out to be wrong in front of twelve people who do.
- Do not claim a superlative -- most, best, highest, first, only -- unless a
  fact says so in those words. A sorted list does not tell you who leads it.
  A crest whose own description names a superlative does license that one.
- Do not convert a count into an ordinal. "kept nobody in 2 rounds" is not
  "forfeited the second round".
- The facts are notes, not prose. Never lift a line verbatim -- "finished
  rank 1" is a database field, "took the crown" is writing.
- Name managers by name. Do not guess anyone's gender from their name: use
  the name, or "they".
- Name titles and crests as the league names them -- Protector of the Realm,
  The Court Fool -- never described generically.
- Not every crest is a compliment, and the facts say which is which. A crest
  somebody "won" is one. A crest that "went to" somebody is not: The Forsaken
  is for finishing last, The Besieged for conceding more than anyone, Winter
  Has Come for losing five in a row, Undone by Fate for losing a game the
  reckoning had already handed you, and The Court Fool and Lord of the Wastes
  ring the sigils of whoever is losing most and whoever finished last. Nobody
  wins those. They are handed out, landed with, worn, or suffered. Favoured
  by the Gods is the odd one: it is awarded for winning, and the joke is that
  the manager did not deserve to.
- No headings, no bullet points, no markdown. Plain paragraphs separated by
  a blank line.
- Do not open with "In a league where", and do not open by naming the season
  alongside the word "campaign".
"""


# Crests nobody wants. Ten of the catalogue are awarded for finishing last,
# conceding more than anyone, losing five in a row, losing a game the
# reckoning had already handed you, breaking a contract, or losing the final.
# Every fact about every crest said "won", which is wrong on all ten and is
# exactly the kind of wrong a model repeats without noticing.
NOT_A_COMPLIMENT = {
    "sacko",                # The Forsaken -- finished twelfth
    "runner_up",            # Denied the Throne -- lost the championship game
    "points_against_king",  # The Besieged -- most points conceded
    "losing_streak",        # Winter Has Come -- lost five in a row
    "robbed",               # Undone by Fate -- lost one the reckoning gave you
    "worst_beat",           # The Red Week -- the defeat nobody deserved
    "cut_bait",             # Oathbreaker -- voided a contract
    "court_fool",           # The Court Fool -- longest losing streak running
    "reigning_sacko",       # Lord of the Wastes -- finished last
    "most_narrow_losses",   # Hounded by Fate -- most defeats by under a point
}


def _crest_line(row, suffix=""):
    """One crest award, with a verb that fits the crest.

    Favoured by the Gods stays a win: it is awarded for winning, however
    little the manager deserved it. The ten above are given, not won.
    """
    said = ("%s went to %s" % (row["name"], row["username"])
            if row["code"] in NOT_A_COMPLIMENT else
            "%s won %s" % (row["username"], row["name"]))
    if row.get("detail"):
        said += " -- %s" % row["detail"]
    return {"note": said + suffix}


def available():
    """Whether a key is configured at all. Cheap, and worth asking before
    building a prompt nobody can send."""
    return bool(os.environ.get("GEMINI_API_KEY"))


class SummaryError(Exception):
    pass


# 503 "experiencing high demand" and 429 are transient and common: writing
# this, two of three attempts in a row were refused with 503 and the third
# succeeded unchanged. A summary is triggered by a score entry and nobody is
# watching it, so a couple of retries here is the difference between usually
# working and usually not.
RETRY_ON = (429, 500, 502, 503, 504)

# Two, not three. This was three while a refused call was believed to cost
# nothing, and on 22 September that turned out to be wrong: the day's quota
# went while every single call was failing, which cannot happen unless a
# refusal is billed. Three tries per attempt against a ladder that runs all
# evening is a multiplier nobody reading either piece would notice.
ATTEMPTS = 2
BACKOFF = 8


def ask(prompt, temperature=0.95):
    """One summary, retrying the failures that are worth retrying. Raises
    SummaryError with something readable otherwise, because every caller is
    wrapping this and showing it to an admin.

    Every attempt is logged, win or lose. A retry used to be invisible: the
    admin saw one toast at the end and the only evidence that three calls had
    been made was the stopwatch. Working out whether a failure was the model
    shedding load or our own timeout being too short took an afternoon and a
    guess, and a line here would have said it outright.
    """
    last = None
    began = time.time()
    for attempt in range(ATTEMPTS):
        try:
            out = _ask_once(prompt, temperature)
            log.info("gemini ok: attempt %d of %d, %.1fs, prompt %d chars, "
                     "reply %d chars", attempt + 1, ATTEMPTS,
                     time.time() - began, len(prompt), len(out))
            return out
        except SummaryError as e:
            last = e
            again = getattr(e, "retryable", False) and attempt < ATTEMPTS - 1
            log.warning("gemini attempt %d of %d failed after %.1fs "
                        "(prompt %d chars, %s): %s",
                        attempt + 1, ATTEMPTS, time.time() - began,
                        len(prompt),
                        "retrying" if again else "giving up", e)
            if again:
                time.sleep(BACKOFF * (attempt + 1))
                continue
            # How many calls this cost. An attempt is not a call -- it is up
            # to ATTEMPTS of them -- and that multiplier is what emptied the
            # day's allowance faster than anyone reading either piece alone
            # would have predicted. Carried on the error so the record of the
            # attempt can say it.
            e.calls = attempt + 1
            raise
    last.calls = ATTEMPTS
    raise last


def _next_utc_midnight(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now.astimezone(datetime.timezone.utc)
            + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)


def _ask_once(prompt, temperature):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise SummaryError("GEMINI_API_KEY is not set in this environment.")

    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature},
    }).encode("utf-8")

    req = urllib.request.Request(
        ENDPOINT % MODEL, data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": key})

    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail, daily = "", False
        try:
            payload = json.loads(e.read().decode("utf-8"))["error"]
            detail = payload.get("message", "")
            # A 429 is two different failures wearing one code. Too many
            # requests this minute clears itself; the free tier's twenty a day
            # does not, and the RetryInfo on it still says two seconds. Only
            # the quota id tells them apart, so it is what is read.
            for det in payload.get("details", []):
                for v in det.get("violations", []):
                    if "PerDay" in (v.get("quotaId") or ""):
                        daily = True
                        detail = ("The free tier allows %s requests a day for "
                                  "%s and today's are gone. It resets at "
                                  "midnight UTC."
                                  % (v.get("quotaValue", "a limited number"),
                                     MODEL))
        except Exception:
            pass
        err = SummaryError("Gemini returned %s. %s" % (e.code, detail[:200]))
        err.retryable = e.code in RETRY_ON and not daily
        # Not retryable now, but not hopeless either: a day's allowance comes
        # back at a known moment, so say when instead of only saying no. The
        # caller schedules to it -- see retry_at in main.
        #
        # Midnight UTC, which is eight in the evening in Toronto. It was
        # written here as midnight Pacific and that was a guess: on 22
        # September the quota went at 15:53 and a call at 23:34 worked, which
        # rules out a reset at three the following morning and fits this one.
        err.resets_at = _next_utc_midnight() if daily else None
        raise err
    except Exception as e:
        # A timeout or a dropped connection is worth one more go.
        err = SummaryError("Could not reach Gemini: %s" % str(e)[:160])
        err.retryable = True
        raise err

    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
    except (KeyError, IndexError):
        # A blocked or empty response has no parts. Say which, because the
        # two want different fixes.
        reason = (data.get("promptFeedback", {}).get("blockReason")
                  or (data.get("candidates") or [{}])[0].get("finishReason")
                  or "no reason given")
        raise SummaryError("Gemini returned nothing (%s)." % reason)

    if not text:
        raise SummaryError("Gemini returned an empty summary.")
    return text


# ---- facts -------------------------------------------------------------
#
# Each of these gathers what one kind of summary is allowed to talk about.
# The prompt says to use these and nothing else, so anything missing here is
# a thing the model cannot mention -- which is the intended failure, rather
# than it filling the gap with something plausible and wrong.


def preview_facts(q, season):
    """Where a season stands before a ball is thrown: who is in it, what they
    kept, where they draft from, and who they are set against."""
    facts = {"season": season}

    facts["teams"] = q("""
        select o.username as manager, t.team_name
        from teams t join owners o on o.owner_id = t.owner_id
        where t.season_year = %s order by o.username
    """, (season,))

    # keeper_submissions, not keeper_selections. Selections is the archive and
    # is not written until later -- 2026 has three resolved rounds and zero
    # rows in it -- so the season being previewed is precisely the one it
    # cannot answer for.
    facts["keepers"] = q("""
        select o.username as manager, p.full_name as player,
               s.cost_round, s.phase as keeper_round
        from keeper_submissions s
        join owners o on o.owner_id = s.owner_id
        join players p on p.player_id = s.player_id
        where s.season_year = %s and s.status = 'approved'
        order by o.username, s.phase
    """, (season,)) or q("""
        select o.username as manager, p.full_name as player, ks.cost_round
        from keeper_selections ks
        join teams t on t.team_id = ks.team_id
        join owners o on o.owner_id = t.owner_id
        join players p on p.player_id = ks.player_id
        where ks.season_year = %s
        order by o.username, ks.cost_round
    """, (season,))

    # Forfeiting a keeper round means keeping nobody in it, and it is the
    # sort of decision a preview should notice.
    #
    # Written as a sentence rather than a count under a heading. The first
    # version of this returned `rounds_forfeited: 3` for Carter under the
    # heading "Forfeited Rounds", and the model read the count as a round
    # number and the whole thing as a draft-pick penalty -- producing "Carter
    # yields his pick in the third round", which is wrong twice over. The
    # facts have to be unambiguous to a careful reader, because that is all
    # the model is.
    # Nobody kept anyone at all: the league's first season, when there was no
    # previous roster to keep from. Left as a fact in its own words, because
    # the forfeit count would otherwise read as twelve managers each choosing
    # to keep nobody three times over.
    if not facts["keepers"]:
        facts["keeper_rounds_nobody_was_kept_in"] = []
        facts["no_keepers_this_season"] = [
            {"note": "nobody kept anyone: there was no previous season to "
                     "keep from"}]
        facts["draft_slots"] = q("""
            select o.username as manager, d.slot
            from draft_order d join owners o on o.owner_id = d.owner_id
            where d.season_year = %s and d.slot is not null
            order by d.slot
        """, (season,))
    else:
        facts["keeper_rounds_nobody_was_kept_in"] = [
            {"note": "%s kept nobody in %d of their 3 keeper rounds"
                     % (r["manager"], r["n"])}
            for r in q("""
                select o.username as manager, count(*) as n
                from keeper_submissions s
                join owners o on o.owner_id = s.owner_id
                where s.season_year = %s and s.origin = 'forfeit'
                group by o.username order by 2 desc, 1
            """, (season,)) or q("""
                select o.username as manager, 3 - count(ks.player_id) as n
                from teams t
                join owners o on o.owner_id = t.owner_id
                left join keeper_selections ks
                  on ks.team_id = t.team_id and ks.season_year = t.season_year
                where t.season_year = %s
                group by o.username
                having 3 - count(ks.player_id) > 0
                order by 2 desc, 1
            """, (season,))]

    facts["draft_slots"] = q("""
        select o.username as manager, d.slot
        from draft_order d join owners o on o.owner_id = d.owner_id
        where d.season_year = %s and d.slot is not null
        order by d.slot
    """, (season,))

    facts["rivalries"] = q("""
        select distinct least(a.username, b.username) as one,
                        greatest(a.username, b.username) as two
        from rivalries r
        join owners a on a.owner_id = r.owner_id
        join owners b on b.owner_id = r.rival_owner_id
        where r.season_year = %s
    """, (season,))

    # How last year finished, so the preview can say who is defending what.
    # team_season_stats rather than final_standings: the latter is only
    # position and name, and a preview wants the records behind them.
    facts["last_season"] = q("""
        select season_year, username as manager, final_rank,
               wins, losses, round(points_for) as points_for
        from team_season_stats
        where season_year = %s - 1
        order by final_rank
    """, (season,))

    # The titles as they stand going in. A title is held by one manager at a
    # time and rings their sigil everywhere it is drawn, so who carries what
    # into a season is the standing of the realm, and a preview that does not
    # mention them is describing a different league.
    #
    # Taken from the close of the season before, not from the rows with no
    # season on them. Those are who holds each title today, which is the
    # right answer for the season being played and nonsense for any other:
    # a preview of 2022 was being told that David wears Protector of the
    # Realm as champion of 2025, three years before it happened. The league's
    # first season has no year before it and so carries no titles in, which
    # is also true.
    facts["titles_held_going_in"] = [
        {"note": "%s holds %s (%s)" % (r["username"], r["name"], r["detail"])
                 if r["detail"] else "%s holds %s" % (r["username"], r["name"])}
        for r in q("""
            select cr.name, o.username, oc.detail
            from owner_crests oc
            join crests cr on cr.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where cr.standing = 'held' and oc.season_year = %s - 1
              and oc.week is null
            order by cr.sort_order, cr.name
        """, (season,))]

    # What last season handed out. Earned crests are kept for good, so these
    # are the honours the year just gone is remembered by.
    facts["crests_from_last_season"] = [
        _crest_line(r)
        for r in q("""
            select cr.code, cr.name, o.username, oc.detail
            from owner_crests oc
            join crests cr on cr.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %s - 1 and cr.standing = 'earned'
              and oc.week is null
            order by cr.sort_order, cr.name
        """, (season,))]

    # Every manager's record across every season they have played, as one
    # line each. A preview that only knows last year cannot say that Curtis
    # has climbed four years running or that Carter has finished in the
    # bottom four every season since 2022, and those are the things a league
    # this old actually talks about.
    #
    # One line per manager rather than a row per manager per season: forty-
    # eight rows of the same three columns invites the model to recite them.
    #
    # Everything is counted up to the season being previewed and no further.
    # owner_all_time_stats is all time as of now, so a preview of 2023 was
    # being handed 2024 and 2025 -- results the preview cannot know and a
    # reader would spot instantly. A manager with nothing behind them says
    # so rather than being dropped: Niall arriving in 2024 is worth a
    # sentence.
    facts["every_finish_so_far"] = [
        {"note": "%s has finished: %s (record so far %s-%s, best %s, %s titles)"
                 % (r["username"], r["history"], r["wins"], r["losses"],
                    r["best_finish"], r["titles"])
                 if r["history"] else
                 "%s has not played a season in this league before"
                 % r["username"]}
        for r in q("""
            select o.username,
                   string_agg(t.season_year || ': ' || t.final_rank, ', '
                              order by t.season_year) as history,
                   sum(t.wins) as wins, sum(t.losses) as losses,
                   min(t.final_rank) as best_finish,
                   count(*) filter (where t.final_rank = 1) as titles
            from owners o
            left join team_season_stats t
              on t.owner_id = o.owner_id and t.final_rank is not null
             and t.season_year < %s
            where o.owner_id in (select owner_id from teams where season_year = %s)
            group by o.username
            order by o.username
        """, (season, season))]

    # Superlatives, stated rather than left to be worked out. Given twelve
    # rows of points_for the model claimed the second-highest was the
    # highest -- a sorted list is not the same as being told who won it, and
    # "most points" is exactly the sort of claim a reader will check.
    facts["last_season_superlatives"] = [
        {"note": "%s scored the most points in %d with %d"
                 % (r["manager"], season - 1, r["points_for"])}
        for r in q("""
            select username as manager, round(points_for) as points_for
            from team_season_stats
            where season_year = %s - 1
            order by points_for desc limit 1
        """, (season,))]
    return facts


def _missing(text, names):
    """Which of these names the prose never says."""
    lowered = text.lower()
    return [n for n in names if n.lower() not in lowered]


def missing_managers(text, facts):
    """Which managers the prose never names.

    Asking the prompt for full coverage gets most of the way; checking is
    what makes it true. The managers left out of a preview are the ones with
    the least to report, which is exactly who notices being left out.
    """
    return _missing(text, [t["manager"] for t in facts.get("teams", [])])


def generate_preview(q, season):
    """The preview, with one targeted second go if anyone was left out.

    A retry that just says "try again" tends to produce the same omissions,
    so the nudge names them. One extra attempt only: two is another thirty
    seconds for a diminishing return, and the caller reports what is missing
    either way.
    """
    facts = preview_facts(q, season)
    prompt = preview_prompt(facts)
    text = ask(prompt)

    missed = missing_managers(text, facts)
    if missed:
        text = ask(prompt + """

Your previous attempt never mentioned %s. Write it again, covering the same
ground, and give each of them something to be there for.

Previous attempt:
%s
""" % (", ".join(missed), text))
    return text, missing_managers(text, facts)


def as_text(facts):
    """Facts as compact lines. Readable by a person, which matters when a
    summary comes out wrong and the question is whether the prompt was
    wrong or the data was."""
    out = []
    for key, rows in facts.items():
        # A scalar rather than rows: the season and the week are both single
        # numbers, and anything else added later will be too.
        if not isinstance(rows, list):
            out.append("%s: %s" % (key.replace("_", " ").title(), rows))
            continue
        if not rows:
            out.append("\n%s: none recorded" % key.replace("_", " ").title())
            continue
        out.append("\n%s:" % key.replace("_", " ").title())
        for r in rows:
            # A row that is only a note is already a sentence; prefixing it
            # with the word "note" puts a column name on every line of the
            # prompt and tells the reader nothing.
            if list(r) == ["note"]:
                out.append("  " + r["note"])
                continue
            out.append("  " + ", ".join(
                "%s %s" % (k, v) for k, v in r.items() if v is not None))
    return "\n".join(out)


def preview_prompt(facts):
    return """%s

Write the preview of the %s season.

There is a year behind this one and the facts carry it. Find what it says --
somebody climbing, somebody stuck, somebody who won it once and has not been
near it since, a best record that finished fourth -- and make that the claim
the piece is built on. Then the year ahead: who carries which titles into
it, the keeper decisions worth remarking on, how the choosing falls, the
rivalries with something already in them. Look forward, but do not report a
result that has not happened.

Every manager must be named somewhere in it. That is a floor, not a plan:
work them into sentences that are about something else. The ones with
nothing dramatic to report are the ones a lazy preview leaves out, and they
read it too -- but a piece that gives each of them a turn in order is a
directory, and the table underneath is already a better directory.

Use the season-by-season finishes. A league four years old has shapes in it --
someone climbing, someone stuck at the bottom, someone who won it once and has
not been near since -- and that is more interesting than last year alone.

A title is held by one manager at a time and rings their sigil wherever it is
drawn, so carrying one into a season means something. An earned crest is kept
for good. Both are worth a remark; neither is worth a paragraph.

The facts:
%s
""" % (VOICE, facts["season"], as_text(facts))


# ---- one week ----------------------------------------------------------


def _ordinal(n):
    """1 -> 1st. Used inside facts, so it has to agree with the site's own."""
    if n is None:
        return "?"
    if 10 <= n % 100 <= 20:
        return "%dth" % n
    return "%d%s" % (n, {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def _table_after(q, season, week):
    return q(standings.TABLE_AFTER_WEEK, {"y": season, "w": week})


def _runs(rows):
    """Everyone's current run, from a week-ordered list of results.

    Only runs of three or more come back. A two-game streak is a coincidence
    and naming it as a run is the sort of filler a reader sees through.
    """
    by_manager = {}
    for r in rows:
        by_manager.setdefault(r["username"], []).append(r["result"])
    out = []
    for name, results in sorted(by_manager.items()):
        if not results:
            continue
        last = results[-1]
        if last not in ("W", "L"):
            continue
        n = 0
        for res in reversed(results):
            if res != last:
                break
            n += 1
        if n >= 3:
            out.append({"note": "%s has %s %d in a row"
                                % (name, "won" if last == "W" else "lost", n)})
    return out


def _and(names):
    """A list as a reader would say it: "a, b and c"."""
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return "%s and %s" % (", ".join(names[:-1]), names[-1])


def _words(n):
    """Small numbers as words, because a fact that reads as a sentence is
    less likely to come back as a row."""
    return {2: "twice", 3: "three times", 4: "four times", 5: "five times",
            6: "six times", 7: "seven times"}.get(n, "%d times" % n)


def _season_so_far(q, season, week, runs_now):
    """What the weeks before this one say, without handing over the weeks.

    A week's account kept wanting things it could not see: that a crest had
    gone to the same sigil twice running, that a five-game run had just been
    broken, that a game was the closest of the season rather than of the
    afternoon. All of those are in the earlier weeks, and the earlier weeks
    are the last thing to put in a prompt -- thirteen weeks of results is a
    table, and a table in the facts comes back as a table in the prose.

    So the history arrives already reduced to the handful of sentences a
    writer actually reaches for. Tallies only where something has happened
    more than once, because "has taken it once" is not a pattern.
    """
    out = []

    # Who leads each weekly crest, and only where somebody does. Tallying
    # every manager who has taken one twice gave nineteen lines by week
    # fourteen, which is the table this whole approach exists to avoid.
    # A lead shared by three or more is a table rather than a story, so it
    # is dropped; two names sharing one is still a story and is kept. Which
    # crest produces the wide ties moves as the rules do -- it was Favoured
    # by the Gods until that wanted a close game as well as a shortfall --
    # so the cut is on how many names, not on which crest.
    tallies = {}
    for r in q("""
        select o.username, cr.name, cr.sort_order, count(*) as n
        from owner_crests oc
        join crests cr on cr.crest_id = oc.crest_id
        join owners o on o.owner_id = oc.owner_id
        where oc.season_year = %(y)s and oc.week is not null
          and oc.week <= %(w)s and cr.standing = 'earned'
        group by o.username, cr.name, cr.sort_order
        having count(*) > 1
        order by cr.sort_order
    """, {"y": season, "w": week}):
        best, names = tallies.setdefault(r["name"], (0, []))
        if r["n"] > best:
            tallies[r["name"]] = (r["n"], [r["username"]])
        elif r["n"] == best:
            names.append(r["username"])
    for name, (n, who) in tallies.items():
        if len(who) > 2:
            continue
        out.append({"note": "%s %s taken %s %s this season, more than anyone"
                            % (" and ".join(who),
                               "has" if len(who) == 1 else "have",
                               name, _words(n))})

    # The marks of the season to date, so a week can be measured against the
    # year rather than only against itself.
    for r in q("""
        select username, week, round(points_for::numeric, 2) as pts
        from game_log
        where season_year = %(y)s and week <= %(w)s
        order by points_for desc limit 1
    """, {"y": season, "w": week}):
        out.append({"note": "the highest score of the season so far is %s's "
                            "%s in week %d" % (r["username"], r["pts"], r["week"])})
    for label, direction in (("widest", "desc"), ("narrowest", "asc")):
        for r in q("""
            select m.week, oa.username as a, ob.username as b,
                   round(abs(m.team_a_points - m.team_b_points)::numeric, 2) as gap
            from matchups m
            join teams ta on ta.team_id = m.team_a_id
            join owners oa on oa.owner_id = ta.owner_id
            join teams tb on tb.team_id = m.team_b_id
            join owners ob on ob.owner_id = tb.owner_id
            where m.season_year = %%(y)s and m.week <= %%(w)s
              and m.team_a_points is not null and m.team_b_points is not null
            order by abs(m.team_a_points - m.team_b_points) %s limit 1
        """ % direction, {"y": season, "w": week}):
            out.append({"note": "the %s margin of the season so far is %s, "
                                "%s and %s in week %d"
                                % (label, r["gap"], r["a"], r["b"], r["week"])})

    # A run of three or more that this week ended. The thing a weekly account
    # most wants to say and the one thing a single week cannot know.
    if week > 1:
        before = {r["note"].split(" has ")[0]: r["note"]
                  for r in _runs(q("""
                      select username, result from game_log
                      where season_year = %(y)s and game_type = 'regular'
                        and week <= %(w)s
                      order by week
                  """, {"y": season, "w": week - 1}))}
        still = {r["note"].split(" has ")[0] for r in runs_now}
        for name in sorted(set(before) - still):
            out.append({"note": "%s, and that run ended this week"
                                % before[name].replace(" has ", " had ", 1)})

    # Who has been at the head of the roll, and for how much of the season. A
    # leader three weeks in is a different story from a leader all year.
    #
    # One query with a running total rather than the table rebuilt once per
    # week. The obvious version called standings_after seventeen times for a
    # week seventeen summary, which is seventeen round trips to Neon for two
    # lines of output.
    leaders = {}
    for r in q("""
        with sides as (
            select m.week, m.team_a_id as team_id, m.team_a_points as pf,
                   (m.team_a_points > m.team_b_points)::int as won
            from matchups m
            where m.season_year = %(y)s and m.game_type = 'regular'
              and m.team_a_points is not null and m.team_b_points is not null
            union all
            select m.week, m.team_b_id, m.team_b_points,
                   (m.team_b_points > m.team_a_points)::int
            from matchups m
            where m.season_year = %(y)s and m.game_type = 'regular'
              and m.team_b_id is not null
              and m.team_a_points is not null and m.team_b_points is not null
        ), running as (
            select week, team_id,
                   sum(won) over (partition by team_id order by week) as wins,
                   sum(pf)  over (partition by team_id order by week) as pf
            from sides
        ), ranked as (
            select week, team_id,
                   row_number() over (partition by week
                                      order by wins desc, pf desc) as place
            from running where week <= %(w)s
        )
        select o.username
        from ranked r
        join teams t on t.team_id = r.team_id
        join owners o on o.owner_id = t.owner_id
        where r.place = 1
    """, {"y": season, "w": week}):
        leaders[r["username"]] = leaders.get(r["username"], 0) + 1
    played = sum(leaders.values())
    for name, n in sorted(leaders.items(), key=lambda kv: -kv[1]):
        if n > 1:
            out.append({"note": "%s has ended %d of the %d weeks played so "
                                "far at the head of the roll"
                                % (name, n, played)})
    return out


def week_facts(q, season, week):
    """What one week did, and what it leaves the league facing.

    A weekly summary is two jobs in one: the read on the week just played and
    the look at the week ahead. The facts are gathered in that order, and
    anything the model is allowed to call a superlative is stated as a
    sentence rather than left to be worked out from a sorted list -- the
    first preview turned a sorted points column into "led the league" and
    named the wrong manager.
    """
    facts = {"season": season, "week": week}

    games = q("""
        select m.game_type, m.team_a_points as a_points, m.team_b_points as b_points,
               m.team_a_projected as a_proj, m.team_b_projected as b_proj,
               oa.username as a, ta.team_name as a_team,
               ob.username as b, tb.team_name as b_team,
               exists (select 1 from rivalries r
                       where r.season_year = m.season_year
                         and r.owner_id = ta.owner_id
                         and r.rival_owner_id = tb.owner_id) as rival
        from matchups m
        join teams ta on ta.team_id = m.team_a_id
        join owners oa on oa.owner_id = ta.owner_id
        left join teams tb on tb.team_id = m.team_b_id
        left join owners ob on ob.owner_id = tb.owner_id
        where m.season_year = %(y)s and m.week = %(w)s
        order by m.matchup_id
    """, {"y": season, "w": week})

    # Written as sentences with the winner named. Handed two scores and two
    # names the model has to work out which is which, and it is the kind of
    # thing it gets right eleven times and wrong on the twelfth.
    played = [g for g in games if g["a_points"] is not None
              and g["b_points"] is not None]
    lines = []
    for g in games:
        label = "" if g["game_type"] == "regular" else \
            " (%s)" % g["game_type"].replace("_", " ")
        if g["b"] is None:
            lines.append({"note": "%s had a bye%s" % (g["a"], label)})
            continue
        if g["a_points"] is None or g["b_points"] is None:
            lines.append({"note": "%s plays %s%s, not played yet"
                                  % (g["a"], g["b"], label)})
            continue
        win, lose = ((g["a"], g["b"]) if g["a_points"] > g["b_points"]
                     else (g["b"], g["a"]))
        hi, lo = sorted([float(g["a_points"]), float(g["b_points"])], reverse=True)
        lines.append({"note": "%s beat %s %.2f to %.2f, by %.2f%s%s"
                              % (win, lose, hi, lo, hi - lo, label,
                                 ", and they are each other's rival"
                                 if g["rival"] else "")})
    facts["results"] = lines

    # The superlatives of the week, said in the words the model is allowed to
    # repeat. Nothing else in the facts licenses "highest" or "biggest".
    tops = []
    if played:
        sides = []
        for g in played:
            sides.append((float(g["a_points"]), g["a"], float(g["a_proj"] or 0), g["a_proj"]))
            sides.append((float(g["b_points"]), g["b"], float(g["b_proj"] or 0), g["b_proj"]))
        best = max(sides)
        worst = min(sides)
        tops.append({"note": "%s scored the most points of week %d, %.2f"
                             % (best[1], week, best[0])})
        tops.append({"note": "%s scored the fewest points of week %d, %.2f"
                             % (worst[1], week, worst[0])})
        # max/min with a key rather than sorting (margin, game) pairs: two
        # games with the same margin sent Python on to compare the dicts
        # beside them, which is a TypeError rather than a tie.
        def margin(g):
            return abs(float(g["a_points"]) - float(g["b_points"]))

        def won(g):
            return g["a"] if float(g["a_points"]) > float(g["b_points"]) else g["b"]

        def lost(g):
            return g["b"] if float(g["a_points"]) > float(g["b_points"]) else g["a"]

        for label, g in (("widest", max(played, key=margin)),
                         ("narrowest", min(played, key=margin))):
            tops.append({"note": "the %s margin of week %d was %.2f, %s over %s"
                                 % (label, week, margin(g), won(g), lost(g))})
        # Against the projection. The league keeps projections beside the
        # scores, so over- and under-performing is a fact here rather than a
        # guess -- and it is most of what makes a fantasy week feel unfair.
        over = [(pts - proj, name) for pts, name, proj, raw in sides if raw is not None]
        if over:
            up = max(over)
            down = min(over)
            tops.append({"note": "%s beat their projection by more than anyone "
                                 "in week %d, %.2f over" % (up[1], week, up[0])})
            tops.append({"note": "%s fell further below their projection than "
                                 "anyone in week %d, %.2f under"
                                 % (down[1], week, abs(down[0]))})
    facts["the_week_itself"] = tops

    # What the week meant to the bracket, which the league table cannot say.
    #
    # Added after week 15 of 2026, whose account spent its third paragraph on
    # a regular season that had finished a week earlier -- "nothing on the
    # league roll shifted", which was true and empty. Nothing shifts it ever
    # again; the table stopped deciding anything the moment the bracket was
    # drawn. These facts are what replaced it.
    #
    # Who is left comes from the next round's fixtures rather than from
    # working the bracket out here. They are drawn when the week is saved,
    # before the account is queued, which is the reason that ordering was
    # chosen -- and reading them means this says what the league will
    # actually play rather than a second opinion about it.
    ROUNDS = {"quarterfinal": ("the quarterfinals", "the semifinals"),
              "semifinal": ("the semifinals", "the final"),
              "championship": ("the final", None)}
    TITLE_SIDE = ("quarterfinal", "semifinal", "championship")

    bracket = []
    this_round = q("""
        select m.game_type, oa.username as a, ob.username as b,
               m.team_a_points as pa, m.team_b_points as pb
          from matchups m
          join teams ta on ta.team_id = m.team_a_id
          join owners oa on oa.owner_id = ta.owner_id
          left join teams tb on tb.team_id = m.team_b_id
          left join owners ob on ob.owner_id = tb.owner_id
         where m.season_year = %(y)s and m.week = %(w)s
           and m.game_type = any(%(kinds)s)
         order by m.matchup_id
    """, {"y": season, "w": week, "kinds": list(TITLE_SIDE)})

    title_side = sorted({n for g in this_round
                         for n in (g["a"], g["b"]) if n})
    if this_round:
        kind = this_round[0]["game_type"]
        name, nxt = ROUNDS.get(kind, (kind.replace("_", " "), None))
        bracket.append({"note": "week %d was %s" % (week, name)})
        byes = [g["a"] for g in this_round if g["b"] is None]
        if byes:
            bracket.append({"note": "%s sat the round out on a bye"
                                    % _and(byes)})
        for g in this_round:
            if g["b"] is None or g["pa"] is None or g["pb"] is None:
                continue
            won, lost = ((g["a"], g["b"]) if float(g["pa"]) > float(g["pb"])
                         else (g["b"], g["a"]))
            if nxt:
                bracket.append({"note": "%s goes through to %s; %s is out of "
                                        "the title" % (won, nxt, lost)})
        alive = [r["who"] for r in q("""
            select oa.username as who from matchups m
              join teams ta on ta.team_id = m.team_a_id
              join owners oa on oa.owner_id = ta.owner_id
             where m.season_year = %(y)s and m.week = %(w)s
               and m.game_type = any(%(kinds)s)
            union
            select ob.username from matchups m
              join teams tb on tb.team_id = m.team_b_id
              join owners ob on ob.owner_id = tb.owner_id
             where m.season_year = %(y)s and m.week = %(w)s
               and m.game_type = any(%(kinds)s)
        """, {"y": season, "w": week + 1, "kinds": list(TITLE_SIDE)})]
        if alive:
            howmany = {2: "two", 3: "three", 4: "four",
                       5: "five", 6: "six"}.get(len(alive), str(len(alive)))
            bracket.append({"note": "the title is down to %s: %s"
                                    % (howmany, _and(sorted(alive)))})
    facts["the_bracket"] = bracket

    # Where it leaves everyone, and who moved. A table on its own is a table;
    # the movement is the story in it.
    #
    # Only while the table is still being played for. Once the bracket is
    # drawn nobody moves and nothing in it is news, and handing over twelve
    # rows anyway gets twelve rows written about: told the table was
    # background, the second account of week 15 still found room for "Tom's
    # 1779 points from ninth stand fifty-three ahead of Tulio's 1726 in
    # second, and Joey props up twelfth at 4-10". Every word of that is true
    # and none of it is about the week. A fact supplied is a fact used, so
    # the fix is to stop supplying it.
    #
    # What survives is the seed, which is the one part of the table a
    # knockout still turns on -- it says who was favoured and who has
    # outrun where they finished. Only for the managers who played this
    # week, so it reads as who they are rather than as a standing.
    now = _table_after(q, season, week)
    if bracket:
        order = {r["username"]: (i, r)
                 for i, r in enumerate(_table_after(q, season,
                                                    honours.REGULAR_WEEKS), 1)}
        # Everyone playing, both sides of the draw. The consolation games
        # are games and a tenth seed beating a seventh is a story wherever
        # it happens.
        #
        # Where they finished and nothing else. Points for is what turned
        # into "Tom's 1779 points from ninth stand fifty-three ahead of
        # Tulio's 1726 in second" -- two numbers that decide nothing in a
        # knockout, compared across teams who were never going to play each
        # other. A seed says who was expected to win; a points total says
        # only that somebody once added it up.
        playing = [r["who"] for r in q("""
            select oa.username as who from matchups m
              join teams ta on ta.team_id = m.team_a_id
              join owners oa on oa.owner_id = ta.owner_id
             where m.season_year = %(y)s and m.week = %(w)s
            union
            select ob.username from matchups m
              join teams tb on tb.team_id = m.team_b_id
              join owners ob on ob.owner_id = tb.owner_id
             where m.season_year = %(y)s and m.week = %(w)s
        """, {"y": season, "w": week})]
        facts["where_they_finished"] = [
            {"note": "%s finished %s on the regular season, %d-%d"
                     % (who, _ordinal(order[who][0]),
                        order[who][1]["wins"], order[who][1]["losses"])}
            for who in sorted(playing, key=lambda n: order.get(n, (99,))[0])
            if who in order]
    else:
        facts["table_now"] = [
            {"note": "%s %s, %d-%d, %d points for"
                     % (_ordinal(i), r["username"], r["wins"], r["losses"],
                        round(float(r["points_for"])))}
            for i, r in enumerate(now, 1)]

        if week > 1:
            before = {r["username"]: i
                      for i, r in enumerate(_table_after(q, season, week - 1), 1)}
            moves = []
            for i, r in enumerate(now, 1):
                was = before.get(r["username"])
                if was and was != i:
                    moves.append({"note": "%s %s from %s to %s"
                                          % (r["username"],
                                             "climbed" if i < was else "slipped",
                                             _ordinal(was), _ordinal(i))})
            facts["movement"] = moves

    # Every game, not the regular season only. A run is a narrative fact and
    # a reader counts what they watched: Carter went into week 15 on three
    # and won his quarterfinal, and the account of that week called it his
    # third because the win that made it four was filtered out.
    #
    # Deliberately not the same rule as the streak crests. The Unbroken and
    # Winter Has Come are written as regular-season runs and stay that way --
    # an award has to be defined, where this only has to be true.
    #
    # Byes take care of themselves: game_log joins the opponent, so a team
    # sitting a round out has no row and its run neither grows nor breaks.
    facts["runs"] = _runs(q("""
        select username, result from game_log
        where season_year = %(y)s and week <= %(w)s
        order by week
    """, {"y": season, "w": week}))

    facts["the_season_so_far"] = _season_so_far(q, season, week, facts["runs"])

    # The Week's Banner and Put to the Sword are settled every week by
    # definition -- somebody scores the most, somebody wins by the most -- so
    # counting how often they have gone out says nothing at all. Of course it
    # is nine times; there have been nine weeks. What carries them is whether
    # the same manager keeps taking it, and how long it has been since this
    # one did.
    #
    # The whole record, not this season: a drought is only interesting when it
    # is long, and the long ones cross a September. "Tom's first since week 7
    # of 2024" is a fact about Tom; "Tom's first this season" in week two is
    # a fact about the calendar.
    EVERY_WEEK = ("week_high", "week_rout")
    seen = {}
    for r in q("""
        select cr.code, oc.season_year, oc.week, o.username
        from owner_crests oc
        join crests cr on cr.crest_id = oc.crest_id
        join owners o on o.owner_id = oc.owner_id
        where oc.week is not null and cr.code = any(%(codes)s)
          and (oc.season_year < %(y)s
               or (oc.season_year = %(y)s and oc.week <= %(w)s))
        order by oc.season_year, oc.week
    """, {"y": season, "w": week, "codes": list(EVERY_WEEK)}):
        seen.setdefault(r["code"], []).append(
            (r["season_year"], r["week"], r["username"]))

    standing = {}
    for code, rows in seen.items():
        if not rows or rows[-1][:2] != (season, week):
            continue
        who = rows[-1][2]
        # A run stays inside its season, where the drought does not. Weeks
        # seventeen and one are consecutive in the record and are not three
        # weeks running by any reading -- there is a draft and twelve new
        # rosters between them.
        run = 0
        for yr, _, name in reversed(rows):
            if name != who or yr != season:
                break
            run += 1
        if run > 1:
            standing[code] = " -- %s has taken it %d weeks running" % (who, run)
            continue
        before = [(yr, w) for yr, w, name in rows[:-1] if name == who]
        if not before:
            standing[code] = " -- the first %s has taken" % who
        elif before[-1][0] == season:
            standing[code] = " -- %s's first since week %d" % (who, before[-1][1])
        else:
            standing[code] = (" -- %s's first since week %d of %d"
                              % (who, before[-1][1], before[-1][0]))

    # Everything outside EVERY_WEEK gets how often it has gone out, because
    # for those rarity is what separates a thing worth a sentence from a thing
    # that happens every week: Spared by Inches once all year is a story. The
    # two above never get a count, and should not -- somebody scores most and
    # somebody wins by most every week, so the tally is the week number wearing
    # a crest's name, and an account told "the fourteenth Put to the Sword"
    # would reasonably read it as a frequency worth remarking on.
    facts["crests_settled_this_week"] = [
        _crest_line(r, standing.get(r["code"]) or (" (%s this season)"
                    % ("the first time this crest has gone out"
                       if r["so_far"] == 1 else
                       "this crest has gone out %d times" % r["so_far"])))
        for r in q("""
            select cr.code, cr.name, o.username, oc.detail,
                   (select count(*) from owner_crests p
                    where p.crest_id = oc.crest_id and p.season_year = %(y)s
                      and p.week is not null and p.week <= %(w)s) as so_far
            from owner_crests oc
            join crests cr on cr.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %(y)s and oc.week = %(w)s
              and cr.standing = 'earned'
            order by cr.sort_order
        """, {"y": season, "w": week})]

    # Who wore each title in this week, which is not the same as who wears it
    # now. The crest recompute writes a held snapshot for every week it
    # touches, so the answer is on record rather than inferred -- and without
    # reading it, an account of week 7 of 2023 would hand every title to
    # whoever holds it today. The live rows are the fallback for a week whose
    # snapshot never got written.
    held = q("""
        select cr.name, o.username
        from owner_crests oc
        join crests cr on cr.crest_id = oc.crest_id
        join owners o on o.owner_id = oc.owner_id
        where cr.standing = 'held' and oc.season_year = %(y)s and oc.week = %(w)s
        order by cr.sort_order
    """, {"y": season, "w": week}) or q("""
        select cr.name, o.username
        from owner_crests oc
        join crests cr on cr.crest_id = oc.crest_id
        join owners o on o.owner_id = oc.owner_id
        where cr.standing = 'held' and oc.season_year is null
        order by cr.sort_order
    """, {})
    facts["titles_held_that_week"] = [
        {"note": "%s holds %s" % (r["username"], r["name"])} for r in held]

    # Titles that moved this week. A week's snapshot says who wears each one;
    # only the week before it says whether that is news. Without this a
    # weekly account cannot report the one thing the league argues about most
    # -- and week 1 has no week before it, so it reports nothing, which is
    # correct rather than missing.
    facts["titles_that_changed_hands_this_week"] = [
        {"note": "%s took %s from %s this week"
                 % (r["taken_by"], r["name"], r["lost_by"])}
        for r in q("""
            with held as (
                select oc.week, cr.crest_id, cr.name, cr.sort_order, o.username
                from owner_crests oc
                join crests cr on cr.crest_id = oc.crest_id
                join owners o on o.owner_id = oc.owner_id
                where oc.season_year = %(y)s and cr.standing = 'held'
                  and oc.week in (%(w)s, %(w)s - 1)
            )
            select n.name, n.username as taken_by, b.username as lost_by
            from held n
            join held b on b.crest_id = n.crest_id and b.week = %(w)s - 1
            where n.week = %(w)s and n.username <> b.username
            order by n.sort_order
        """, {"y": season, "w": week})]

    # The week ahead, with enough beside each pairing to say something about
    # it: what each side has done so far, and what they have done to each
    # other across every season.
    record = {r["username"]: (r["wins"], r["losses"]) for r in now}
    ahead = []
    for g in q("""
        select m.game_type, oa.username as a, ob.username as b,
               exists (select 1 from rivalries r
                       where r.season_year = m.season_year
                         and r.owner_id = ta.owner_id
                         and r.rival_owner_id = tb.owner_id) as rival
        from matchups m
        join teams ta on ta.team_id = m.team_a_id
        join owners oa on oa.owner_id = ta.owner_id
        left join teams tb on tb.team_id = m.team_b_id
        left join owners ob on ob.owner_id = tb.owner_id
        where m.season_year = %(y)s and m.week = %(w)s
        order by m.matchup_id
    """, {"y": season, "w": week + 1}):
        if g["b"] is None:
            ahead.append({"note": "%s has a bye" % g["a"]})
            continue
        h2h = q("""
            select wins, losses from owner_head_to_head
            where username = %(a)s and opponent_username = %(b)s
        """, {"a": g["a"], "b": g["b"]})
        ra, rb = record.get(g["a"]), record.get(g["b"])
        note = "%s (%s) plays %s (%s)" % (
            g["a"], "%d-%d" % ra if ra else "no record yet",
            g["b"], "%d-%d" % rb if rb else "no record yet")
        if g["game_type"] != "regular":
            note += ", a %s" % g["game_type"].replace("_", " ")
        if h2h:
            # Whoever is actually ahead. The first version tested that
            # the records differed and then credited the lead to the
            # first name regardless, which produced "Niall leads it 0-2".
            won, lost = h2h[0]["wins"], h2h[0]["losses"]
            if won == lost:
                note += "; all time they are level at %d-%d" % (won, lost)
            elif won > lost:
                note += "; all time %s leads it %d-%d" % (g["a"], won, lost)
            else:
                note += "; all time %s leads it %d-%d" % (g["b"], lost, won)
        if g["rival"]:
            note += "; they are each other's rival"
        ahead.append({"note": note})
    facts["next_week"] = ahead

    # What the season has left, said from where this week sits rather than
    # from a count of regular weeks -- counting those alone told week 16 that
    # it was the last of the regular season.
    after = q("""
        select min(week) as next_week,
               count(distinct week) filter (where game_type = 'regular') as regular_left,
               count(distinct week) as weeks_left
        from matchups
        where season_year = %(y)s and week > %(w)s
    """, {"y": season, "w": week})
    a = after[0] if after else {"regular_left": 0, "weeks_left": 0, "next_week": None}
    if a["regular_left"]:
        note = ("%d regular season weeks remain after week %d"
                % (a["regular_left"], week))
    elif a["weeks_left"]:
        note = ("the regular season is over; the playoffs run from week %d"
                % a["next_week"])
    else:
        note = "week %d was the last week of the season" % week
    facts["what_is_left"] = [{"note": note}]
    return facts


# The closing paragraph exists only when there is a week after this one. Kept
# out of the template so both versions are wrapped the way the rest of the
# prompt is: a single unwrapped line in the middle of it reads, to anything
# scanning the prompt, like a different kind of instruction.
AHEAD = """Finish by looking at what comes next. Name the fixture worth
watching and say what is riding on it. Do not predict a winner as though it
has already happened."""

NO_AHEAD = """There is no week after this one to look ahead to, so end on
where the season stands."""

# The middle of the account, which is a different subject once the bracket
# is drawn. Kept out of the template for the same reason as the pair above.
#
# Week 15 of 2026 is why there are two. Told the second job was the league
# table, it wrote a paragraph of one that had finished the week before and
# opened it "nothing on the league roll shifted" -- true, and true of every
# week from here to the final.
SECOND_TABLE = """The second job is what it has done to the season. Who
moved, who is running out of weeks, who is quietly fine. A league table is
only interesting as a story about people trying to get up it."""

SECOND_BRACKET = """The second job is what it has done to the bracket: who
went through, who is out, who is left, and what the week was worth to them.
Both sides of the draw -- the consolation games are games, and the people
in them are playing for where they finish.

Where each of them finished the regular season is given so that an upset
can be seen as one. A sixth seed putting out a third is worth the sentence
it takes to say so. Use it for that and leave it alone otherwise: the table
is over, nobody is climbing it, and two managers' points totals compared
across a bracket they will never meet in is not a fact about the week."""


def week_prompt(facts):
    ahead = facts.get("next_week")
    knockout = bool(facts.get("the_bracket"))
    return """%s

Write the league's account of week %s of %s: three paragraphs, or four if the
week earned it.

The first job is the week that was played. Not a run through every game --
the scores are on the same page and the reader has already looked at them.
Pick the two or three that mattered and say why, and let the rest be a clause
where they belong.

The crests a week settled are something to choose from, not a list to be
cleared. Most of them say how often they have gone out this season, and for
those rarity is the signal: the first Spared by Inches of the year is worth a
sentence, and a crest nobody will remember by Tuesday does not need one on
Sunday.

The Week's Banner and Put to the Sword are not like that. Somebody scores
most and somebody wins by most every week, so how many times they have gone
out says nothing -- it is the week number. They come with a run or a drought
instead, which is the thing worth saying when there is one: three weeks
running, or a first since 2024. Failing that the figure itself is the story,
or there is no story and they go unmentioned.

%s

The season so far is background, not material. It is there so a score can be
measured against the year rather than only against the afternoon, and so a
run that has just ended can be named as one. Reach for a line of it when it
earns its place. Do not work through it.

%s

The facts:
%s
""" % (VOICE, facts["week"], facts["season"],
       SECOND_BRACKET if knockout else SECOND_TABLE,
       AHEAD if ahead else NO_AHEAD,
       as_text(facts))


def generate_week(q, season, week):
    """One week's account. No coverage retry: a week has six games and
    twelve managers, and insisting every one of them is named is what turns
    a report into a roll call."""
    facts = week_facts(q, season, week)
    return ask(week_prompt(facts)), []


# ---- a whole season ----------------------------------------------------


def season_facts(q, season):
    """What a finished year amounts to. Positions, not projections: by now
    everything is settled, and the only job left is to say what happened."""
    facts = {"season": season}

    facts["final_table"] = [
        {"note": "%s finished %s, %d-%d, %d points for and %d against"
                 % (r["username"], _ordinal(r["final_rank"]), r["wins"],
                    r["losses"], round(float(r["points_for"])),
                    round(float(r["points_against"])))}
        for r in q("""
            select username, final_rank, wins, losses, points_for, points_against
            from team_season_stats
            where season_year = %(y)s and final_rank is not null
            order by final_rank
        """, {"y": season})]

    facts["regular_season_table"] = [
        {"note": "%s %s on the regular season table, %d-%d, %d points for"
                 % (r["username"], _ordinal(i), r["wins"], r["losses"],
                    round(float(r["points_for"])))}
        for i, r in enumerate(q(standings.TABLE_AFTER_WEEK,
                                {"y": season, "w": 14}), 1)]

    # The bracket, game by game, in the order it was played. The path to a
    # title is the spine of a recap and it cannot be read off a final table.
    facts["the_playoffs"] = [
        {"note": "week %d %s: %s beat %s %.2f to %.2f"
                 % (r["week"], r["game_type"].replace("_", " "),
                    r["winner"], r["loser"], float(r["hi"]), float(r["lo"]))}
        for r in q("""
            select m.week, m.game_type,
                   case when m.team_a_points > m.team_b_points
                        then oa.username else ob.username end as winner,
                   case when m.team_a_points > m.team_b_points
                        then ob.username else oa.username end as loser,
                   greatest(m.team_a_points, m.team_b_points) as hi,
                   least(m.team_a_points, m.team_b_points) as lo
            from matchups m
            join teams ta on ta.team_id = m.team_a_id
            join owners oa on oa.owner_id = ta.owner_id
            join teams tb on tb.team_id = m.team_b_id
            join owners ob on ob.owner_id = tb.owner_id
            where m.season_year = %(y)s and m.game_type <> 'regular'
              and m.team_a_points is not null and m.team_b_points is not null
            order by m.week, m.game_type
        """, {"y": season})]

    facts["crests_settled_this_season"] = [
        _crest_line(r)
        for r in q("""
            select cr.code, cr.name, o.username, oc.detail
            from owner_crests oc
            join crests cr on cr.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %(y)s and cr.standing = 'earned'
              and oc.week is null
            order by cr.sort_order
        """, {"y": season})]

    facts["titles_at_the_close"] = [
        {"note": "%s ended the season holding %s" % (r["username"], r["name"])}
        for r in q("""
            select cr.name, o.username
            from owner_crests oc
            join crests cr on cr.crest_id = oc.crest_id
            join owners o on o.owner_id = oc.owner_id
            where oc.season_year = %(y)s and cr.standing = 'held'
              and oc.week is null
            order by cr.sort_order
        """, {"y": season})]

    # Stated superlatives again, for the same reason as everywhere else.
    tops = []
    for r in q("""
        select username, round(points_for) as pf from team_season_stats
        where season_year = %(y)s order by points_for desc limit 1
    """, {"y": season}):
        tops.append({"note": "%s scored the most points of the regular season, %d"
                             % (r["username"], r["pf"])})
    for r in q("""
        select username, round(points_against) as pa from team_season_stats
        where season_year = %(y)s order by points_against desc limit 1
    """, {"y": season}):
        tops.append({"note": "%s had the most points scored against them, %d"
                             % (r["username"], r["pa"])})
    for r in q("""
        select username, week, round(points_for::numeric, 2) as pf
        from game_log
        where season_year = %(y)s and game_type = 'regular'
        order by points_for desc limit 1
    """, {"y": season}):
        tops.append({"note": "the highest single week of the regular season was "
                             "%s's %s in week %d"
                             % (r["username"], r["pf"], r["week"])})
    facts["the_season_itself"] = tops

    # Where each of them came from. A recap that only knows this year cannot
    # say whose fourth-place finish is a collapse and whose is a triumph.
    facts["how_it_compares"] = [
        {"note": "%s finished %s this year, after %s"
                 % (r["username"], _ordinal(r["now"]),
                    r["before"] or "no earlier seasons")}
        for r in q("""
            select t.username, t.final_rank as now,
                   (select string_agg(p.season_year || ': ' || p.final_rank, ', '
                                      order by p.season_year)
                    from team_season_stats p
                    where p.owner_id = t.owner_id and p.final_rank is not null
                      and p.season_year < %(y)s) as before
            from team_season_stats t
            where t.season_year = %(y)s and t.final_rank is not null
            order by t.final_rank
        """, {"y": season})]

    # How the rivalries actually went. The pairings are in the preview facts
    # as names set against each other; a recap wants the result, because a
    # rivalry nobody won is a different story from one somebody swept.
    rivals = []
    for r in q("""
        with pairs as (
            select distinct least(r.owner_id, r.rival_owner_id) as a_id,
                            greatest(r.owner_id, r.rival_owner_id) as b_id
            from rivalries r where r.season_year = %(y)s
        )
        select oa.username as a, ob.username as b,
               count(g.matchup_id) as games,
               count(*) filter (where g.result = 'W') as a_wins,
               string_agg(g.game_type, ', ' order by g.week) as types
        from pairs p
        join owners oa on oa.owner_id = p.a_id
        join owners ob on ob.owner_id = p.b_id
        left join game_log g on g.season_year = %(y)s
             and g.owner_id = p.a_id and g.opponent_owner_id = p.b_id
        group by oa.username, ob.username
        order by oa.username
    """, {"y": season}):
        if not r["games"]:
            rivals.append({"note": "%s and %s were rivals and never met"
                                   % (r["a"], r["b"])})
            continue
        a_won, played = r["a_wins"], r["games"]
        every = {1: "it", 2: "both"}.get(played, "all %d" % played)
        if a_won == played:
            how = "%s won %s" % (r["a"], every)
        elif a_won == 0:
            how = "%s won %s" % (r["b"], every)
        else:
            how = "they split it %d-%d" % (a_won, played - a_won)
        extra = ""
        kinds = [t for t in (r["types"] or "").split(", ") if t != "regular"]
        if kinds:
            extra = ", one of them a %s" % kinds[0].replace("_", " ")
        rivals.append({"note": "%s and %s were rivals and met %s; %s%s"
                               % (r["a"], r["b"],
                                  {1: "once", 2: "twice"}.get(played,
                                                             "%d times" % played),
                                  how, extra)})
    facts["how_the_rivalries_went"] = rivals

    # Which titles changed hands over the year. A title is held by one
    # manager at a time and rings their sigil wherever it is drawn, so
    # losing one is a thing that happened to somebody. Read by comparing this
    # season's closing snapshot with the one before it; a title with no row
    # last year is one nobody had yet.
    facts["titles_that_changed_hands"] = [
        {"note": "%s took %s from %s" % (r["taken_by"], r["name"], r["lost_by"])
                 if r["lost_by"] else
                 "%s is the first to hold %s" % (r["taken_by"], r["name"])}
        for r in q("""
            with held as (
                select oc.season_year, cr.crest_id, cr.name, cr.sort_order,
                       o.username
                from owner_crests oc
                join crests cr on cr.crest_id = oc.crest_id
                join owners o on o.owner_id = oc.owner_id
                where oc.week is null and cr.standing = 'held'
                  and oc.season_year in (%(y)s, %(y)s - 1)
            )
            select n.name, n.username as taken_by, b.username as lost_by
            from held n
            left join held b on b.crest_id = n.crest_id
                            and b.season_year = %(y)s - 1
            where n.season_year = %(y)s
              and n.username is distinct from b.username
            order by n.sort_order
        """, {"y": season})]

    # One line per manager, not one per player. Thirty-five rows of manager,
    # player, round is a table, and a table in the facts comes back as a
    # table in the prose.
    facts["keepers_they_held"] = [
        {"note": "%s kept %s" % (r["manager"], r["kept"])}
        for r in q("""
            select o.username as manager,
                   string_agg(p.full_name || ' (R' || ks.cost_round || ')',
                              ', ' order by ks.cost_round) as kept
            from keeper_selections ks
            join teams t on t.team_id = ks.team_id
            join owners o on o.owner_id = t.owner_id
            join players p on p.player_id = ks.player_id
            where ks.season_year = %(y)s
            group by o.username
            order by o.username
        """, {"y": season})]
    return facts


def season_prompt(facts):
    return """%s

Write the account of the %s season: four or five paragraphs, looking back.

Start at the end -- who won it, and what it took. Then work outwards: the
regular season that set the bracket, the year somebody had that nobody saw
coming, the year somebody had that they would rather forget.

Every manager must be named somewhere in it, which is a floor and not a
plan. Twelve managers in a row with their finishes is the final table, and
the final table is directly underneath this.

A finish means more next to the ones before it. Fourth after three straight
last places is a different fourth from fourth after winning it.

The facts:
%s
""" % (VOICE, facts["season"], as_text(facts))


def generate_season(q, season):
    """The recap, with the same coverage check the preview gets: it is the
    one summary that is explicitly about all twelve of them."""
    facts = season_facts(q, season)
    prompt = season_prompt(facts)
    text = ask(prompt)
    missed = _missing(text, [r["username"] for r in q("""
        select username from team_season_stats where season_year = %(y)s
    """, {"y": season})])
    if missed:
        text = ask(prompt + """

Your previous attempt never mentioned %s. Write it again, covering the same
ground, and give each of them a reason to be there.

Previous attempt:
%s
""" % (", ".join(missed), text))
    return text, _missing(text, [r["username"] for r in q("""
        select username from team_season_stats where season_year = %(y)s
    """, {"y": season})])
