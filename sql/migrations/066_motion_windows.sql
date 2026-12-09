-- One voting window for all of an off-season's rule changes, not one per
-- motion.
--
-- Migration 065 gave every motion its own opens_at and closes_at, which is
-- how the honours ballot is not shaped and is not how the league works
-- either. Rule changes are put to the assembly together: the window is open,
-- the motions in it are voted on, and it rises. A date per motion invited
-- twelve managers to keep track of five deadlines, and it made the one rule
-- that matters -- that rule voting cannot overlap the honours assembly --
-- a comparison against N moving targets rather than one.
--
-- So the timing, and the quorum with it, move up a level. motion_polls is
-- the same shape as crest_polls on purpose: poll_state() already answers
-- "where is this vote" for any row with opens_at, closes_at and closed_at,
-- and it should answer it here too rather than gain a second definition.
--
-- Safe to restructure rather than migrate: all three tables are empty. The
-- feature shipped days ago and nothing has been put to the league yet.
create table motion_polls (
    poll_id          integer generated always as identity primary key,

    -- The season the changes take effect from, which is also what makes a
    -- window unique: there is one rule-change window per off-season. The
    -- latest season played plus one, set when the window is opened. No
    -- foreign key to seasons, because that row usually does not exist yet.
    effective_season integer not null unique,

    -- At least this many must vote before a motion in this window can
    -- carry. Stored rather than a constant in code so a past window still
    -- reads correctly if the league ever changes the quorum -- which it
    -- would do by motion. One threshold for every motion in the window.
    quorum           integer not null default 8 check (quorum > 0),

    opens_at         timestamptz not null,
    closes_at        timestamptz not null check (closes_at > opens_at),
    -- Set only by Rise it now. poll_state also rises on closes_at, so a null
    -- here does not mean the window is still sitting.
    closed_at        timestamptz,

    opened_by        integer not null references owners (owner_id),
    opened_at        timestamptz not null default now()
);

-- Motions lose their clock and their quorum to the window above, and their
-- effective_season with them -- it was the same number on every motion in a
-- window, which is a column waiting to disagree with itself.
alter table motions drop column opens_at;
alter table motions drop column closes_at;
alter table motions drop column closed_at;
alter table motions drop column quorum;
alter table motions drop column effective_season;

alter table motions
    add column poll_id integer not null
        references motion_polls (poll_id) on delete cascade;

-- The target of the foreign key on motion_votes below. motion_id is already
-- unique on its own; this pair is what lets a vote be tied to both a motion
-- and that motion's window in one constraint.
alter table motions add constraint motions_in_poll unique (motion_id, poll_id);

create index motions_of_poll on motions (poll_id);

-- Who may vote in this window: the managers with a teams row in the season
-- just played, snapshotted when the window opens. One electorate for the
-- whole window rather than one per motion, which is what "the assembly is
-- sitting" has always meant.
drop table motion_votes;
drop table motion_electors;

create table motion_electors (
    poll_id  integer not null references motion_polls (poll_id) on delete cascade,
    owner_id integer not null references owners (owner_id),
    primary key (poll_id, owner_id)
);

-- One row per manager per motion. Votes stay per motion -- each is decided
-- on its own merits -- while the window decides when any of them can be
-- cast.
--
-- Two composite foreign keys, and between them they make a wrong vote
-- impossible rather than merely unlikely. The first ties the vote to the
-- window its motion actually belongs to, so poll_id here cannot drift from
-- motions.poll_id. The second is the one migration 065 was written for:
-- only an elector of that window may vote, enforced by the database instead
-- of by a check some future route forgets.
create table motion_votes (
    motion_id integer not null,
    poll_id   integer not null,
    owner_id  integer not null,
    choice    text not null check (choice in ('for', 'against', 'abstain')),
    cast_at   timestamptz not null default now(),
    primary key (motion_id, owner_id),
    foreign key (motion_id, poll_id)
        references motions (motion_id, poll_id) on delete cascade,
    foreign key (poll_id, owner_id)
        references motion_electors (poll_id, owner_id) on delete cascade
);
