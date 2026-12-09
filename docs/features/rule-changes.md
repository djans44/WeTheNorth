# Feature: Rule changes put to the assembly

**Built, December 2026**, in five commits from `ff37a32` to `8a38345`. An
admin puts a proposed rule change before the league, the managers vote for or
against it, and the result is recorded and proclaimed. A carried change is a
decision, not a code change: the site records that the league adopted it and
from which season, and the rules page and any code that enforces the old rule
are updated by hand afterwards.

### Where the build differs from what is written below

Read the rest as the design, not as a description of the code. These are the
places they part company.

- **A motion can exist before there is a vote to put it in.** `poll_id` is
  nullable and a null one is a draft: written down, reviewed, edited, and put
  to the league when the vote is called. The Flow below starts at "an admin
  tables a motion on /admin/motions ... and the voting window", which had the
  window existing first; in practice suggestions arrive off the site across a
  season and get typed in as they come, months before anybody calls the
  off-season vote. Migration 067. A draft is **discarded by deleting it**,
  not withdrawn -- withdrawn means the league was asked and then it was taken
  away, which the proclamations record, and a draft nobody saw is not part of
  that record.
- **One voting window for all of an off-season's rule changes**, not a
  window per motion. This is the biggest departure and it reaches the schema:
  `motion_polls` holds `opens_at`, `closes_at`, `closed_at` and `quorum`, one
  row per off-season keyed by a unique `effective_season`, and `motions` keep
  only what they say. A date per motion asked twelve managers to track five
  deadlines, and made the no-overlap rule below a comparison against as many
  moving targets as there were motions. Migration 066.
- **The vote cannot be called until the next season exists.** The
  rule-change vote is where that season begins, so its `seasons` row has to
  be there, with a `week_one_sunday` on it -- which is also what says when
  the vote must rise by. The Off-season section below says that if the next
  season's row does not exist "the off-season has no end, which is fine".
  It is not fine: it means there is no vote to be held yet. Both cases are
  refused and say which is missing, and the form is hidden rather than shown
  and broken.
- **Rule voting may not overlap the honours assembly**, refused when the
  window is opened. The two were always meant to be sequential -- the
  honours vote closes as the season ends and rule voting cannot open until
  the championship is scored -- which is why they can share `/assembly`
  without two deadlines appearing under one heading. `assembly_clash` makes
  it a rule rather than a convention.
- **`motion_votes` carries `poll_id`** and has two composite foreign keys.
  One ties a vote to the window its motion belongs to, so the two cannot
  drift; the other is what 065 was written for, that only an elector may
  vote. Between them a wrong vote is impossible rather than merely unlikely.
- **The electorate is snapshotted on the first read after the window opens**,
  which the Schema section below left as a choice. It had to be: a motion
  also opens by its own clock, because `poll_state` sits and rises on the
  dates with nobody present, so one that opened at nine on a Sunday would
  otherwise sit with an empty electorate and refuse every vote. One
  electorate per window, not per motion.
  `ensure_motion_electors` is idempotent and the rows are their own flag.
- **The off-season keys off the latest *scored championship*, not
  `max(season_year)`.** Those differ exactly when it matters: setting next
  season up creates its row mid-off-season, and taking the highest year then
  demands a championship a year away and refuses every motion during the one
  window motions are for. `offseason_bounds` returns
  `(begun, ends_at, played)`.
- **Being past the off-season is refused separately** from closing too late.
  "Rise before week one of 2026, which is Sun 13 Sep" reads as a scheduling
  nit when the real answer is that the window is spent.
- **Five verbs, one route.** `POST /admin/motions/act` takes `open`,
  `withdraw`, `rise`, `proclaim` and `written-in` on an `action` field,
  rather than a route each. Every branch asks `motion_state`.
- **Withdrawn motions appear on the proclamations page.** The league was
  asked and then it was taken away, which is record rather than clutter.
- **The pointer line on `/rules` sits after `</header>`, not inside it.**
  That header is `position: sticky` and deliberately lost its lede, so a
  line inside is a line of screen surrendered on every scroll.
- **Two classes were added**, both namespaced: `.motion` for one motion on a
  page, and `.adoptednote` for the gold note on `/rules`. `.panel` was not
  used -- `.page` is already the stone panel, and a name that general gets
  claimed by the next page that wants a box.
- **The DDL uses identity columns and `integer`**, not `serial` and `int`,
  matching the migrations since 050, and adds both-or-neither checks on the
  withdrawn, proclaimed and written-in column pairs.

## Decided by the league

These are settled. Do not revisit them without asking.

- **Admins only enter motions.** Suggestions are gathered off the site; an
  admin types them in. There is no manager-facing "suggest a rule" form.
- **Quorum of 8, then a majority of the votes that took a side.** The
  choices are For, Against and Abstain. All three count toward the quorum of
  8. Once it is met, the motion is carried if For beats Against; abstentions
  play no part in that second step. So 2 For, 1 Against and 5 Abstain is 8
  votes and carried, 2-1. A tie is defeated, including 0-0 with every vote
  an abstention. Fewer than 8 votes cast is defeated for want of a quorum,
  whatever the split. A manager who does not vote at all counts for nothing.
