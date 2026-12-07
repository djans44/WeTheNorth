-- A fourth door: the app's own clock.
--
-- Migration 063 split the schedule-driven callers into 'task' (a clock
-- outside the app) and 'traffic' (a page request that found work). Both were
-- shapes forced by Render's free tier, where the process does not survive
-- fifteen idle minutes and so cannot hold a clock of its own. Every attempt
-- to borrow one from elsewhere failed differently: a GitHub Action throttled
-- to a run every seven hours, and a cron service whose thirty-second timeout
-- could not outlast a thirty-three-second cold start.
--
-- The service is now on a paid instance and stays up, so the clock moves
-- inside: a thread that looks for due work and calls the same
-- run_due_summaries as the other three doors. 'clock' is that thread.
--
-- 'task' and 'traffic' stay legal. The GitHub Action still posts and the
-- traffic sweep still runs, both now as backstops rather than the mechanism
-- -- a thread that dies silently would otherwise stop the ladder for good,
-- and the point of keeping them is that they cost nothing while being wrong
-- about nothing.
alter table summary_attempts
    drop constraint summary_attempts_source_known;

alter table summary_attempts
    add constraint summary_attempts_source_known
        check (source in ('schedule', 'scores', 'summaries',
                          'task', 'traffic', 'clock'));
