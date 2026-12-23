# We The North — fantasy league site

Handoff document. Everything below reflects the state of the project as built.

Live at `https://wethenorth.onrender.com` · repo `github.com/djans44/WeTheNorth`

---

## 1. Stack and hosting

| Layer | Choice | Notes |
|---|---|---|
| Database | Postgres 18 on **Neon** (free tier) | AWS US East 2 (Ohio). Scales to zero. |
| Backend | **Python 3.12 + FastAPI** | Pinned via `.python-version` |
| Templates | **Jinja2**, server-rendered | No JS framework, no build step |
| Client JS | Plain ES5-style, no dependencies | `app/static/*.js` |
| Migrations | Numbered `.sql` files + a small runner | No ORM, no Alembic |
| Hosting | **Render** web service, paid compute | Always on since Dec 2026; was free and slept after 15 min idle |
| Auth | Email match against `owners.email` | Session cookie, 8 hours |

Deliberately no React, no npm, no Docker.

### Environment variables

| Name | Where | Purpose |
|---|---|---|
| `DATABASE_URL` | `.env` + Render | Neon **pooled** string (host contains `-pooler`) |
| `DATABASE_URL_DIRECT` | `.env` + Render | Neon direct string — used for migrations, since the pooler runs PgBouncer in transaction mode |
| `SECRET_KEY` | `.env` + Render | Signs the session cookie. Local and production values are different. |

`.env` is gitignored. `.env.example` documents the shape.

### Local development

Windows, PowerShell, no WSL.

```powershell
cd $HOME\Documents\WeTheNorth
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --reload
```

Git identity is set **per-repo**, not globally, so work repos on the same machine
are unaffected. Commits use a GitHub noreply address.

---

## 2. Repository layout

```
app/
  main.py            all routes, queries and helpers (single file)
  templates/         Jinja2 templates
  static/            style.css, app.js, keepers.js
sql/migrations/      001..030, applied in filename order
scripts/             importers and one-off tools
data/                gitignored — source text files and CSVs
.python-version      3.12
requirements.txt
```

### Scripts

Five of these have since been replaced by pages, and the **Instead** column
says which. They all still run and the older ones are still the only way to
load a season the app never saw — but a script is no longer the answer to
"how do I do this", and this table read as though it were.

| Script | Purpose | Instead |
|---|---|---|
| `migrate.py` | Applies unapplied `sql/migrations/*.sql`, tracked in `schema_migrations` | |
| `q.py "<sql>"` | Ad-hoc query or write. **Commits.** Uses the direct connection. | |
| `check_db.py` | What is in the database, at a glance | |
| `check_docs.py` | Every file, route and table the docs name against what is actually here. Exits non-zero, so it can be a gate | |
| `import_matchups.py` | CSV → `matchups` (upsert, handles byes and projections) | |
| `import_draft.py` / `import_draft_text.py` | Draft results → `players` + `draft_picks` | `/admin/draft` |
| `import_rosters.py` | Yahoo roster dump → `rosters` | `/admin/rosters` |
| `import_keepers.py` / `import_keepers_history.py` | Keeper selections and contracts, for seasons before the app | |
| `import_adp_text.py` | FantasyPros ADP → `player_adp` | `/admin/adp` |
| `import_transactions.py` | Waiver and trade files → `transactions`, then fills `rosters.acquired` | `/admin/transactions` |
| `fetch_positions.py` | Pulls the free Sleeper player list, resolves positions, writes `data/positions.csv` | |
| `add_players_from_files.py` | Creates missing `players` rows from source text files | |
| `export_positions.py` | Dumps current `players` to `data/positions.csv` | |
| `make_portraits.py` | Sigil portraits — see `docs/features/avatars.md` | |
| `resolve_phase.py` | Keeper round resolution, dry by default | `/admin/keepers` |
| `award_crests.py` | Recompute auto crests, dry by default | runs on score entry |
| `write_summary.py` | Generate one account | `/admin/summaries` |
| `backfill_keeper_records.py` | One-off: contracts and the archive for a season that resolved before the routes wrote them | |
| `reset_season.py` / `serve_rehearsal.py` | Rehearsal against a Neon branch — see `docs/features/season-setup.md` | |

---

## 3. League facts

- **12 teams**, Yahoo Fantasy, **2QB / superflex, half PPR**
- Roster: QB, 2 WR, 2 RB, **TE**, W/R/T, **Q/W/R/T**, DEF, 4 BN, 2 IR. **No kicker slot.**
  The importers still accept `W/T` as well, since earlier seasons' Yahoo exports use it.
