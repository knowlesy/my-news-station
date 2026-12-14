# Deploying with Helm

The chart in `helm/my-news-station/` mirrors the plain manifests in `k8s/`:
server Deployment, Service, two PVCs, optional seed ConfigMap, a deployment
config ConfigMap, and two scraper CronJobs (am and pm). Requires Helm 3 or 4
and, for CronJob `timeZone`, Kubernetes 1.27 or later.

## Install and upgrade

```bash
# Install (creates the namespace if needed)
helm install news ./helm/my-news-station \
  --namespace my-news --create-namespace \
  -f my-values.yaml

# Upgrade after changing values or pulling a new image
helm upgrade news ./helm/my-news-station --namespace my-news -f my-values.yaml

# Preview without touching a cluster
helm template news ./helm/my-news-station --namespace my-news -f my-values.yaml
```

Minimal `my-values.yaml`:

```yaml
timezone: "<IANA time zone, e.g. UTC>"
secrets:
  existingSecret: news-secrets
imagePullSecrets:
  - name: <pull-secret-name>   # only for a private registry
settings: {}                   # see below
```

Resource names are `<release>-my-news-station` (set `fullnameOverride` to
change). The CronJobs are `<fullname>-scraper` (am) and `<fullname>-scraper-pm`
(pm, skipped when `schedule.pmEnabled: false`).

## Speech engine and voices

The default engine is Phonon 31M (full precision), which runs inside the image
with the model files baked in: no Hugging Face or other internet access is needed
at run time (`HF_HOME=/app/models/hf`, `HF_HUB_OFFLINE=1` are set in the image).
Choose the engine, and optionally each track's voice, with `settings`:

```yaml
settings:
  tts_engine: phonon        # or "edge" (Microsoft online voices; needs internet)
  voice_bulletin: Freya     # Phonon: Freya, Maeve, Pippa, Imogen, Lottie, Bryony,
                            # Elodie-Rose, Alfie, Hugh, Edwin, Spencer, Toby, Teddy
```

Left unset, every track uses Freya on Phonon, and Edge falls back to
`en-GB-SoniaNeural` / `en-US-GuyNeural` / `en-GB-RyanNeural`. A voice that does not
suit the active engine is replaced by the engine default (with a warning in the
run log), so existing installs that stored Edge names keep producing audio.

Resources: a 2-minute bulletin with Freya (f32) peaked at about 470 MB resident
and used about 20 CPU-seconds on an Apple M3. The home-lab CPU timing has not been
measured; the scraper's `resources` already leave room (3 Gi / 2 CPU). The server
pod runs the Settings voice preview (about 350 MB each), so its memory limit
defaults to 1 Gi. With `runner: local` the scraper also runs inside the server
pod (Chromium plus about 450 MB for Phonon), so raise `resources.limits.memory`
to about 3 Gi or use `runner: k8s`. The image grows by roughly 110 MB for the model and voices.

## Settings, the ConfigMap and "Set by deployment"

`settings` is a map of any config field (for example `enable_bulletin`,
`timezone`, `dropbox_bulletin`). When non-empty, the chart renders it as JSON
into a ConfigMap (`<fullname>-deploy-config`, key `deploy-config.json`) and
mounts it read-only at `/app/deploy-config.json` in the server and in every
scraper pod, with `DEPLOY_CONFIG=/app/deploy-config.json`.

```yaml
settings:
  enable_bulletin: true
  bulletin_max_minutes: 10
```

