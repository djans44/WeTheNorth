-- Rule changes put to the assembly.
--
-- An admin tables a motion, the managers vote For, Against or Abstain, and
-- the result is recorded and proclaimed. A carried motion is a decision, not
-- a code change: the site records that the league adopted it and from which
-- season, and the rules text and any code enforcing the old rule are updated
-- by hand afterwards. See docs/features/rule-changes.md.
--
-- Three tables rather than one because the electorate is a fact about a
-- moment, not about the league. It is snapshotted when a motion opens, so
-- setting up next season's teams halfway through a vote cannot change who
-- may vote in it.
--
-- The spec was written against `serial` and `int`. These use identity
-- columns and `integer`, which is what the migrations since 050 use.
create table motions (
    motion_id        integer generated always as identity primary key,
    title            text not null,
    -- The proposed rule, as it would read once adopted. Frozen once the
    -- motion sits: a vote was cast against the words on screen, and editing
    -- them afterwards changes what people voted for.
    body             text not null,
    reason           text,
    -- Which anchor on /rules this touches. Exactly the seven entries in that
    -- page's .sectionnav, which is as many as the rail survives -- a carried
    -- motion shows as a note inside its section rather than as an eighth
    -- entry. Nullable: a motion need not name a section.
    rules_section    text,
    -- The latest season plus one, written when the motion is tabled. There
    -- is deliberately no foreign key to seasons: rule changes happen in the
    -- off-season and that row usually does not exist yet.
    effective_season integer not null,
    -- On the motion rather than a constant in code, so a past motion still
    -- reads correctly if the league ever changes the quorum -- which it
    -- would do by motion.
    quorum           integer not null default 8 check (quorum > 0),

    opens_at         timestamptz not null,
    closes_at        timestamptz not null check (closes_at > opens_at),
    tabled_by        integer not null references owners (owner_id),
    tabled_at        timestamptz not null default now(),
    -- Set only by Rise it now. poll_state() also rises a motion once
    -- closes_at passes, so a null here does not mean the motion still sits.
    closed_at        timestamptz,

    withdrawn_at     timestamptz,
    withdrawn_by     integer references owners (owner_id),

    -- Written when proclaimed, never before. The totals are copied here so
    -- the record does not depend on motion_votes staying untouched forever.
    outcome          text check (outcome in ('carried', 'defeated')),
    votes_for        integer,
    votes_against    integer,
    votes_abstain    integer,
    proclaimed_at    timestamptz,

    -- The rules text, and the code if the rule is enforced anywhere, have
    -- been brought into line. Until then /rules carries a gold note saying
    -- the section below it is out of date.
    written_in_at    timestamptz,
    written_in_by    integer references owners (owner_id),

    -- Withdrawn is one act, so both halves or neither.
    constraint motions_withdrawn_together
        check ((withdrawn_at is null) = (withdrawn_by is null)),
    -- Likewise proclaiming: an outcome with no counts, or counts with no
    -- outcome, would be a row that cannot be read.
    constraint motions_proclaimed_together
        check ((proclaimed_at is null)
               = (outcome is null and votes_for is null
                  and votes_against is null and votes_abstain is null)),
    constraint motions_written_in_together
        check ((written_in_at is null) = (written_in_by is null))
);

-- Who may vote, frozen at the moment the motion opened: the managers with a
-- teams row in the season just finished. Theo is retired and has no row, so
-- he has no vote; a manager joining next season does not vote on the changes
-- made before it.
create table motion_electors (
    motion_id integer not null references motions (motion_id) on delete cascade,
    owner_id  integer not null references owners (owner_id),
    primary key (motion_id, owner_id)
);

-- One row per manager who has spoken. A vote can be changed, or taken back
-- entirely by deleting the row, while the motion sits.
--
-- The composite foreign key is the point of this shape: "only electors vote"
-- becomes something the database refuses rather than a check a future route
-- can forget. There are already five call sites that must remember to
-- rebuild keeper_selections; this is one fewer thing of that kind.
create table motion_votes (
    motion_id integer not null,
    owner_id  integer not null,
    choice    text not null check (choice in ('for', 'against', 'abstain')),
    cast_at   timestamptz not null default now(),
    primary key (motion_id, owner_id),
    foreign key (motion_id, owner_id)
        references motion_electors (motion_id, owner_id) on delete cascade
);

-- The assembly page asks for whatever is sitting, every time it is drawn.
create index motions_window on motions (opens_at, closes_at);