- **13-round draft**, snake
- Seasons in the database: **2022–2026**
- Regular season 14 weeks; playoffs weeks 15–17
- Keepers began in **2023**, 3 per team

### Owners

David (admin), Josh (admin), Tom, Laura, Curtis, Chris, Matt, Tulio, Joey,
Carter, Niall, Borys, Theo (retired after 2023). Niall joined in 2024.

**Tulio has no email on file** and therefore cannot sign in.

### Champions

| Season | Champion | Runner-up | Third | Best record |
|---|---|---|---|---|
| 2022 | Josh | Chris | Joey | Joey 11-3 |
| 2023 | Borys | Tom | Josh | David 10-4 |
| 2024 | Tom | David | Niall | Laura 11-3 |
| 2025 | David | Josh | Niall | David / Josh 9-5 |

No team with the best regular-season record has ever won the title.

---

## 4. Database schema

Migrations `001` to `030`. Every table uses `timestamptz`.

### Core

**`owners`** — `owner_id`, `username`, `email` (nullable), `is_admin`,
`is_retired`, `created_by` (self-FK), timestamps.
Unique indexes on `lower(username)` and `lower(email)`.
Also `last_name` (nullable, feeds derived initials), `avatar_bg` and
`avatar_initials`. `avatar_bg` is **not** unique — colours may be shared.
New owners are created from `/admin/owners` and get **no `teams` row**, so they
stay out of every season-derived page until someone puts them in a season.

**`seasons`** — `season_year` **is** the primary key (smallint, natural key).
`team_count`, `keeper_count`, `is_complete`, `yahoo_league_key`, and the three
dates the year is measured from: `week_one_sunday`, `trade_deadline`,
`draft_at`.

`week_one_sunday` is the anchor everything else derives from — a week runs
from the Tuesday before its Sunday to the Monday after, so `league_week(season,
date)` can name the week any date fell in, which nothing could do before
migration 057. A check constraint holds it to an actual Sunday: a Tuesday
there moves every week of the season by five days with no error and nothing
looking empty. `draft_at` is an instant rather than a date, because people
turn up to a draft at an hour.

**`teams`** — one row per owner per season. `team_id` (surrogate),
`season_year`, `owner_id`, `team_name`.
Unique on `(season_year, owner_id)` **and** on `(team_id, season_year)` — the
second exists so other tables can carry a composite FK that pins a team to its
season.

**`matchups`** — one row per game. `season_year`, `week`, `game_type`,
`team_a_id`, `team_b_id` (nullable = bye), points and projections for each side.

- `check (team_a_id < team_b_id)` — teams are stored in id order, so A-vs-B and
  B-vs-A cannot both exist. Importers sort the pair and swap the scores to match.
- Composite FKs on `(team_id, season_year)` make a cross-season matchup impossible.
- Unique on `(season_year, week, team_a_id, team_b_id)` `nulls not distinct`.
- Null points mean **scheduled but not played**. All stats views exclude them.

`game_type` values: `regular`, `quarterfinal`, `semifinal`, `championship`,
`third_place`, `fifth_place`, `seventh_place`, `ninth_place`,
`eleventh_place`, `consolation`.

### Players, drafts, rosters

**`players`** — `full_name`, `position` in (QB, RB, WR, TE, K, DEF).
Unique on `(lower(full_name), position)`. Defences are stored by nickname
(`Eagles`, `Bills`).

**`draft_picks`** — `season_year`, `round` (1-13), `pick_in_round`, `team_id`,
`player_id`, `is_keeper`.

**`rosters`** — end-of-season roster. PK `(season_year, player_id)`.
`acquired` is `draft` / `waiver` / `trade`, **nullable** = not yet determined.

**`transactions`** — one row per player movement. `kind` is `add` or `trade`;
`method` is `free_agent` / `waiver` / `faab` / `commissioner` for adds.
`from_team_id` is null for adds. Source files carry **no year**, so the season
comes from the import argument and the calendar year from the month
(August onward = `season_year`, earlier = `season_year + 1`).

**`player_adp`** — `(season_year, player_id)`, `adp` as an **overall pick
number**, plus `source` and `captured_on`.

### Keepers

**`keeper_contracts`** — one row per contract. `player_id`, `owner_id`
(**who signed it — never updated**), `original_round`, `signed_season`,
`contract_years` (1 or 3), `contract_round`, `adp_round` (often unknowable),
`status`, `voided_season`, `penalty_round`.

**`keeper_selections`** — one row per player kept per season. `cost_round`,
`keeper_year` (1-4), `contract_id` (null in keeper year one).
Unique on `(season_year, team_id, cost_round)` — two keepers on one team cannot
share a round, which enforces the collision rule structurally.

