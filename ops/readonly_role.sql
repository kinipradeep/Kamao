-- Read-only role for the private research service (news, filings, events). Run once:
--   docker compose exec -T db psql -U invplat invplat < ops/readonly_role.sql
CREATE ROLE kamao_ro LOGIN PASSWORD 'CHANGE_ME';
GRANT CONNECT ON DATABASE invplat TO kamao_ro;
GRANT USAGE ON SCHEMA public TO kamao_ro;
GRANT SELECT ON companies, filings, events, news, summaries, people, board_roles, financials, shareholding,
  agent_runs, feed_docs, deals TO kamao_ro;
-- deliberately NOT granted: users, consents, watchlist, auth_attempts (public users' personal data)
