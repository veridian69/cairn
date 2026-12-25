<!-- Generated from Cairn's PostgreSQL provisioning constants. -->
# Provision a team PostgreSQL database for Cairn

Use a PostgreSQL 17 server with pgvector 0.8.7 available.
Keep `fsync`, `full_page_writes` and `synchronous_commit` on. Start from a
server without the three Cairn roles or the intended database. Run this
setup once as a PostgreSQL superuser. Use a verified TLS connection with
the site's CA for any remote login. The server must accept SCRAM logins
over TLS for the three Cairn roles from Cairn's host.

Before running the script, confirm that `pg_hba.conf` admits these roles
only to the Cairn database, or that the other databases do not grant
`CONNECT` to `PUBLIC`. Logins are cluster-wide. Revoking `PUBLIC` access
on the Cairn database has no effect on the others.

Save the complete block below as a script. From the maintenance database
`postgres`, run the script with PostgreSQL 17's `psql` using
`--no-psqlrc` and `--file`. Set the `database` psql variable with
`--set`. The new database
name may have up to 63 characters, starting with a lower-case ASCII
letter and followed by lower-case ASCII letters, digits or underscores.
When prompted, set a different password for each of the three roles.
Hand the owner and app passwords to the Cairn operator using the site's
credential channel.

PostgreSQL requires `CREATE DATABASE` to run outside a transaction. If
the script stops after that statement, for example on a mistyped password
confirmation, the roles and grants roll back together and the new database
remains, empty. Drop that database and run the script again: the script
refuses a database that already exists.

`cairn store migrate` and `cairn serve` both check stored defaults. In the
Cairn database, they refuse default privileges defined for `cairn_owner`,
`cairn_app` or `cairn_backup`, or granting to any of those roles or `PUBLIC`.
The codes are `default_privileges_present` for migrate and
`store_default_privileges` for serve.

Both commands check stored settings for `cairn_app` or all roles, in the
Cairn database or across databases, including `ALTER DATABASE` settings.
They refuse any stored default for `search_path`,
`default_transaction_isolation`, `statement_timeout`, `lock_timeout`,
`idle_in_transaction_session_timeout`. For the remaining pinned settings,
any stored default must match its pin (`synchronous_commit` must be `on`,
`client_encoding` must be `UTF8`, `standard_conforming_strings` must be
`on`, `session_replication_role` must be `origin`,
`default_transaction_read_only` must be `off`). A stored default for `jit`
is not checked: Cairn turns it off in its own transactions, and other
sessions keep the server's setting.
The codes are `role_defaults_present` for migrate and `store_role_defaults`
for serve.

Before any DDL, migrate also requires both the login and effective role to
be `cairn_owner` (`migration_role_mismatch`) and the effective replication
mode to be `origin` (`session_settings_unsafe`).

```sql
\set ON_ERROR_STOP on
SELECT :'database'::text COLLATE "C" ~ '^[a-z][a-z0-9_]{0,62}$'
       AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_database WHERE datname::text = :'database')
       AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname IN ('cairn_owner', 'cairn_app', 'cairn_backup'))
       AS cairn_target_available \gset
\if :cairn_target_available
\else
DO $$ BEGIN RAISE EXCEPTION 'Cairn preflight refused: invalid database name, existing database or existing role'; END; $$;
\endif
CREATE DATABASE :"database" TEMPLATE template0 ENCODING 'UTF8'
    LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C';
\connect :database
SELECT pg_catalog.current_database()::text = :'database' AS cairn_target_connected \gset
\if :cairn_target_connected
\else
DO $$ BEGIN RAISE EXCEPTION 'Connected to the wrong Cairn database'; END; $$;
\endif
BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_duration = off;
SET LOCAL log_min_duration_statement = -1;
SET LOCAL log_min_duration_sample = -1;
SET LOCAL log_statement_sample_rate = 0;
SET LOCAL log_transaction_sample_rate = 0;
SET LOCAL log_min_error_statement = 'panic';
SET LOCAL debug_print_parse = off;
SET LOCAL debug_print_rewritten = off;
SET LOCAL debug_print_plan = off;
SET LOCAL password_encryption = 'scram-sha-256';
CREATE ROLE "cairn_owner" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE ROLE "cairn_app" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE ROLE "cairn_backup" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
\password cairn_owner
\password cairn_app
\password cairn_backup
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA cairn_vector;
CREATE EXTENSION vector WITH SCHEMA cairn_vector VERSION '0.8.7';
GRANT USAGE ON SCHEMA cairn_vector TO "cairn_owner", "cairn_app", "cairn_backup";
REVOKE ALL ON DATABASE :"database" FROM PUBLIC;
GRANT CONNECT, CREATE ON DATABASE :"database" TO "cairn_owner";
GRANT CONNECT ON DATABASE :"database" TO "cairn_app";
GRANT CONNECT ON DATABASE :"database" TO "cairn_backup";
COMMIT;
```

Provide the operator with the database endpoint, the database name and
the CA certificate; the operator puts them in the `store:` block of the
Cairn configuration, described in `postgres-store.md` beside this
document. The
Cairn configuration uses the application role for serving. With the owner
password file, the operator runs `cairn store migrate` with `--config`
and `--owner-password-file` to initialise the two Cairn schemas and apply
their grants. Use absolute paths for the files. The operator then runs
`cairn serve` with the same `--config`. Keep the backup password with the
backup operator.