**`keeper_windows`** — `(season_year, phase)`, `opens_at`, `closes_at`,
`resolved_at`. A phase is closed when an admin resolves it, not when the clock
passes.

**The gap between those two is a real grace period, and it is deliberate.**
`closes_at` going by does not stop anything: `save_plan` refuses only a phase
that is already *resolved*, and resolution reads the plans as they stand at
the moment it runs. So a plan saved after the window shut and before the
commissioner resolves it still becomes that manager's pick. CLAUDE.md's
"missing a window forfeits that keeper" is about resolution finding nothing
there, not about the clock. `/keepers` says so on the card of any window in
that state, because nobody would guess it.

**`keeper_plans`** — an owner's intended pick per phase, editable until that
phase resolves.

**`keeper_submissions`** — `(season_year, phase, owner_id)` unique.
`origin` is `manual` / `plan` / `auto` / `forfeit`;
`status` is `pending` / `approved` / `rejected`.

**`keeper_voids`** — `(season_year, contract_id)`. `confirmed_at` null means
declared but not binding.

**`keeper_placeholders`** — hypothetical keepers for draft planning only.
Never affects eligibility or submissions.

### Draft order and rivalries

**`draft_order`** — `(season_year, owner_id)`, `lottery_position`, `slot`.
Unique indexes on both `lottery_position` and `slot` per season.

**`rivalries`** — `(season_year, owner_id)` → `rival_owner_id`.
Written in **both directions**. A unique index on `rival_owner_id` stops anyone
being two managers' rival.

### Crests and the assembly

**`crests`** — the catalogue, 39 rows. `code`, `name`, `description`,
`category`, `scope`, `standing`, `award_mode`, `colour`, `sort_order`,
`active`. `award_mode` is the one that matters: `auto` crests are derived and
rebuilt, `manual` ones are granted and survive a rebuild.

**`owner_crests`** — who holds what. `owner_id`, `crest_id`, `season_year`,
`week`, `detail`, `awarded_at`, `awarded_by`. An auto crest is deleted and
recomputed in scope; a manual one is not, which is why the two modes exist.

**`crest_polls`** — one assembly per season. `opens_at`, `closes_at`,
`opened_at`, `opened_by`, `closed_at`. Whether one is sitting is
`poll_state()` and nothing else: it is time-based, so a poll left to run out
is risen whether or not anyone pressed a button, and asking `closed_at`
instead is how Proclaim once offered itself and then refused.

**`crest_votes`** — `poll_id`, `crest_id`, `owner_id`, `choice_owner_id`,
`candidate`, `detail`, `cast_at`, `ballot_seen`. `ballot_seen` is the count of
candidates a vote was cast against: two of the four ballots grow while the
assembly sits, so a manager is told when there is more to look at rather than
being made to change their mind.

### Summaries

**`summaries`** — generated prose. `kind` is `preview`, `season`, `week`,
`matchup` or `chat`; `week` and `matchup_id` are null for the kinds that do
not have one. Two rows per thing at most, one draft and one published, held by
the unique indexes in migration 045. `model` is recorded per row because the
prose will not read the same after the model changes and the table will
outlive several of them.

**`summary_jobs`** — one row per week's account that is wanted. `attempts`,
`last_error`, `next_try_at`, `done_at`, `rewrite`. Retries live here rather than in
memory because a deploy restarts the process at any time -- and until
December 2026 fifteen idle minutes did too, so a dict was forgotten on the
first quiet quarter of an hour.

**`yahoo_auth`** — the league's Yahoo connection, one row or none, with
`only_one` as a primary key that can only hold `true` so a second row is
refused rather than becoming a second answer to "which token do we use".

Yahoo's fantasy API needs OAuth2 where Sleeper's needs nothing, which is most
of the cost of staying on Yahoo. The refresh token has to outlive the
process, so it lives here for the same reason retries live in `summary_jobs`:
Render restarts on every deploy and the filesystem goes with it. The access
token and `expires_at` sit beside it on purpose — refreshing needs
`YAHOO_CLIENT_SECRET`, which is in Render's environment and deliberately not
in a local `.env`, so production refreshes while anything else with database
access reads a live token and makes read-only calls without the secret
existing on that machine.

`refresh_token` is replaced on any refresh that returns a new one. Yahoo
revokes the old one when it issues a replacement, so keeping the original
would eventually authenticate with a token Yahoo has thrown away. A refresh
that returns none leaves the stored one standing. See `app/yahoo.py` and
`/admin/yahoo`.

