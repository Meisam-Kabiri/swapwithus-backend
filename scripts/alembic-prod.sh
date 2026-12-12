#!/bin/bash
# Run Alembic against Google Cloud SQL production database.
# The database settings come from .env (alembic/env.py reads it).

echo "☁️  Running Alembic against PRODUCTION Google Cloud SQL"
alembic "$@"
