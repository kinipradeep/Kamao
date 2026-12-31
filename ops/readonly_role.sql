-- Manual setup only (the installer does this itself): the research service's read-only role. Run once, then the grants:
--   docker compose exec -T db psql -U invplat invplat < ops/readonly_role.sql
--   docker compose exec -T db psql -U invplat invplat < ops/readonly_grants.sql
CREATE ROLE kamao_ro LOGIN PASSWORD 'CHANGE_ME';