**Nothing reads from Yahoo yet, and as of 15 December 2026 nothing can.**
Consent works and tokens are stored, but every fantasy endpoint answers 403
— *"This application is not authorized to perform this action"* — including
`game/nfl`, which takes no user data, so it is the application being refused
rather than the token. Ticking "Fantasy Sports read" when registering an app
registers the permission; it does not grant API access, which is what the
review at `sports.yahoo.com/developer` is for. An application was submitted
and the outcome is not yet known. Do not take a stored connection as proof
the API answers.

**`summary_attempts`** — one row per call. `started_at` and `finished_at`
separately, so a row with no finish says the process went away mid-call;
`source` says which door it came through; `calls` says how many
HTTP requests the attempt spent, an attempt being up to `ATTEMPTS` of them.

There are four doors. `scores` is an admin entering results, `summaries` is
somebody pressing retry, and both run an attempt immediately. The other two
are clocks: `clock` is `summary_clock`, a thread that sleeps until
`next_try_at` and is the mechanism; `traffic` is the middleware sweep, which
any page request drives and which exists as a backstop in case that thread
dies silently. A fifth value, `schedule`, appears on rows written before
December 2026, when the two clocks were recorded identically and could not be
told apart -- it means "a clock, unknown which".

The clock had to be borrowed from outside until the instance stopped
sleeping, and all three attempts are worth remembering before anyone
reaches for a fourth. A GitHub Action asking for every five minutes is
throttled to about one run per 427 minutes. cron-job.org every ten minutes
is punctual but gives up after 30 seconds, against a cold start measured at
32.7 -- so the first ping each morning failed, and it disables a job after
enough consecutive failures, switching itself off twice. Page traffic is
twelve people a couple of times a week.

---

## 5. Views

| View | What it gives |
|---|---|
| `team_game_results` | Each matchup flipped into two rows, one per team, with W/L/T |
| `game_log` | `team_game_results` with team and owner names attached |
| `team_season_stats` | Per team per season: W/L/T, PF, PA, `made_playoffs`, `final_rank` |
| `season_results` | Champion, runner-up, third, regular-season leader per season |
| `owner_all_time_stats` | Career record, win %, titles, playoff appearances, best and average finish |
| `owner_head_to_head` | Every owner against every other, all-time |
| `owner_projection_stats` | Actual versus Yahoo projection, regular season only |
| `final_standings` | **Final position 1–12, derived from named placement games** |
| `player_adp_rounds` | `adp_round = ceil(adp / team_count)`; `contract_cost_round = adp_round + 2`, capped at 13 |
| `keeper_cost_basis` | What a player costs to keep, before contracts |
| `keeper_eligibility` | The big one — per player state, cost, contract options |
| `keeper_phase_plan` | Which contract fills which keeper phase |
| `draft_order_state` | Draft order with an `is_on_the_clock` flag |

### Final standings, in detail

Positions are **derived from placement games**, not stored:

| Game type | Winner | Loser |
|---|---|---|
| `championship` | 1st | 2nd |
| `third_place` | 3rd | 4th |
| `fifth_place` | 5th | 6th |
| `seventh_place` | 7th | 8th |
| `ninth_place` | 9th | 10th |
| `eleventh_place` | 11th | 12th |

The playoff bracket has been identical in all four completed seasons:

- **Week 15** — 4 championship-bracket rows (2 games + 2 byes) + 4 consolation
- **Week 16** — 2 semifinals + `fifth_place` + 2 consolation + `eleventh_place`
- **Week 17** — `championship`, `third_place`, `seventh_place`, `ninth_place`

A tie in a placement game would assign the lower position to both teams. Ties
are possible but have never happened.

---

## 6. League rules as implemented

### Keepers

- Up to **3 keepers** from the previous season's end-of-season roster
- **Keeper year 1** — costs the original draft round. Waiver pickups cost round 13.
- **Keeper year 2** — must sign a **1-year** or **3-year** contract
  - 1-year: original cost, then ineligible the next season
  - 3-year: year one at original cost, years two and three at
    `LEAST(original_round, adp_round + 2)`, with ADP **locked at signing**
- **Maximum 4 seasons kept** (keeper year 1 + 3 contract years)
- After a contract expires the player is ineligible for one year, then treated
  as a non-keeper again

### Cost basis

**13 if the player was ever picked up off waivers or free agency that season,
otherwise their draft round.** A trade carries the basis with the player
unchanged. Drafted, dropped, then re-added by the same team is also 13.

### Collisions

