# Family Metrics Stack (Prometheus + Grafana + Semantic Ingest)

This stack lets you send simple natural-language updates like:
- "Rachel's heart rate is 65 bpm"
- "Only James and Valerie completed all chores"

The API maps these to Prometheus metrics and exposes them at `/metrics` for Prometheus to scrape.
Grafana is pre-provisioned with a starter dashboard.

## Quick Start

```bash
cd family-metrics-stack
docker compose up -d --build
```

Services:
- API: http://localhost:8000
- Prometheus: http://localhost:9090
- Grafana: http://localhost:3000 (admin/admin)

## Use the Semantic Ingest API

### Example: Heart rate
```bash
curl -s -X POST http://localhost:8000/ingest   -H "Content-Type: application/json"   -d '{"text":"Rachel\'s heart rate is 65 bpm"}' | jq
```

Prometheus metric produced:
```
family_heartrate_bpm{member="Rachel"} 65
```

### Example: Only X and Y completed all chores
```bash
curl -s -X POST http://localhost:8000/ingest   -H "Content-Type: application/json"   -d '{"text":"Only James and Valerie completed all chores"}' | jq
```

Prometheus metrics produced (1=true, 0=false for others):
```
family_chores_completed{member="James"} 1
family_chores_completed{member="Valerie"} 1
family_chores_completed{member="..."} 0
```

## Manage Family Members (with nicknames)

List members:
```bash
curl -s http://localhost:8000/members | jq
```

Add/update a member (nicknames included):
```bash
curl -s -X POST http://localhost:8000/members   -H "Content-Type: application/json"   -d '{"name":"James","nicknames":["Jay","Jimmy"]}' | jq
```

Rename or update nicknames:
```bash
curl -s -X PATCH http://localhost:8000/members/James   -H "Content-Type: application/json"   -d '{"name":"James Callender","nicknames":["James","Jay"]}' | jq
```

## How it works

- The API uses simple heuristics to detect member names (including possessives like "Rachel's").
- If a referenced member doesn't exist yet, it is created automatically.
- Metric fields are created on-the-fly. For example:
  - "heart rate", "heartrate", or "bpm" => `family_heartrate_bpm`
  - "completed all chores" => `family_chores_completed` (1 for true, 0 for false)
- Prometheus scrapes `/metrics` every 15s and stores time-series history.
- Grafana displays the metrics with a starter dashboard you can extend.

## Extend the Parser

Edit `family-metrics-api/app/main.py` and add new rules in `SemanticIngestor.ingest(...)`.
For example, add patterns for steps, weight, sleep, mood, etc., and map them to canonical names.

## Persistence

- Members (and nicknames) are stored in a volume (`family_data`) in `members.json` so they persist across restarts.
- Prometheus and Grafana also use named volumes for persistent data.

## Security / Production Notes

- Default Grafana admin credentials are `admin/admin`. Change these before exposing publicly.
- Consider putting the stack behind your reverse proxy (Traefik/Nginx) with TLS and auth.
- For richer NLP, you can replace the simple heuristics with your preferred local LLM or call out to an internal model gateway.

## AI Ingest via LM Studio

The API calls a local LM Studio server (OpenAI-compatible) to parse natural language into structured metrics.

- Configure the endpoint in `docker-compose.yml` (defaults to `http://host.docker.internal:1234/v1`).
- Set `MODEL` to the model name you loaded in LM Studio (e.g., `Meta-Llama-3.1-8B-Instruct`).
- Optionally set `LMSTUDIO_API_KEY` if your LM Studio server requires one.

Example request:
```bash
curl -s -X POST http://localhost:8000/ingest   -H "Content-Type: application/json"   -d '{"text":"Valerie ran 2.3 miles in 25 minutes and average HR 152 bpm"}' | jq
```
The service will create or reuse metrics such as `family_distance_miles`, `family_duration_minutes`, and `family_heartrate_bpm`, linking them to Valerie.

### Dynamic Metrics Catalog
Discovered fields are persisted to `data/metrics_catalog.json` with display names and units. The exporter emits Prometheus Gauges per metric with a `member` label.


## Dynamic Grafana Dashboard
A new dashboard **Family Metrics (Dynamic)** includes template variables:
- **$metric** — auto-lists any `family_*` metric discovered.
- **$member** — lists members that have time series for the selected metric (supports *All*).

Use the panel to visualize `$metric{member=~"$member"}` over time.

## Preloaded Aliases
The service comes with common aliases so natural phrases normalize to canonical keys:
- Steps → `steps_count`
- Weight → `weight_kg` or `weight_lb`
- Blood Pressure → `blood_pressure_systolic_mmhg`, `blood_pressure_diastolic_mmhg`
- Sleep → `sleep_duration_minutes` (or hours)
- Mood/Stress → `mood_score`, `stress_score`
- Heart Rate → `heartrate_bpm`
- Chores → `chores_completed`

You can extend aliases in `family-metrics-api/app/data/metrics_catalog.json` under `"aliases"`.