- **Managers never see names, and see nothing until it rises.** While a
  motion sits a manager sees only their own vote. Once it rises they see the
  totals -- For, Against, Abstain -- and never who voted which
  way. **Admins see who voted for what**, while it sits and afterwards.
- **Rule changes happen only in the off-season, and take effect the next
  season.** See Off-season below.

## Why it lives in the Assembly

The Assembly already is the place the league votes: its own nav heading, a
badge counting what a manager has not spoken on, open deliberations,
proclamations, and an admin page to call, watch, rise and proclaim. A rule
change is a second kind of business before the same body. Building a separate
"vote" page would give the league two places to look and two badges that can
disagree.

So: same nav heading, same badge, same `poll_state()` rule for whether
something is sitting, same proclamations page. The honours ballot and the
rule-change ballot are different tables because they are different shapes --
an honour picks one candidate from a list, a motion is for or against one
piece of text.

## Words

Keep to the house voice. A proposed change is a **motion**. It is **tabled**
(entered, not yet open), **sits** (open for votes), **rises** (closes), and is
**carried** or **defeated**. A withdrawn motion is **withdrawn**. Buttons
name the act: Table this motion, Open the vote, Rise it now, Withdraw,
Proclaim, Mark as written into the rules. The toast uses the same verb.

## Flow

1. **An admin tables a motion** on `/admin/motions`: a short title, the
   proposed rule text, an optional reason, which section of `/rules` it
   touches, and the voting window. A tabled motion is visible to admins only
   and can be edited freely.
2. **It sits** once `opens_at` passes. From that moment the text is frozen --
   a vote was cast against the words on screen, and changing them after the
   fact changes what people voted for. To change a sitting motion, withdraw
   it and table a new one.
3. **Managers vote** For, Against or Abstain on `/assembly`. A vote can be changed, or
   taken back entirely, while the motion sits.
4. **It rises** when `closes_at` passes, or early when an admin presses Rise
   it now.
5. **An admin proclaims it**, which writes the outcome from the count. The
   totals appear on `/assembly/proclamations`, and a carried motion appears
   on `/rules` (see The rules page).
6. **An admin marks it written in** once the rules text, and the code if the
   rule is enforced anywhere, have been updated.

## Who votes, and what counts

- **The electorate is the managers with a `teams` row in the season just
  finished**, snapshotted into `motion_electors` when the motion opens. Theo
  is retired and has no row, so he has no vote. A manager joining next season
  does not vote on the changes made before it. Snapshotting means setting up
  next season's teams mid-vote cannot shift who may vote.
- **The count:** `cast = for + against + abstain`. Carried when
  `cast >= quorum` and `for > against`. Otherwise defeated. The proclamation says which reason --
  "Defeated, 4 for and 4 against" reads differently from "Defeated, 6 votes
  cast, no quorum".
- **The quorum is stored on the motion** (`quorum`, default 8), not a constant
  in code, so a past motion still reads correctly if the league ever changes
  the quorum -- which it would do by motion.
- **Admins vote like anyone else.** Tabling a motion is not a vote for it.
  **Admins cannot vote on someone's behalf.** Keeper submission allows that;
  a vote does not.

## Off-season

A motion may only sit in the off-season, and always takes effect from the
next season.

- **The off-season** runs from the latest season's championship game having
  a score entered, to the next season's `week_one_sunday`. If the next
  season's row does not exist yet, the off-season has no end, which is fine.
- **Refused at tabling and at opening:** a window that opens before the
  championship is scored, or closes on or after the next season's week one.
  Say which, in the same refusal style the keeper windows use.
