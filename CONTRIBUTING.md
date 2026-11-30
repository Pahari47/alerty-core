# Contributing

Open a pull request from a fork. This repository does not take direct branches, and only the maintainer can push to or merge `main`.

## Before you start

Follow the README and run `pytest`. Postgres from `docker compose up -d postgres` has to be running.

## Pull requests

1. Fork the repository.
2. Create the branch on your fork.
3. Open a pull request into `main`.
4. Say what behavior changed and how you checked it.

Add or update a test when you change behavior. Schema changes are Alembic revisions.

## Secrets

Do not commit `.env`, tokens, passwords, or host configuration. Copy `.env.example` and keep the real values local.

If you find a secret in the repository, do not open a public issue. Contact the maintainer in private.
