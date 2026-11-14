# Alertify API

FastAPI starter for Alertify.

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Database

PostgreSQL. Schema changes go through Alembic. From this directory:

```bash
docker compose up -d postgres
source venv/bin/activate
alembic upgrade head
```

`alembic downgrade base` reverses every revision.

## Run

Set `AUTH_SECRET` in `.env` (at least 32 characters) before starting.

```bash
source venv/bin/activate
uvicorn services.api.main:app --reload
```

- API: http://127.0.0.1:8000
- Docs: http://127.0.0.1:8000/docs
- Health: http://127.0.0.1:8000/health