- **`effective_season` is not chosen.** It is the latest season plus one,
  written when the motion is tabled. The page shows it ("Takes effect from
  2027") but has no input for it. It has no foreign key to `seasons`, because
  that row usually will not exist yet.

## Early rising

Votes can be changed while a motion sits, so a count that is carried on
Tuesday can be defeated on Wednesday. Nothing is decided until it rises.

So: **Rise it now is offered whenever the motion sits, and its confirm prompt
states the current count** -- "For 4, Against 3, Abstain 2, 9 voted of 12. Rising now
carries it." The admin decides. Do not auto-rise.

## Schema

**Applied as migration 065.** The tables below exist; what follows them --
the pages, the voting, the badge -- does not. The DDL here was written
against `serial` and `int`; the migration uses identity columns and
`integer`, which is what the migrations since 050 use. It also adds
both-or-neither checks on the withdrawn, proclaimed and written-in pairs,
for the same reason `summary_attempts` has one: a half-written row is a row
that cannot be read.

```sql
create table motions (
  motion_id        serial primary key,
  title            text not null,
  body             text not null,          -- the proposed rule, as it would read
  reason           text,                   -- why, optional
  rules_section    text,                   -- anchor on /rules: league, playoffs, keepers, draft, rivalries, crests, joining
  effective_season int  not null,          -- latest season + 1, set at tabling; no FK, the row rarely exists yet
  quorum           int  not null default 8 check (quorum > 0),
  opens_at         timestamptz not null,
  closes_at        timestamptz not null check (closes_at > opens_at),
  tabled_by        int  not null references owners (owner_id),
  tabled_at        timestamptz not null default now(),
  closed_at        timestamptz,            -- set only by Rise it now; poll_state also rises on closes_at
  withdrawn_at     timestamptz,
  withdrawn_by     int references owners (owner_id),
  outcome          text check (outcome in ('carried', 'defeated')),  -- written when proclaimed
  votes_for        int,                    -- frozen at proclamation
  votes_against    int,
  votes_abstain    int,
  proclaimed_at    timestamptz,
  written_in_at    timestamptz,            -- rules page / code updated
  written_in_by    int references owners (owner_id)
);

create table motion_electors (
  motion_id int not null references motions (motion_id) on delete cascade,
  owner_id  int not null references owners (owner_id),
  primary key (motion_id, owner_id)
);

create table motion_votes (
  motion_id int not null,
  owner_id  int not null,
  choice    text not null check (choice in ('for', 'against', 'abstain')),
  cast_at   timestamptz not null default now(),
  primary key (motion_id, owner_id),
  foreign key (motion_id, owner_id)
    references motion_electors (motion_id, owner_id) on delete cascade
);
```

The composite foreign key on `motion_votes` makes "only electors vote" a
constraint rather than a check somebody can forget in one route.

`motion_electors` is written when the motion opens -- either by the admin
pressing Open the vote, or on first read after `opens_at`, whichever the code
finds simpler. Decide once and say so in a comment.

The totals are copied onto `motions` at proclamation so the record does not
depend on `motion_votes` staying untouched forever.

### State

Reuse `poll_state()`. It takes a row with `opens_at`, `closes_at` and
`closed_at` and does not care which table it came from. A withdrawn motion is
checked before calling it and is never sitting. Do not add a second function
that answers the same question.

### Keeping names away from managers

The secrecy rule is enforced in the query, not the template. The manager-
facing routes select `count(*) filter (where choice = 'for')` and the like,
plus the signed-in manager's own row, and nothing else from `motion_votes`.
Only `/admin/motions` selects `owner_id` alongside `choice`. A template that
is never handed the names cannot leak them by a stray loop.

## Pages

### `/assembly` -- open deliberations

Add a **Motions** section above the honours, because a rule change matters
more than a crest. Each sitting motion is a stone panel: title, the proposed
text in a `.decree` block, the reason under it, "Takes effect from 2027",
"Rises <date>", "Needs at least 8 votes, then more For than Against", and
three buttons,
with the manager's own vote shown as the selected one and a way to take it
back. **No running count.**

The page today is keyed on a season (`?season=`) because honours belong to a
season. Motions belong to the league. Show sitting motions regardless of
which season's honours are selected, so the season picker cannot hide a live
vote.

When nothing is sitting, the empty state says how rule changes reach the
league ("The commissioners put rule changes to the league here in the
off-season; the Assembly badge tells you when one is waiting") rather than
apologising.

### `/assembly/proclamations`

Add **Motions decided**: newest first, title, carried or defeated (and why,
if no quorum), For, Against, Abstain and how many voted of how many
electors, the
effective season, and whether it has been written into the rules yet. No
names.

### `/admin/motions`

Listed under the admin menu beside Assembly admin.

- Table a motion (the form above). Window entered in league time, the same
  pair of inputs the keeper windows use.
- Tabled: edit, Open the vote, Withdraw.
- Sitting: the count **with names** -- who voted For, Against and Abstain,
  and who has not voted, so an admin can chase the quorum. Rise it now, Withdraw.
- Risen: the same, plus Proclaim.
- Carried and proclaimed: Mark as written into the rules.
- A defeated or withdrawn motion is listed and does nothing more.

Withdraw on a sitting motion and Rise it now both confirm, on the button
(`data-confirm` on the button works since the `/admin/keepers` audit fixed
`app.js`).

### `/rules`

Do **not** add an eighth entry to the `.sectionnav` rail -- the backlog
records that it does not survive more than about seven.

Instead:

- A carried motion that is **not yet written in** shows as a gold note at the
  top of the section named by `rules_section`: "Adopted by the assembly on
  <date>, from 2027: <title>. The text below has not been updated yet."
  Linked to its proclamation.
- Once written in, the note goes away -- the rules text is now the record --
  and the proclamation keeps the history.
- One line under the page title: "Rules are changed by vote of the assembly
  in the off-season", linking to the proclamations.

### Nav badge

`nav_unvoted()` counts sitting assemblies a manager has not spoken at. Add
sitting motions where this manager is an elector and has no vote. One number,
not two badges.

## Edge cases

- **A manager not in the electorate** sees the motion but no buttons, with a
  line saying why.
- **Two motions can sit at once.** Each is independent.
- **Conflicting motions** (two that change the same rule different ways) are
  the admins' to avoid when tabling. Not enforced.
- **Editing after it opens** is refused with the reason, not silently ignored.
- **Proclaim is refused while it sits.** Ask `poll_state`, not `closed_at` --
  the `/admin/crests` audit found exactly this bug the first time.
