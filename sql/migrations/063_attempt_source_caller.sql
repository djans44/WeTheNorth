-- Tell the two schedule-driven callers apart.
--
-- summary_attempts.source records which door an attempt came through, and it
-- has answered that well for the two human doors: 'scores' is an admin
-- entering results, 'summaries' is somebody pressing retry. The third value,
-- 'schedule', covers everything driven by a clock -- and there are two such
-- clocks, which it cannot distinguish.
--
-- That mattered on 7 December. Weekly accounts had been failing at midday
-- and landing in the evening, and the question was which clock had been
-- doing the landing: the GitHub Action posting to /tasks/summaries, or the
-- traffic sweep in the middleware. Both call run_due_summaries, both record
-- 'schedule', and the table could not say. The answer would have decided
-- whether the Action was worth keeping; instead it was guesswork.
--
-- So: 'task' for a clock outside the app, 'traffic' for a page request that
-- happened to find work. 'schedule' stays legal rather than being backfilled
-- to one of them, because the rows that carry it are precisely the rows whose
-- caller is unknowable -- rewriting them would invent a fact. Read 'schedule'
-- as "a clock, before this distinction existed".
alter table summary_attempts
    drop constraint summary_attempts_source_known;

alter table summary_attempts
    add constraint summary_attempts_source_known
        check (source in ('schedule', 'scores', 'summaries', 'task', 'traffic'));