- Every key listed shows as "Set by deployment" in the UI and wins at startup.
- Changing such a field in the UI creates an in-memory override ("Overridden
  until restart"); it is never written to disk. Use the page's revert action
  (`POST /api/config/overrides/clear`) to drop it.
- Only keys you set are rendered. With the default `settings: {}` no ConfigMap
  is created and behaviour is unchanged.
- Never put secrets here. Use the Secret below.
- Changing `settings` rolls the server pod (checksum annotation).

`seedConfig` works as before: a map (or JSON string) used only when the data
volume has no `config.json` yet. See `k8s/seed-config.example.json`.

## Secrets

Keys read from the Secret (all optional): `LLM_BACKEND`, `GOOGLE_AI_KEY`,
`ANTHROPIC_API_KEY`, `CLAUDE_MODEL`, `GEMINI_MODEL`, `NTFY_TOPIC`,
`NTFY_TOKEN`, `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`,
`DROPBOX_REFRESH_TOKEN`.

Recommended: create the Secret yourself and point the chart at it. Replace the
placeholders and omit any key you do not use.

```bash
kubectl create secret generic news-secrets \
  --namespace my-news \
  --from-literal=LLM_BACKEND=<gemini|claude_api|claude_cli> \
  --from-literal=GOOGLE_AI_KEY=<google-ai-key> \
  --from-literal=ANTHROPIC_API_KEY=<anthropic-key> \
  --from-literal=NTFY_TOPIC=<ntfy-topic> \
  --from-literal=NTFY_TOKEN=<ntfy-token> \
  --from-literal=DROPBOX_APP_KEY=<dropbox-app-key> \
  --from-literal=DROPBOX_APP_SECRET=<dropbox-app-secret> \
  --from-literal=DROPBOX_REFRESH_TOKEN=<dropbox-refresh-token>
```

Then `--set secrets.existingSecret=news-secrets`. The alternative
`secrets.create: true` with `secrets.values` stores the values in your Helm
release; avoid it for real credentials. With neither set, no Secret is
referenced.

## Dropbox (App folder) setup

1. In the Dropbox App Console, create an app with the Scoped access API and
   **App folder** access.
2. On the Permissions tab enable these four scopes, then submit:
   `files.content.write` (upload and delete), `files.content.read` (download),
   `files.metadata.read` (list and metadata) and `account_info.read` (used by
   Settings, Test connection, which calls `users/get_current_account`).
   The scope for each endpoint was checked against Dropbox's public API spec
   (`dropbox/dropbox-api-spec`, `files.stone` and `users.stone`).
   Re-authorise after changing scopes: a refresh token issued earlier keeps
   the old scopes.
3. Note the app key and app secret from the Settings tab.
4. Obtain a refresh token once with the OAuth code flow, requesting offline
   access. Open this URL in a browser, approve, and copy the code shown:

   ```
   https://www.dropbox.com/oauth2/authorize?client_id=<APP_KEY>&response_type=code&token_access_type=offline
   ```

5. Exchange the code for tokens and keep only `refresh_token` from the reply:

   ```bash
   curl https://api.dropbox.com/oauth2/token \
     -d code=<AUTH_CODE> \
     -d grant_type=authorization_code \
     -u <APP_KEY>:<APP_SECRET>
   ```

6. Store `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET` and `DROPBOX_REFRESH_TOKEN` in
   the Secret, restart the server, then use the "Test" button in the UI
   (`POST /api/dropbox/test`).

## Scrape runner

`runner: local` (default): the server's internal scheduler runs the scraper
and the CronJobs are not needed for scheduling.

`runner: k8s`: the server sets `SCRAPE_RUNNER=k8s`, `K8S_CRONJOB_NAME` and
`K8S_CRONJOB_NAMES`, and the chart adds a ServiceAccount, Role and RoleBinding
so it can launch Jobs from the CronJobs and read their logs. Run times then
come from `schedule.am` / `schedule.pm`.

## Switching from the plain manifests

The chart can adopt the claims created by `k8s/pvc.yaml`, so no data moves:

```yaml
persistence:
  media:
    existingClaim: news-data-pvc
  claudeCreds:
    existingClaim: claude-creds-pvc
secrets:
  existingSecret: news-secrets
```

Steps:

1. Remove the old workloads but keep claims, Secret and ConfigMaps:
   `kubectl delete deployment/news-server cronjob/news-scraper cronjob/news-scraper-pm service/news-server -n my-news`
   (omit `cronjob/news-scraper-pm` if you never applied it).
2. Do not delete `news-data-pvc` or `claude-creds-pvc`.
3. `helm install` with the values above, using the same namespace. The chart's
   Service is named `<fullname>`; with `fullnameOverride: news-server` it keeps
   the old name.
4. If the old `news-seed-config` still exists, copy its JSON into `seedConfig`
   (it is only used on a fresh volume anyway).
