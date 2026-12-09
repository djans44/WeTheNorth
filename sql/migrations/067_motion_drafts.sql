-- A motion can exist before there is a vote to put it in.
--
-- Migration 066 tied every motion to a window, which made the window the
-- first thing that had to exist and the motion the second. That is the wrong
-- way round for how this is actually used: suggestions are gathered off the
-- site across a season and typed in as they arrive, months before anybody
-- calls the off-season vote. The admin page refused them until a window
-- existed, so the only way to keep a motion was to not keep it.
--
-- A null poll_id is a draft: entered, reviewed, edited, and put to the
-- league when the vote is called. It is not a state column, because the
-- absence of a window is already the fact -- a draft is a motion that has
-- not been put anywhere, and a second column saying so could disagree.
alter table motions alter column poll_id drop not null;

-- motion_votes.poll_id stays not null, so the composite foreign key to
-- (motion_id, poll_id) can still only match a motion that is actually in a
-- window. A draft cannot be voted on because there is nothing to match.
--
-- A draft is discarded by deleting it rather than withdrawing it. Withdrawn
-- means the league was asked and then it was taken away, which is a thing
-- the proclamations record; a draft nobody was ever shown is not part of
-- that record, and decided_motions joins motion_polls so it could not
-- appear there anyway.
comment on column motions.poll_id is
    'The voting window this motion is in. Null means a draft: entered and '
    'editable, not yet put to the league.';
