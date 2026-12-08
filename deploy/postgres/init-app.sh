#!/bin/sh
set -eu
# Application owns its schema, but is not a PostgreSQL superuser.
APP_DB_PASSWORD="$(cat /run/secrets/database_password)"
export APP_DB_PASSWORD
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password APP_DB_PASSWORD
CREATE ROLE pulkovo LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
ALTER DATABASE pulkovo OWNER TO pulkovo;
REVOKE ALL ON DATABASE pulkovo FROM PUBLIC;
GRANT CONNECT ON DATABASE pulkovo TO pulkovo;
ALTER SCHEMA public OWNER TO pulkovo;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL
unset APP_DB_PASSWORD