Two keepers on one team cannot share a cost round. The later one moves to a more
expensive (earlier) round. A player already under contract cannot move, so the
new player takes the adjustment. **Two round-1 keepers are not permitted** —
there is nowhere earlier to go, and the unique index rejects it.

### Contracts and trades

A contracted player **can be traded and the terms hold**.
`keeper_contracts.owner_id` records who signed it and is never updated; the
current holder comes from `rosters` / `keeper_selections`.

Eligibility comes from the **end-of-season roster**, not from who made the
keeper selection. David traded for Nico Collins mid-2025 while Collins was under
Carter's contract, so David keeps him at Carter's contract round.

### Voids

Contracts are **obligations, not options**. Holding a contracted player at
keeper time means keeping them, and they fill a keeper slot.

The only exit is **voiding**, which:
- frees the slot immediately (still up to 3 keepers that year)
- forces a defence pick at **contract round + 3, capped at 13**
- may be done multiple times per season, each with its own forced pick

Voids have their **own submit action**. A void that is ticked but never
submitted is **discarded** at phase 1 resolution. Submitting a void wipes that
owner's saved plans (with a confirm prompt) because it changes which rounds are
available. Void penalty rounds count as taken, so keepers bump around them.
Phase 1 keeper submission is blocked while a void is ticked but unsubmitted.

The commissioner blocks trades that would give an owner a fourth contracted
player. The system can only warn after the fact.

### Keeper phases

Three sequential phases, each with a submission window.

- Contracts occupy the **earliest phases**, ordered by **remaining contract
  length, longest first**, then earliest cost round, then player name.
  Draft round is irrelevant to the ordering.
- Free choices fill whatever phases remain
- Contract voids happen in **phase 1** only
- Plans **auto-submit** at window close; contracts and forfeits are
  auto-approved, plans land `pending` for review
- Missing a window with no contract to fill the slot **forfeits** that keeper
- After each phase closes, selections are revealed in the draft prep area

**Rejecting** a submission deletes it and reopens the phase. The owner's plan
survives, so they can adjust and resubmit.

### Draft order

1. Admin runs a **weighted lottery**. Ballots come from last season's finish:
   1 for 1st–3rd, 2 for 4th–6th, 3 for 7th and below — 27 in the hat for
   twelve managers. Drawn without replacement; once drawn, a manager's
   remaining ballots leave the hat with them. A manager with no finish last
   season is new: they skip the draw and choose first. With no ranked previous
   season at all the draw falls back to even weights. The board shows each
   manager's finish and ballot count so the result is checkable.
2. That sets the **order of choosing**, not the draft order
3. In one live session, each manager picks whichever **draft slot** they want
   — by clicking a free cell on the board itself and confirming. There is no
   separate picker
4. Admin can pick for anyone or override any slot at any time
5. A season has a lottery or it has not. Drawing over an existing one is
   refused; removing it is a separate button that asks first
6. While a draft is running the page reloads itself every ten seconds, so
   the other eleven are not looking at a frozen screen. Anything typed or
   chosen stops it, since a reload would throw the entry away, and the tab
   title says **Your turn** for whoever is on the clock

Slot choice happens **before** keeper selection.

### Rivalries

One rival per manager per season, symmetric, nobody is two managers' rival.
Auto-generated by scoring every pair on past meetings:

| Game type | Weight |
|---|---|
| regular | 1.0 |
| consolation | 2.0 |
| eleventh / ninth place | 2.5 |
| seventh place | 3.0 |
| fifth place | 3.5 |
| quarterfinal | 5.0 |
| semifinal / third place | 6.0 |
| championship | 10.0 |

Plus **+2** for any game decided by 10 points or fewer, and **+4** for each
prior season the pair were rivals.

The generator evaluates **every perfect matching** (10,395 for 12 owners) and
takes the highest total. Admin can override, with mutual-pairing validation.

### Schedule

14 weeks. Each manager plays **3 opponents twice and 8 once**, choosing the
doubled pairs to favour opponents met least often historically (regular season
only, playoffs excluded).

- **Weeks 1–11** — a full round robin, everyone plays everyone once
- **Week 10** — pinned as **rivalry week**
- **Weeks 12–14** — the rematches
- **No pair meets in consecutive weeks**

Generation uses a random seed shown in the URL, so the preview and the save
produce the same schedule. Saving writes into `matchups` with null scores, which
means the weekly score entry page pre-fills the pairings.

---

## 7. Routes

### Public
| Route | Purpose |
|---|---|
| `GET /` | Landing page and sign-in form |
| `POST /login` | Email match, sets session, redirects to `/current` |
| `GET /logout` | Clears session |
| `GET /health` | `{"status":"ok","database":"connected"}` |

