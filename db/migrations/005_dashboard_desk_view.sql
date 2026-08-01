-- DanOS 005: the desk view needs the account's own numbers.
--
-- 004 said "a table added later must not become readable by accident", and set
-- ALTER DEFAULT PRIVILEGES so that it wouldn't. That worked: /api/desk returned
-- a 500 with `permission denied for table equity` the first time it ran, which
-- is the correct behaviour and the reason this file has to exist rather than
-- the grant having quietly been there all along.
--
-- Two tables, both SELECT, both read by services/dashboard/src/.../sources.py:
--
--   equity  the broker's own balance/equity/drawdown samples. The desk P&L is
--           the delta across this series, NOT a sum over fills - fills are
--           unpaired, so adding them up measures money that changed hands
--           rather than money made.
--
--   fills   the execution blotter: what price we asked for, what we got, and
--           what it cost. Slippage is shown as a signed bias so a venue that
--           consistently fills us on the wrong side is distinguishable from
--           one that is merely noisy.
--
-- Still no INSERT, UPDATE or DELETE, and still nothing on mandates,
-- vault_audit, or anything else on the order path.

GRANT SELECT ON equity TO danos_dashboard;
GRANT SELECT ON fills  TO danos_dashboard;
