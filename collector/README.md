# Consiva collector (Postgres)

Runs next to a self-hosted Postgres database and sends **events, not raw logs** to Consiva's Breach Detection (part of the Breach agent). It connects outbound over HTTPS only, so the client opens no inbound port.

## Client setup
1. Enable pgaudit on PII tables. The steps are on Consiva's readiness page: `GET /api/v1/breach-detection/sources/readiness`.
2. In `postgresql.conf`, set:
   - `log_destination = 'csvlog'`
   - `logging_collector = on`
   - `log_connections = on`
   - `log_timezone = 'UTC'`
3. Register the source in Consiva with `POST /api/v1/breach-detection/sources` (delivery `collector`). Keep the token it returns; it is shown only once.
4. Run the collector:

```
docker build -t consiva-collector .
docker run -d --name consiva-collector \
  -e CONSIVA_URL=https://<consiva host> -e CONSIVA_ORG_ID=<org> \
  -e CONSIVA_SOURCE_ID=<source> -e CONSIVA_TOKEN=<token> \
  -e PG_LOG_DIR=/pglog -e PG_DSN="postgresql://consiva_monitor@db/app" \
  -e SERVICE_ACCOUNTS=etl_user,backup_user \
  -v /var/lib/postgresql/data/log:/pglog:ro consiva-collector
```

`PG_DSN` is optional. It should be a read-only monitoring user. The collector uses it to check audit status and to take a 15-minute snapshot of row counts, sizes and column-layout hashes (no row data).

## What leaves the client
- Each event: who, which table, the action, flags (for example "export command" or "no WHERE clause"), a query fingerprint without literals, and a pointer to the log line.
- 1-minute counts.
- Catalog snapshots.

Raw log lines are sent only when a person in Consiva asks for one user, object and time window after an alert.

## Tests
`python -m pytest tests` (pure parsing, no database or network).