Everything else requires a session (middleware redirects to `/`).

### League
| Route | Purpose |
|---|---|
| `GET /history` | Champions, all-time standings, records split regular season and playoffs, head-to-head grid, projection stats |
| `GET /team/{name}` | One manager: season by season, keepers, rival, head-to-head, best/worst weeks, projections. The Managers tab points at your own; the submenu reaches everyone else |
| `GET /season/{year}` | Standings or the two playoff brackets, week-by-week results, records, keepers |
| `GET /preview` | Public. Champions and the all-time table, no nav and no links, to send to someone who has not signed in |
| `GET /current` | Redirects to the newest season |
| `GET /rules` | The full league rules. Rivalry weights and league size come from the code and the `seasons` row, not prose |
| `GET /draft-order`, `POST /draft-order/pick` | Who is on the clock, the board that is also the chooser, and the choosing order |
| `POST /admin/draft-order/lottery`, `POST /admin/draft-order/clear` | Draw the lottery, or remove it. One or the other, never both |
| `GET /draft-prep` | The board by draft slot and keepers by manager. A finished season shows what was kept, from `keeper_selections`; the season being prepped shows contracts, voids and what-ifs |
| `POST /draft-prep/placeholder`, `POST /draft-prep/slot` | What-ifs — a keeper tried on a manager, a manager tried in an empty slot. **Session only**: nothing is written to the database and nobody else sees them, which is why neither needs a permission check |
| `GET /keepers` | Keeper selection: three phases, one keeper each |
| `GET /keepers/results` | Who was kept, by manager and keeper round. A finished season's rounds are **inferred** — `keeper_selections` records who and what it cost, never which round settled it — by the same rule the live page uses. The season being chosen reads contracts from `keeper_phase_plan` and results from approved `keeper_submissions` |
| `POST /keepers/plan` | Save plan (validates round conflicts, refuses to save a conflict) |
| `POST /keepers/submit` | Submit one phase |
| `POST /keepers/void-submit` | Submit voids (writes and confirms in one step) |
| `GET/POST /profile`, `POST /profile/details`, `POST /profile/email` | Your own name, surname, team name, email and sigil |
| `POST /keepers/forfeit` | Give up a keeper round rather than submit one |
| `GET /draft-results` | The board as it was drafted, any season |
| `GET /assembly` | Open deliberations: the four honours, the ballot as it stands now, and when the assembly rises |
| `GET /assembly/proclamations` | What past assemblies decided |
| `GET /calendar` | The shape of a league year: the draft, week one, the keeper rounds, the deadline, the assembly, and every week with its dates. Reads the tables that enforce those dates rather than holding copies; the arithmetic is its own |

### Admin (gated on `is_admin`)
| Route | Purpose |
|---|---|
| `GET/POST /admin/scores` | Weekly score entry, round auto-selected from week number |
| `GET /admin/keepers` | Windows, review queue, voids, resolution preview |
| `POST /admin/keepers/windows` | Save window dates |
| `POST /admin/keepers/resolve` | Resolve a phase (preview first) |
| `POST /admin/keepers/review` | Approve, or reject-and-reopen |
| `GET /admin/keepers/edit/{sid}`, `POST /admin/keepers/edit` | Override a submission |
| `POST /admin/keepers/void` | Cancel, reopen, or add a void |
| `POST /admin/keepers/reset` | Reset one manager or a whole season |
| `GET /admin/rivals`, `POST /admin/rivals/generate`, `POST /admin/rivals/set` | Rivalries |
| `GET /admin/schedule`, `POST /admin/schedule/save` | Schedule generation |
| `GET/POST /admin/owners` | Owners: team name, colour and initials in one pass, plus add an owner |
| `POST /admin/owners/new` | Add an owner. Deliberately does **not** write a `teams` row — that is step two of season setup, where the team-count invariant is visible |
| `POST /admin/draft-order/set` | Override one slot |
| `GET/POST /admin/owners/{id}` | One owner: name, team, email, admin, retired, sigil |
| `GET /admin/season-setup` | The create-season checklist. Opens on the first season with something outstanding, and on next year when there is none |
| `POST /admin/season-setup/season` | Step one: the `seasons` row, counts and the three dates |
| `POST /admin/season-setup/dates` | The three dates of a season that exists. The only part of step one that stays editable |
| `POST /admin/season-setup/teams` | Step two: `teams` rows for the year |
| `GET/POST /admin/adp` | Paste a ranking → `player_adp`. Preview, then write |
| `GET/POST /admin/draft` | Paste draft results → `players` + `draft_picks` |
| `GET/POST /admin/rosters` | Paste end-of-season rosters. Reconciles against the transaction record **before** writing, per manager |
| `GET/POST /admin/transactions` | Paste adds, drops and trades → `transactions` |
| `GET /admin/summaries` | One account at a time: read it, publish it, discard it. Opens on what wants doing rather than always the preview |
| `POST /admin/summaries/generate` | Write one now, on the request thread |
| `POST /admin/summaries/publish`, `POST /admin/summaries/discard` | Put one in front of the league, or throw it away |
| `POST /admin/scores/summary` | Write the week's account again, from the page the scores were entered on |
| `GET /admin/crests` | Assembly admin: call one, watch the ballot, rise it, proclaim what it decided |
| `POST /admin/crests/poll`, `POST /admin/crests/proclaim`, `POST /admin/crests/revoke` | Open or rise an assembly, write the winners as grants, take one back |

