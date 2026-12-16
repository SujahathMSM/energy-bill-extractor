# Deploying

The app is a single Docker container: the API and the demo page on one port, with no database
and no disk writes. Any host that runs a Dockerfile works. These steps use **Render**, which
has a free tier and reads the included [`render.yaml`](render.yaml).

The container listens on `$PORT` (default 8000), exposes `/health` for health checks, and runs
as a non-root user. It uses about 90 MB of memory, so the 512 MB free instance is enough.

## Render (free tier)

1. **Push the repository to GitHub** (already done if you are reading this there).
2. **Create the service.** In the Render dashboard, choose **New → Blueprint**, connect your
   GitHub account and pick this repository. Render reads `render.yaml` and proposes one web
   service, `energy-bill-extractor`, built from the `Dockerfile` on the free plan.
3. **Fill in the secrets.** Render asks for the values marked `sync: false`:
   - `ANTHROPIC_API_KEY`: leave it empty to deploy the demo mode first (no model, no cost),
     or paste a key from console.anthropic.com.
   - `BILLX_API_KEYS`: the keys clients must send. Run `make api-key` once per client and
     join them with commas. Leave it empty only for the mock demo.
   - `BILLX_METRICS_TOKEN`: optional, for a Prometheus scraper (see [Monitoring](#monitoring)).
4. **Apply.** The first build takes about 3–5 minutes. When the status shows *Live*, open
   `https://energy-bill-extractor-XXXX.onrender.com`. The demo page loads and the four
   sample bills work.
5. **Switch on the real model** (optional). Go to **Environment**, check that
   `ANTHROPIC_API_KEY` and `BILLX_API_KEYS` are set, set `BILLX_BACKEND=anthropic`, and save.
   Render redeploys. `/health` should now report `"backend": "anthropic"` and
   `"auth_required": true`. If keys are missing, the log says so at startup.
   `BILLX_ANTHROPIC_MODEL` is set to `claude-haiku-5-5` in the blueprint (about $0.0008 per
   bill). Change it to `claude-sonnet-5-5` for the highest accuracy (about $0.013 per bill).
6. **Check it.**

   ```bash
   curl https://YOUR-SERVICE.onrender.com/health
   ```

   ```bash
   curl -H "Authorization: Bearer $BILLX_KEY" -F "file=@bill_extractor/static/samples/bill_000.pdf" https://YOUR-SERVICE.onrender.com/v1/bills/extract
   ```

### Before sharing a real-model deployment publicly

- **Set `BILLX_API_KEYS`.** Without keys anyone with the URL can spend your API credits; the
  per-IP limits that apply then are best-effort (see below). The page asks visitors for a
  key when the server needs one.
- **Keep the daily budget.** The blueprint sets `BILLX_DAILY_BUDGET_USD=2`. When the estimate
  reaches it, extraction answers 503 until midnight UTC. It is an estimate from
  `bill_extractor/pricing.py`; also **set a spend limit** on the Anthropic key in the
  Console, which is the hard stop.
- **Rate limits and the concurrency cap** default to 10 extractions a minute and 200 a day
  per key, with at most 4 model calls at once. They are kept in memory per instance: if you
  scale to several instances, each enforces its own.
- **Client IPs behind a proxy.** The image trusts `X-Forwarded-For` from any proxy
  (`FORWARDED_ALLOW_IPS="*"`), because Render does not publish its proxy addresses. A client
  can therefore forge its IP and dodge *per-IP* limits; per-key limits are unaffected. Where
  you know the proxy's address (your own nginx, a load balancer), set `FORWARDED_ALLOW_IPS`
  to it.
- **Cold starts.** Free instances sleep after about 15 minutes idle; the first request then
  takes 30–60 seconds. Use a paid instance to avoid this.
- **CORS** stays off (same-origin only) unless you set `BILLX_CORS_ORIGINS` to the origins of
  another front end.
- **Uploads** are capped at 10 MB and 40 megapixels; adjust `BILLX_MAX_UPLOAD_MB` and
  `BILLX_MAX_IMAGE_MEGAPIXELS` if needed.

## Monitoring

`GET /metrics` serves Prometheus metrics. It needs `BILLX_METRICS_TOKEN` as a Bearer token
when that is set, or else any API key; it is open only when neither is set. A scrape config:

```yaml
scrape_configs:
  - job_name: bill-extractor
    scheme: https
    authorization: { credentials: "<BILLX_METRICS_TOKEN>" }
    static_configs: [{ targets: ["YOUR-SERVICE.onrender.com"] }]
```

Grafana Cloud's free tier can scrape it, and so can any Prometheus-compatible agent. Labels
never contain bill contents, keys or raw paths.

Alerts worth setting, with PromQL:

| Alert | Expression | Why |
|---|---|---|
| Errors | `sum(rate(billx_http_requests_total{status=~"5.."}[5m])) / sum(rate(billx_http_requests_total[5m])) > 0.05` | Provider outage, budget spent, or a bug |
| Slow | `histogram_quantile(0.95, sum by (le) (rate(billx_extraction_duration_seconds_bucket[15m]))) > 30` | Provider slowness; users give up |
| Review rate | `sum(rate(billx_extractions_total{outcome="needs_review"}[1h])) / sum(rate(billx_extractions_total{outcome=~"ok\|needs_review"}[1h])) > 0.3` | Model or bill layouts changed: the earliest sign of an accuracy drop |
| Spend | `billx_budget_spent_usd / billx_budget_limit_usd > 0.8` | Budget nearly spent for today |
| Abuse | `sum(rate(billx_rate_limited_total[15m])) > 0` or `rate(billx_auth_failures_total[15m]) > 0.1` | A client hammering the API, or someone guessing keys |

Logs carry one JSON line per extraction (`event: bill_extracted`) with the request ID, the
client's key hash, latency, attempts, estimated cost and failed checks; never bill contents.

## Other hosts

The same image runs anywhere:

- **Fly.io.** Run `fly launch` (it detects the Dockerfile; answer *no* to databases), then
  `fly secrets set ANTHROPIC_API_KEY=...` and `fly deploy`. Set the internal port to 8000
  when asked.
- **Google Cloud Run.** Run
  `gcloud run deploy energy-bill-extractor --source . --set-env-vars BILLX_BACKEND=mock`.
  Cloud Run sets `$PORT` itself.
- **Any VM.** Run `docker compose up -d --build` with a `.env` file next to it.
