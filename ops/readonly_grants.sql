-- What the private research service may read from the public-facts database. Applied on every install and update.
-- A new table that research_private reads must be added here (tests/test_deploy.py checks).
-- Deliberately NOT granted: users, consents, watchlist, auth_attempts (public users' personal data)
GRANT CONNECT ON DATABASE invplat TO kamao_ro;
GRANT USAGE ON SCHEMA public TO kamao_ro;
GRANT SELECT ON companies, filings, events, news, summaries, people, board_roles, financials, shareholding,
  agent_runs, feed_docs, deals TO kamao_ro;
