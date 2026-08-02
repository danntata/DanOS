-- DanOS 008: the Overview reads two more tables.
--
-- DESIGN.md §4 asks the Overview to answer, in order: what do I own, is it
-- alive, what is it about to do, and how close am I to being allowed real
-- money. The last two needed tables the dashboard role could not see:
--
--   mandates          the drawdown CEILING. The Overview shows drawdown as a
--                     fraction of the cap, because the cap is what demotes the
--                     desk - distance to a number the desk does not use would
--                     be reassuring and wrong.
--
--   desk_assessment   the desk's OWN promotion judgement. Rendered, never
--                     recomputed: a second copy of the gate logic in the web
--                     tier could show "ready" on evidence the desk refused.
--
-- Found the same way 005 was - a 500 with "permission denied for table
-- desk_assessment" the first time the panel loaded. That is 004's
-- ALTER DEFAULT PRIVILEGES working exactly as intended, and the reason each of
-- these grants is a deliberate line rather than a wildcard.
--
-- Still SELECT only. The dashboard has no mutating route and a test walks the
-- route table to keep it that way; this is the lock underneath that promise.

GRANT SELECT ON mandates        TO danos_dashboard;
GRANT SELECT ON desk_assessment TO danos_dashboard;