### Not a person

| Route | Purpose |
|---|---|
| `POST /tasks/summaries` | Starts whatever week's account is due a retry. Guarded by `TASKS_TOKEN` rather than a session, because there is nobody signed in. A GitHub Action asks every five minutes and is throttled to roughly one run in seven hours, so this is a backstop; the clock is `summary_clock` in-process |
| `GET /health-check-tail` | A marker at the bottom of `main.py`. If it answers, every route above it was registered — which is the cheapest way to catch a file that stopped short |

---

## 8. Front end conventions

**Theme.** Westeros. A pale stone panel on a dark iron ground, a double gold
hairline capping each page, **Cinzel** for display headings, Georgia for prose
asides, sans for controls. Gold is the only accent.

It was previously a construction-site mashup — hazard tape and corner rivets —
which was removed wholesale. The divider is now drawn by `.page-head::before`
rather than by a `<div class="tape">` in every template.

**Tokens.** Everything styles through `:root`: colour, a type scale (`--t-xs`
through `--t-lg`), a spacing scale (`--s1`–`--s6`), and structure (`--rule`,
`--frame`, `--shadow`). Restyling means editing `:root`, not hunting the file.

**One definition per selector.** The file previously had 29 selectors defined
more than once, including a hundred byte-identical duplicated lines and four
`.settled` rules with three different values. Variations are modifier classes.
Page-specific components are namespaced; a generic class name is a collision
waiting to happen.

**Responsive.** One `@media (max-width: 48rem)` block. Spacing steps down
through the tokens, wide tables scroll inside themselves rather than stretching
the document, and the nav drops its hover submenus — hover does not exist on
touch, and every submenu destination is reachable from the page its parent links
to.

**Fonts.** Cinzel from `fonts.googleapis.com` with `display=swap`, so text
paints in Georgia immediately and swaps when the font arrives. A `<link>`, not a
build step.

**Cache busting.** `static_url()` appends the file's mtime as a query string, so
CSS and JS changes appear without a hard refresh.

**Messages.** `app.js` reads `?msg=` or `?error=` from the URL, shows a bottom
toast (success fades after 4.5s, errors stay until dismissed), strips the params
from the URL, and restores scroll position across form posts.

**No nested forms.** Multiple submit actions on one form use `formaction` on the
button.

---

## 9. Known gaps and next steps

Agreed work that is not built lives in **`docs/backlog.md`**, one numbered
item per change. This section is what is wrong or missing in what does
exist.

**Loose ends**
- Branch protection on `main` is not enabled
- The second contributor has not been invited yet

**Not built**
- **Trades and waivers on the season page** — data is loaded, needs a view and a template
- **Create-season checklist** (`docs/features/season-setup.md`) — every step
  needed to stand up the next league year, in dependency order. **Adding an
  owner to a season gets built there**, not on `/admin/owners`: the rivalry
  and schedule generators both need an even entrant count, and the checklist
  is where that invariant is visible against `seasons.team_count`.

**Known rough edges**
- **`seasons` and `teams` rows have no UI at all.** Both have only ever been
  written by migrations `005` and `009`. A new season currently needs hand-written
  SQL before any admin page will work on it. See the create-season checklist
  above, and the admin imports in the backlog.
- Admin overrides deliberately do **not** validate a round against the
  manager's other phases, so an admin can create a duplicate round. It is
  visible in the Settled table but nothing blocks it.
- Reopening a keeper submission after its phase has resolved leaves the owner
  unable to resubmit, since the window is closed.
- A tie in a placement game would give both teams the lower position.
- **Playoff qualification is not computed.** `made_playoffs` is observed from
  the games that were actually played, not derived from the seeding rule on
  `/rules` (top two bye, 3rd and 4th on record, last two on points for). The
  commissioner works the bracket out and enters it; nothing checks it.

