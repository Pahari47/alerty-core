# Alerty API

Alerty watches scheduled jobs. The job calls a URL when it finishes. If that call does not arrive on time, Alerty opens an incident and sends an alert.

This repository is the HTTP API, the ping receiver, the missed-ping worker, and the alert sender. The dashboard lives in [ui-alerty](https://github.com/Pahari47/ui-alerty).

## Run it locally

You need Python 3.12 and Docker.

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env
```

Put a random `AUTH_SECRET` of at least 32 characters in `.env`. Leave the other keys empty until you use that integration. `.env` stays on your machine.

Redis is optional until `REDIS_URL` is set. Leave that value empty to keep the current in-process limits and Postgres polling. When it is set, ingest limits, due-monitor claims, and alert delivery use Redis. Postgres still stores pings, events, and notifications. If Redis is down, the worker and the forwarder fall back to Postgres.

```bash
docker compose up -d postgres redis
alembic upgrade head
uvicorn services.api.main:app --reload
```

In separate terminals:

```bash
uvicorn services.ingest.main:app --port 8001 --no-access-log
python -m services.worker.main
python -m services.forwarder.main
```

- API: http://127.0.0.1:8000
- Interactive docs: http://127.0.0.1:8000/docs
- Health: http://127.0.0.1:8000/health

The API listens on port 8000. Ingest listens on port 8001. The worker notices a missed ping. The forwarder delivers the alert.

## Tests

Start Postgres and Redis first, then:

```bash
pytest
```

## Heartbeat

Create a monitor, then call the ping URL it gives you each time the job succeeds. A late ping becomes an incident. The next successful ping marks it recovered.
