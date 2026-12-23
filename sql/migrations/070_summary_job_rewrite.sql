-- A job that is allowed to write over an account that already exists.
--
-- The retry ladder refuses to claim a week that has a summary, which is
-- right almost always: scores get corrected, and without it an afternoon of
-- fixing a typo would write twelve accounts of the same six games.
--
-- It is wrong for one case. An admin pressing the button on a week that
-- already has an account is asking for a new one on purpose, and if that
-- call fails the ladder should carry on asking -- the whole point of the
-- ladder. Instead note_failed_attempt saw a summary sitting there, took the
-- failure to be about nothing, and scheduled no retry. That is what happened
-- to week 15 of 2026 on 22 December: two failures recorded against a
-- published account, next_try_at left null, nothing tried again.
--
-- So the job carries the intent. `rewrite` means somebody asked for this one
-- knowing there was already an account, and the claim lets it through.
-- Cleared when a write finally lands, because the next failure on this week
-- is a different question.
--
-- A rewrite replaces the draft and leaves anything published alone -- see
-- write_summary and the unique index in migration 045. One draft and one
-- published per thing written about is the whole allowance, so this cannot
-- quietly overwrite what the league has already read.
alter table summary_jobs
    add column rewrite boolean not null default false;

comment on column summary_jobs.rewrite is
    'An account was already written and somebody asked for another anyway. '
    'Lets claim_summary_jobs past the guard that would otherwise treat the '
    'week as finished.';