---

## 10. Gotchas worth knowing

**Render `no-server`.** A plain-text `Not Found` with header
`x-render-routing: no-server` means the free instance is asleep or routing has
not registered. It is never an application error. Wait, retry, or do a
**Clear build cache & deploy**. `x-render-origin-server: uvicorn` confirms a
response actually came from the app. Cold starts can take **50 seconds or more**.

**Neon pooling.** Migrations and multi-statement scripts use
`DATABASE_URL_DIRECT`. The pooled connection runs PgBouncer in transaction mode.

**The app keeps its connections.** `get_db()` hands out a connection from a
`psycopg_pool.ConnectionPool` rather than dialling Neon each time. It used to
open a new one per request, and that was the whole of the site's latency:
measured from a dev machine, opening a connection cost **2.6 seconds** cold
and **17.7 seconds** when several were opened back to back, while the queries
behind the busiest page cost 69ms and a trivial one 47ms. Every page took
about three seconds and all but a few hundred milliseconds of it was the
handshake. With the pool, `/health` went from 2,720ms to **207ms** and
`/draft-prep` from 3,051ms to **703ms**.

Three things about it matter:

- It is built on **first use, not at import**. This mattered most on the free
  tier, where a pool that blocked startup would turn every wake from idle
  into a failed boot rather than one slow request. It still protects the
  first boot after a deploy.
- `check=ConnectionPool.check_connection` is **not optional**. Neon drops idle
  connections and the instance sleeps, so a pooled connection can be dead when
  it is next handed out. Without the check, the first request after a quiet
  spell raises `OperationalError` — a 500 for whoever arrives first. With it,
  that request is merely slow. Both halves of that were measured.
- `max_size` is **4**. Twelve people on one instance need far fewer than
  twelve, and Neon counts connections. Twelve simultaneous requests against
  four were served without deadlock, the slowest in 2.5 seconds.

**PowerShell.** `>` redirection writes UTF-16, which Git treats as binary — use
`| Set-Content -Encoding utf8`. Here-strings need `@'` last on its line and `'@`
first on its line. PowerShell has **no triple-quoted strings**. `.Replace()`
fails **silently** when the pattern does not match, so always verify with
`Select-String` afterwards.

**Tables on a phone.** Inside `@media (max-width: 48rem)`, `.page table`
already gives every table in a `.page` `display: block; overflow-x: auto;
white-space: nowrap`, so a wide table scrolls inside itself and never pushes
the document sideways. `.scroller` is **not** baseline overflow protection: it
is the opt-in for the frozen-first-column treatment, and the blanket rule
exempts it so the two do not nest. A table outside one is not thereby broken.
What the blanket rule *does* cause is a **cut last column** -- `nowrap` holds
every cell on one line, so columns to the right go off the edge with nothing
to signal it. That is what to look for at 390px, not page overflow. `/keepers`
had it in both tables, and in one it left a bare unlabelled checkbox as the
only visible part of a control the commissioner has to undo.

**Measuring a page at phone width.** Chrome will not open a window narrower
than about 500px on Windows, so size a same-origin **iframe** to 390x844 and
measure inside it -- the media queries evaluate against the iframe's own
viewport. `documentElement.scrollWidth - clientWidth` is page overflow;
`table.scrollWidth - table.clientWidth` is what a table is hiding. It works
headless via `--dump-dom` when the browser extension is not connected. For a
page behind sign-in, sign the session cookie directly rather than typing an
address into the form. Use a fresh `--user-data-dir` each run: `static_url`
stamps `?v=` from the file's mtime, so an edited stylesheet keeps the old URL
and Chrome serves the cached copy.

**`.gitattributes`** normalises line endings to LF. Without it, Windows CRLF
produces phantom diffs and breaks on Render's Linux boxes.

**Encoding.** Yahoo exports contain curly apostrophes (U+2019) and private-use
characters (U+E000–U+F8FF). Every importer strips both. Team names in the
database use straight apostrophes.

**Name matching.** Player names are normalised by lowercasing, stripping
punctuation, and removing suffixes (Jr, Sr, II, III, IV, V) before comparison.
Defences match on the team nickname.

**FantasyPros ADP** is in `round.pick` format in one column and a plain rank in
another. The rank column is what is imported, by explicit choice. The two
disagree by up to a full round.

**Keeper selections vs rosters.** Selections record who kept a player at the
draft; rosters record who finished the season with them. Eligibility uses
**rosters**. Getting this wrong would have offered Nico Collins to the wrong
manager.
