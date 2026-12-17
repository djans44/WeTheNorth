-- Favoured by the Gods asks for a close game as well as a shortfall.
--
-- It was "won a game despite scoring under their own projection", with no
-- floor on the shortfall, which put it out 14 to 32 times a season. Twice as
-- often in 2022 as in 2023 under the same rule, so it meant something
-- different depending on the year -- and the week 13 account of 2026 said so
-- in as many words, calling it too common to earn a raised brow.
--
-- Now: ten per cent under its own projection, and won by no more than
-- fifteen. Three to eight a season across 2022-2026, about one a fortnight.
-- The close-game half is what makes it luck rather than a mismatch --
-- underperforming by twenty and winning by fifty is not a near miss.
--
-- The description is what /crests shows under the shield, so it is the rule
-- as the league reads it and has to say both halves. The thresholds
-- themselves live in app/crests.py, where every threshold lives so they can
-- be argued with in one place.
update crests
   set description = 'Won by fifteen or fewer despite scoring ten per cent '
                     'or more under their own projection.'
 where code = 'lucky_win';
