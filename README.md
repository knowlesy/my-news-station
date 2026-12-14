# My News Station

[![Build and push image](https://github.com/knowlesy/my-news-station/actions/workflows/build-image.yml/badge.svg)](https://github.com/knowlesy/my-news-station/actions/workflows/build-image.yml)

**Your own AI news station.** Wake up to a curated EPUB newspaper, a flash radio briefing, a long-form podcast, and a TLDR digest — generated from *your* sources, on *your* hardware, delivered to your browser and your e-reader. No feeds, no algorithms, no tracking. Done when you've read it.

![Dashboard Screenshot](assets/screenshot-dashboard.png)

---

## What it does

Every morning, the pipeline reads your sources so you don't have to, and produces:

| Output | What you get |
|--------|--------------|
| 📖 **Daily EPUB newspaper** | Every article, Reader-Mode cleaned, grouped by source — with proper code-block rendering for technical posts |
| ⚡ **TLDR digest** | A second, compact EPUB: one plain-English sentence per article, laid out for small e-ink screens |
| 📻 **Flash radio briefing** | A punchy ~30-minute MP3 of the highlight stories, in a neural voice of your choice (Phonon, local; or Microsoft Edge online) |
| 🎧 **Long-form podcast** | A conversational deep-dive MP3 into the day's technical stories |

And the station around them:

- 📚 **OPDS catalog** — e-readers pull editions themselves (CrossPoint/X4, KOReader, Calibre, Moon+ Reader). Serves an image-free edition sized for e-ink; the dashboard download keeps images. Toggleable in Settings.
- 🤖 **Pluggable LLMs, per output** — run the briefing on Gemini and the podcast on Claude, or switch any output off entirely. Outputs sharing a backend share a single LLM call to keep token costs down.
- 🔁 **Surgical regeneration** — rebuild just the radio, just the podcast, just the TLDR, or the EPUB itself (no LLM call at all). No paying for everything to fix one thing.
- 🔒 **Paywall detection** — truncated "sign up to read more" articles are detected and skipped (on by default).
- 📱 **Scan-to-phone QR codes** — every article page in the EPUB carries a small embedded QR of the original URL, so you can jump from e-ink to your phone in one scan. Generated locally at build time — no AI, no network.
- 🧭 **Source health tracking** — see which feeds are active, degraded, or dead; silence the noisy ones. Inactive-days threshold is configurable.
- 🗞️ **Smart re-runs** — a same-day re-run diffs against *yesterday*, not the last run: nothing missed, nothing re-fetched, tokens saved via a persistent URL registry.
- 🎙️ **Voice picker with live TTS preview** — pick the speech engine (Phonon, local and offline, or Microsoft Edge online) and a voice per track, previewed in one click.
- 🖥️ **Catppuccin dashboard** — dual EPUB readers, audio players, live scraper console, new-edition badges, four theme flavours.
- 🏷️ **Release automation** — every push tags a release; the dashboard shows exactly which build your server is running.
- 🧹 **Self-cleaning storage** — media older than your configured retention (default 10 days) is removed automatically so volumes never fill up.

![EPUB Reader Code Block](assets/screenshot-code-block.png)

---

## Quick start (Docker Compose)

Five minutes from clone to newspaper:

```bash
# 1. Copy the template configuration
cp .env.example .env

# 2. Open .env and set your LLM key (a free Gemini key works: https://aistudio.google.com)

# 3. Start the services
docker compose up -d --build

# 4. Open the dashboard
open http://localhost:3001

# 5. Generate your first edition (or wait for the daily run)
docker compose run --rm scraper
```

---

## E-reader setup (OPDS)

The station serves a standard OPDS 1.2 catalog at `http://<your-server>/opds`, so any OPDS-capable reader can pull editions itself:

1. Join the e-reader to the same network as the station
2. On the device: **Library → OPDS catalogs → Add catalog**
3. Enter `http://<your-server>/opds` — leave username/password empty
4. Open the catalog: newest editions first, one tap to download

Editions use compact titles (`260704-news-ai`, `260704-newsTLDR-ai`) so the date survives small-screen truncation. The catalog can be switched off in Settings, and the exact URL for your install is shown there too.

---

## Configuration

### LLM backends

Set the default with `LLM_BACKEND` (and override per output in Settings):

| Value        | Description                                | Required credentials        | Tested |
|--------------|--------------------------------------------|-----------------------------|--------|
| `gemini`     | Google AI Studio REST                      | `GOOGLE_AI_KEY`             | ✅     |
| `claude_cli` | Claude via OAuth (no API key needed)       | One-time auth flow (below)  | ⚠️ untested |
| `claude_api` | Anthropic API                              | `ANTHROPIC_API_KEY`         | ⚠️ untested |

**Claude CLI OAuth** (no API key): exec into the running container with `docker exec -it my-news-server claude`, open the printed URL, log in, paste the code back. Credentials persist in a volume.

### Settings modal

Everything else lives in the dashboard's Settings modal and persists server-side (`data/config.json`), so it applies across browsers and survives redeploys:

- **Sources** — RSS feeds, Medium tags (`medium/tags/terraform`), Medium profiles/publications (`@username`), and Substack links (auto-resolved to their feed)
- **Per-briefing source selection** — choose which sources feed the radio vs. the podcast
- **Source order** — set which source comes first in the EPUB chapters and audio scripts
- **Daily run time** — when the built-in scheduler fires the pipeline (UTC)
- **Storage retention** — how many days of editions to keep before cleanup (default 10)
- **AI & Outputs** — enable/disable each output; pick an LLM backend per output
- **Speech engine & voices** — Phonon 31M (default, runs on the server, no internet at run time) or Microsoft Edge online voices; a voice per track with instant preview. See [Speech](#speech-phonon-and-edge) below
- **Show structure & personality** — the system prompt is yours to edit: make the presenter dry, chatty, or ruthless
- **OPDS catalog** — on/off toggle plus the setup instructions for your install
- **Paywalled posts** — skip truncated articles (default on)
- **Source health** — activity per source with one-click silencing; the inactive-days threshold for flagging a source dead is configurable

### Speech: Phonon and Edge

Audio is voiced by one TTS path (`scraper/tts.py`), chosen with the `tts_engine` setting:

| Engine | What it is | Needs |
|---|---|---|
| `phonon` (default) | [Phonon 31M English](https://huggingface.co/gradium/phonon-31m-en), full-precision (f32), run locally through [`ptts`](https://pypi.org/project/ptts/) | Nothing at run time. The model and the listed voices are baked into the image at build time (`HF_HOME=/app/models/hf`, `HF_HUB_OFFLINE=1`). |
| `edge` | Microsoft Edge online neural voices through `edge-tts` (>= 7.4.2) | Internet access |

Phonon voices (British, from [gradium/phonon-voices](https://huggingface.co/gradium/phonon-voices)): Freya (default for every track), Maeve, Pippa, Imogen, Lottie, Bryony, Elodie-Rose, Alfie, Hugh, Edwin, Spencer, Toby and Teddy. Edge voices keep their names, for example `en-GB-SoniaNeural`.

- Voices belong to an engine. A voice that does not suit the active engine (an Edge name saved before you switched, say) falls back to the engine default with a warning in the run log, so audio is still produced.
- `VOICE_SHORT` / `VOICE_LONG` still override the radio and podcast voices on manual runs.
- Running outside the image: `pip install -r scraper/requirements.txt`, then `python scraper/tts.py prefetch` once to fill the Hugging Face cache (about 100 MB). `PHONON_DEVICE=cpu` pins the CPU. Preview from a shell: `python scraper/tts.py preview --engine phonon --voice Freya --text "Hello" --out hello.mp3`.
- Cost: a 2-minute bulletin peaks at roughly 470 MB resident and about 20 CPU-seconds on an Apple M3; the audio is generated well faster than real time there. Home-lab timing is not yet measured.
- Licences for the model, voices and runtime: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

### News Bulletin, On Air, Labs ingest

- **News Bulletin** — a medium-length, news-only audio briefing between the flash briefing and the full podcast. Stories reported by several outlets are grouped into one item, and the audio is built in sections with a sidecar describing them. Off by default; enable it in Settings. The afternoon (pm) edition leads with what changed since the morning.
- **On Air** (`/onair`) — a phone-friendly player for the bulletins. It plays section by section, supports seeking (HTTP byte ranges) and lock-screen controls, and falls back to the joined `full.mp3` where the browser will not chain files while the screen is locked.
- **Labs ingest** — voice your own Markdown briefing word for word with no LLM call. A `# Title` line, then `## Section` headings with plain spoken text. Files can be read from Dropbox.
- **Dropbox** — optional upload of bulletins (and ingest input) using a Dropbox App-folder app; setup and the required scopes are in [docs/helm.md](docs/helm.md#dropbox-app-folder-setup).
- **Deployment settings** — any config field can be fixed by the deployment (`DEPLOY_CONFIG`); such fields show "Set by deployment" in Settings, and edits are held in memory until restart. Secrets are only ever read from the environment, never from `config.json`.

A Helm chart for Kubernetes lives in `helm/my-news-station/`; see [docs/helm.md](docs/helm.md).

---

## Kubernetes deployment

Runs as a Deployment (web server) plus a daily CronJob (scraper), sharing a PVC:

```bash
# 1. Create namespace and apply resources
kubectl apply -f k8s/pvc.yaml
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml

# 2. Set credentials
kubectl create secret generic news-secrets \
  --namespace my-news \
  --from-literal=LLM_BACKEND=gemini \
  --from-literal=GOOGLE_AI_KEY="your-google-ai-key"
```

**Disaster-recovery seed:** keep your curated feed list in the `news-seed-config`
ConfigMap (see `k8s/deployment.yaml`; full field reference in
[`k8s/seed-config.example.json`](k8s/seed-config.example.json)). On a fresh data
volume the server materialises `config.json` from it — so losing the PVC only
costs the generated EPUBs/MP3s, never your source list. An existing `config.json`
always wins; UI edits are never overwritten.

### `SCRAPE_RUNNER=k8s` — don't scrape inside the web server

By default the server runs the scraper as a child process. That is right for
Docker Compose, but wrong in Kubernetes: Playwright's memory counts against the
web server's pod, so a 512Mi server pod is OOMKilled the moment a scrape starts.

Set `SCRAPE_RUNNER=k8s` on the server and it instead **creates a Job from the
CronJob's `jobTemplate`**, so every run — scheduled, manual, or audio regen —
gets the CronJob's sizing, `backoffLimit`, and TTL. In this mode:

- the internal daily scheduler is disabled — **the CronJob owns the schedule**,
  so leave it unsuspended and keep the timing in Git rather than in `config.json`
- the server watches Jobs the CronJob created and reports their outcome to the
  dashboard and over ntfy, so the unattended daily run notifies like any other

| Variable | Default | Purpose |
|---|---|---|
| `SCRAPE_RUNNER` | `local` | `k8s` to create Jobs instead of forking Python |
| `K8S_NAMESPACE` | from ServiceAccount | Namespace to create and watch Jobs in |
| `K8S_CRONJOB_NAME` | `news-scraper` | CronJob to copy the `jobTemplate` from |

The server's ServiceAccount needs, in its own namespace:

```yaml
- apiGroups: ["batch"]
  resources: ["jobs"]
  verbs: ["create", "get", "list", "watch"]
- apiGroups: ["batch"]
  resources: ["jobs/status"]
  verbs: ["get"]
- apiGroups: ["batch"]
  resources: ["cronjobs"]
  verbs: ["get"]
# Required for run output. Without these the dashboard console stays blank
# and failure notifications cannot quote the error — which also means an
# expired API key is reported as a generic failure instead of a credential alert.
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list"]
- apiGroups: [""]
  resources: ["pods/log"]
  verbs: ["get"]
```

### ntfy credentials from a secret store

`ntfy_topic` and `ntfy_token` are credentials, but `config.json` lives on a PVC —
not in Git, and lost with the volume. The server therefore reads `NTFY_SERVER`,
`NTFY_TOPIC`, and `NTFY_TOKEN` from the environment, overriding `config.json`
when set, so they can come from a Secret or ExternalSecret.

`NTFY_TOKEN` accepts either form of ntfy credential: an access token
(`tk_…`, sent as Bearer) or `username:password` (sent as Basic auth). Anything
containing a colon is treated as a login, so you do not have to mint a token
just to publish. Leave it unset for an open topic.

Supplying `NTFY_TOPIC` also enables notifications, since `ntfy_enabled` defaults
to off and would otherwise discard every message silently. Set
`NTFY_ENABLED=false` to mute without removing the secret. An environment-supplied
token is never returned by `/api/config`.

---

## Architecture

```
my-news-station/
├── scraper/
│   ├── scraper.py          # Python pipeline: scrape → curate → LLM → EPUB/TTS
│   └── requirements.txt
├── server/
│   └── src/main.rs         # Rust/Axum: dashboard, media, config API, OPDS
├── frontend/
│   ├── index.html          # Catppuccin SPA dashboard
│   └── js/                 # Readers, playlist, settings, scraper console
├── k8s/                    # Deployment + CronJob + PVC + Service
├── .github/workflows/      # Image build (+ Trivy scan), release tagging
├── Dockerfile              # Multi-stage: Rust builder → Playwright runtime
├── docker-compose.yml      # Local development
└── .env.example
```

**Data flow:** the scraper (Playwright + feedparser) fetches your sources, extracts full articles, deduplicates against a persistent URL registry, merges in anything from earlier runs the same day, and filters paywalled content. TF-IDF clustering picks cross-source highlight stories for the audio tracks. One LLM call per configured backend writes the scripts and the TLDR digest; ebooklib builds the EPUBs and the speech engine (Phonon, or edge-tts) renders the audio — all into a shared data volume that the Rust server exposes as the dashboard, `/media`, and the OPDS catalog.

---

## Storage & cleanup

The server deletes generated media older than **10 days** every 6 hours, so persistent volumes never fill up. Configuration, the URL registry, and source-health history are kept.
