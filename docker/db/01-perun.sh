#!/bin/sh
# Faz o que os papéis cesnet.postgresql e perun_docker_server fazem no host:
# usuário e banco "perun", esquema "perun", extensões e as tabelas do postgres.sql da versão do Perun.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" <<SQL
CREATE ROLE perun LOGIN PASSWORD '${PERUN_DB_PASSWORD}' NOSUPERUSER NOCREATEDB;
CREATE DATABASE perun OWNER perun ENCODING 'UTF8';
SQL
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname perun <<SQL
CREATE SCHEMA perun AUTHORIZATION perun;
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
SQL
PGPASSWORD="$PERUN_DB_PASSWORD" psql -v ON_ERROR_STOP=1 --username perun --dbname perun -f /perun-sql/postgres.sql
