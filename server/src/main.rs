//! ╔══════════════════════════════════════════════════════════════════╗
//! ║          Daily News Media Station — Axum Web Server             ║
//! ║                                                                  ║
//! ║  Routes:                                                         ║
//! ║    GET  /            → serves ./frontend/ (static SPA)           ║
//! ║    GET  /onair       → On Air player page (frontend/onair.html)  ║
//! ║    GET  /media/*     → serves ./data/ (EPUB, MP3, briefing       ║
//! ║                        sidecars + folders — allow-listed only)   ║
//! ║    GET  /api/media   → JSON list of available dated media files  ║
//! ║    GET  /api/briefings → bulletin / ingest sidecars, newest first║
//! ║    GET  /opds        → OPDS catalog of EPUBs for e-readers       ║
//! ║                                                                  ║
//! ║  Background task: every 6 h, delete data files older than N days ║
//! ╚══════════════════════════════════════════════════════════════════╝

use axum::{
    extract::{Query, State},
    http::StatusCode,
    response::{Html, IntoResponse, Json},
    routing::{get, post},
    Router,
};
use chrono::{DateTime, Duration, NaiveDate, Timelike, Utc};
use chrono_tz::Tz;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::sync::atomic::{AtomicBool, Ordering};
use std::{
    collections::{BTreeMap, HashSet, VecDeque},
    path::{Path, PathBuf},
    sync::Arc,
};
use tokio::time;
use tower_http::{cors::CorsLayer, services::ServeDir, trace::TraceLayer};
use tracing::{error, info, warn};

/// A JSON object, the working representation of the layered configuration.
type JsonMap = serde_json::Map<String, Value>;

// ═══════════════════════════════════════════════════════════════════
// SHARED APPLICATION STATE
// ═══════════════════════════════════════════════════════════════════

/// Shared references to directory paths, cheaply cloneable via Arc.
#[derive(Clone)]
struct AppState {
    data_dir: Arc<PathBuf>,
    frontend_dir: Arc<PathBuf>,
    is_scraping: Arc<AtomicBool>,
    scraper_logs: Arc<tokio::sync::Mutex<VecDeque<String>>>,
    last_run_success: Arc<AtomicBool>,
    /// Runtime overrides of deployment-set settings. In memory only: they are
    /// lost on restart, which is the point ("overridden until restart").
    /// A std lock, not tokio's: the config readers are synchronous and never
    /// hold the guard across an `.await`.
    overrides: Arc<std::sync::RwLock<JsonMap>>,
}

impl AppState {
    fn new(data_dir: PathBuf, frontend_dir: PathBuf) -> Self {
        Self {
            data_dir: Arc::new(data_dir),
            frontend_dir: Arc::new(frontend_dir),
            is_scraping: Arc::new(AtomicBool::new(false)),
            scraper_logs: Arc::new(tokio::sync::Mutex::new(VecDeque::new())),
            last_run_success: Arc::new(AtomicBool::new(true)),
            overrides: Arc::new(std::sync::RwLock::new(JsonMap::new())),
        }
    }

    fn overrides_snapshot(&self) -> JsonMap {
        self.overrides
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }
}

// ═══════════════════════════════════════════════════════════════════
// API TYPES
// ═══════════════════════════════════════════════════════════════════

/// A set of media files associated with a single calendar date (YYYYMMDD).
#[derive(Debug, Serialize, Deserialize)]
struct MediaEntry {
    /// Date string in YYYYMMDD format, e.g. "20260628"
    date:    String,
    /// Filename of the EPUB book, if generated for this date
    epub:    Option<String>,
    /// Filename of the companion TLDR digest EPUB, if generated
    tldr:    Option<String>,
    /// Filename of the short radio briefing MP3, if generated
    radio:   Option<String>,
    /// Filename of the long podcast MP3, if generated
    podcast: Option<String>,
    /// Filename of the news bulletin sidecar (`news-bulletin-<key>.json`), if generated
    bulletin: Option<String>,
    /// Filename of the Labs ingest sidecar (`ingest-<key>.json`), if generated
    ingest:  Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct RssFeed {
    name: String,
    url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct AppConfig {
    rss_feeds: Vec<RssFeed>,
    medium_tags: Vec<String>,
    #[serde(default)]
    silenced_sources: Vec<String>,
    /// Presentation order for sources in the EPUB chapters and audio scripts;
    /// unlisted sources follow in scrape order. Consumed by the scraper.
    #[serde(default)]
    source_order: Vec<String>,
    #[serde(default)]
    system_prompt: Option<String>,
    // Voice + per-briefing source selection (previously browser localStorage;
    // stored here so settings are global rather than per-browser)
    #[serde(default)]
    voice_short: Option<String>,
    #[serde(default)]
    voice_long: Option<String>,
    /// Speech engine: "phonon" (local Phonon 31M, default) or "edge"
    /// (Microsoft Edge online voices). Voice names below belong to an engine;
    /// a name that does not suit the active engine falls back to its default.
    #[serde(default = "default_tts_engine")]
    tts_engine: String,
    /// Voice for the news bulletin (None = scraper default).
    #[serde(default)]
    voice_bulletin: Option<String>,
    /// Voice for the Labs ingest explainer (None = scraper default).
    #[serde(default)]
    voice_ingest: Option<String>,
    #[serde(default)]
    sources_short: Vec<String>,
    #[serde(default)]
    sources_long: Vec<String>,
    /// Sources for the bulletin; empty = every non-Medium source.
    #[serde(default)]
    sources_bulletin: Vec<String>,
    #[serde(default = "default_skip_paywalled")]
    skip_paywalled_posts: bool,
    /// Serve the /opds catalog (Settings toggle). Default on — it's the
    /// pull path for e-readers; disable if you don't want it exposed.
    #[serde(default = "default_opds_enabled")]
    opds_enabled: bool,
    // Per-task LLM backend overrides (None = server's LLM_BACKEND env) and
    // per-output enable flags. Consumed by the scraper via the effective config.
    #[serde(default)]
    llm_radio: Option<String>,
    #[serde(default)]
    llm_podcast: Option<String>,
    #[serde(default)]
    llm_tldr: Option<String>,
    #[serde(default)]
    llm_bulletin: Option<String>,
    #[serde(default = "default_true")]
    enable_radio: bool,
    /// News bulletin (medium length). Off by default.
    #[serde(default)]
    enable_bulletin: bool,
    /// Full podcast (long). Off by default for fresh installs; existing
    /// config.json files keep their explicit value.
    #[serde(default)]
    enable_podcast: bool,
    #[serde(default = "default_true")]
    enable_tldr: bool,
    #[serde(default = "default_bulletin_min_minutes")]
    bulletin_min_minutes: u32,
    #[serde(default = "default_bulletin_max_minutes")]
    bulletin_max_minutes: u32,
    #[serde(default = "default_true")]
    personality_radio: bool,
    #[serde(default = "default_true")]
    personality_podcast: bool,
    #[serde(default)]
    personality_bulletin: bool,
    /// Days without activity before a source is flagged as dead in the health panel.
    #[serde(default = "default_source_health_dead_days")]
    source_health_dead_days: u32,
    /// Legacy: hour (0–23) of the old single daily run. Only read to migrate
    /// `{track}_am_time` when that key is absent; the UI uses per-track times.
    #[serde(default = "default_daily_run_hour")]
    daily_run_hour: u8,
    /// Legacy: minute (0–59) of the old single daily run (see above).
    #[serde(default)]
    daily_run_minute: u8,
    /// IANA time zone the run times are expressed in.
    #[serde(default = "default_timezone")]
    timezone: String,

    // ── Per-track schedule ───────────────────────────────────────
    #[serde(default = "default_true")]
    radio_am_enabled: bool,
    #[serde(default = "default_am_time")]
    radio_am_time: String,
    #[serde(default)]
    radio_pm_enabled: bool,
    #[serde(default = "default_pm_time")]
    radio_pm_time: String,
    #[serde(default = "default_true")]
    podcast_am_enabled: bool,
    #[serde(default = "default_am_time")]
    podcast_am_time: String,
    #[serde(default)]
    podcast_pm_enabled: bool,
    #[serde(default = "default_pm_time")]
    podcast_pm_time: String,
    #[serde(default = "default_true")]
    bulletin_am_enabled: bool,
    #[serde(default = "default_am_time")]
    bulletin_am_time: String,
    #[serde(default = "default_true")]
    bulletin_pm_enabled: bool,
    #[serde(default = "default_pm_time")]
    bulletin_pm_time: String,
    #[serde(default = "default_true")]
    ingest_am_enabled: bool,
    #[serde(default = "default_am_time")]
    ingest_am_time: String,
    #[serde(default)]
    ingest_pm_enabled: bool,
    #[serde(default = "default_pm_time")]
    ingest_pm_time: String,

    // ── Dropbox ("Save to Dropbox" per track) ────────────────────
    #[serde(default)]
    dropbox_radio: bool,
    #[serde(default)]
    dropbox_podcast: bool,
    #[serde(default)]
    dropbox_bulletin: bool,
    #[serde(default)]
    dropbox_ingest: bool,
    /// Path inside the Dropbox app folder for audio copies.
    #[serde(default)]
    dropbox_folder: String,

    // ── Labs ingest (Explainer) ──────────────────────────────────
    #[serde(default)]
    labs_ingest_enabled: bool,
    #[serde(default = "default_labs_ingest_path")]
    labs_ingest_path: String,
    /// Send an ntfy message when a run logs INGEST_MISSING.
    #[serde(default)]
    labs_ingest_notify_missing: bool,

    /// Days generated media is kept before the cleanup task deletes it.
    #[serde(default = "default_cleanup_max_age_days")]
    cleanup_max_age_days: u32,

    // ── ntfy push notifications ──────────────────────────────────
    /// Master switch. Off = no outbound requests are made at all.
    #[serde(default)]
    ntfy_enabled: bool,
    /// Base URL of the ntfy server — ntfy.sh or a self-hosted instance.
    #[serde(default = "default_ntfy_server")]
    ntfy_server: String,
    /// Topic to publish to. Anyone who knows a public topic name can read it,
    /// so treat it as a secret on ntfy.sh unless the topic is access-controlled.
    #[serde(default)]
    ntfy_topic: String,
    /// Legacy credential for a protected topic. The token now comes from the
    /// `NTFY_TOKEN` secret only: a value already in config.json is still used
    /// as a fallback (with a deprecation warning) but is never returned by
    /// the API and POSTed values are ignored.
    #[serde(default)]
    ntfy_token: Option<String>,
    /// Notify when the internal daily scheduler fires a run.
    #[serde(default = "default_true")]
    ntfy_on_scheduled_run: bool,
    /// Notify when a run is started by hand from the dashboard.
    #[serde(default)]
    ntfy_on_manual_run: bool,
    /// Notify when a run finishes successfully.
    #[serde(default = "default_true")]
    ntfy_on_success: bool,
    /// Notify when a run fails, including the captured error lines.
    #[serde(default = "default_true")]
    ntfy_on_failure: bool,
    /// Notify when a failure looks like expired/invalid LLM credentials.
    #[serde(default = "default_true")]
    ntfy_on_token_expiry: bool,

    // ── Response-only fields ─────────────────────────────────────
    // Computed for `GET /api/config`; never read from the stored file, never
    // accepted from a POST and never written back (see RESPONSE_ONLY_FIELDS).
    /// Which ntfy connection fields the environment is currently overriding.
    #[serde(default, skip_deserializing)]
    ntfy_env_locked: Vec<String>,
    /// Field names the deployment supplies (ConfigMap file or STATION_* env).
    #[serde(default, skip_deserializing)]
    deployment_set: Vec<String>,
    /// Subset of `deployment_set` changed in the page until the next restart.
    #[serde(default, skip_deserializing)]
    runtime_overridden: Vec<String>,
    /// True when an ntfy token is available (NTFY_TOKEN, or a legacy value).
    #[serde(default, skip_deserializing)]
    ntfy_token_set: bool,
    /// True when DROPBOX_APP_KEY and DROPBOX_REFRESH_TOKEN are both set.
    #[serde(default, skip_deserializing)]
    dropbox_configured: bool,
    /// "internal" (this server schedules runs) or "k8s" (CronJobs do).
    #[serde(default, skip_deserializing)]
    scheduler_mode: String,
}

/// Fields that only exist in API responses — never stored, never accepted.
const RESPONSE_ONLY_FIELDS: &[&str] = &[
    "ntfy_env_locked",
    "deployment_set",
    "runtime_overridden",
    "ntfy_token_set",
    "dropbox_configured",
    "scheduler_mode",
];

/// Run tracks, in the order they are listed in `RUN_TRACKS`.
const TRACKS: [&str; 4] = ["radio", "bulletin", "podcast", "ingest"];
const SLOTS: [&str; 2] = ["am", "pm"];

fn default_true() -> bool {
    true
}

fn default_skip_paywalled() -> bool {
    true
}

fn default_opds_enabled() -> bool {
    true
}

fn default_source_health_dead_days() -> u32 {
    30
}

fn default_daily_run_hour() -> u8 {
    6
}

fn default_cleanup_max_age_days() -> u32 {
    10
}

fn default_ntfy_server() -> String {
    "https://ntfy.sh".to_string()
}

fn default_bulletin_min_minutes() -> u32 {
    6
}

fn default_bulletin_max_minutes() -> u32 {
    15
}

fn default_timezone() -> String {
    "UTC".to_string()
}

fn default_tts_engine() -> String {
    "phonon".to_string()
}

/// The engine name for a setting or query value; anything unknown is None.
fn parse_tts_engine(value: &str) -> Option<&'static str> {
    match value.trim().to_ascii_lowercase().as_str() {
        "phonon" => Some("phonon"),
        "edge" => Some("edge"),
        _ => None,
    }
}

/// A voice name safe to hand to `tts.py` on a command line: letters (accents
/// allowed), digits, hyphens and underscores, never a leading hyphen. Covers
/// Edge names (`en-GB-SoniaNeural`) and Phonon names (`Freya`, `Elodie-Rose`).
/// Whether the name suits the engine is decided by `tts.py`, which falls back
/// to the engine's default voice.
fn is_valid_voice_identifier(voice: &str) -> bool {
    !voice.is_empty()
        && voice.chars().count() <= 64
        && !voice.starts_with('-')
        && voice.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_')
}

fn default_am_time() -> String {
    "06:00".to_string()
}

fn default_pm_time() -> String {
    "12:30".to_string()
}

fn default_labs_ingest_path() -> String {
    "dropbox://inbox/{yyyy}-{mm}-{dd}-{slot}.md".to_string()
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            rss_feeds: vec![
                RssFeed {
                    name: "BBC News".to_string(),
                    url: "http://feeds.bbci.co.uk/news/rss.xml".to_string(),
                },
                RssFeed {
                    name: "Azure DevOps Blog".to_string(),
                    url: "https://devblogs.microsoft.com/devops/feed/".to_string(),
                },
                RssFeed {
                    name: "GitHub Engineering Blog".to_string(),
                    url: "https://github.blog/feed/".to_string(),
                },
                RssFeed {
                    name: "CNCF Blog".to_string(),
                    url: "https://www.cncf.io/feed/".to_string(),
                },
                RssFeed {
                    name: "Kubernetes Blog".to_string(),
                    url: "https://kubernetes.io/feed.xml".to_string(),
                },
                RssFeed {
                    name: "Google Cloud Tech Blog".to_string(),
                    url: "https://cloudblog.withgoogle.com/rss".to_string(),
                },
                RssFeed {
                    name: "HashiCorp Blog".to_string(),
                    url: "https://www.hashicorp.com/blog/feed.xml".to_string(),
                },
                RssFeed {
                    name: "Ansible Blog".to_string(),
                    url: "https://www.ansible.com/blog/rss.xml".to_string(),
                },
                RssFeed {
                    name: "Red Hat Blog".to_string(),
                    url: "https://www.redhat.com/en/blog/rss.xml".to_string(),
                },
                RssFeed {
                    name: "NGINX Blog".to_string(),
                    url: "https://www.nginx.com/blog/feed/".to_string(),
                },
                RssFeed {
                    name: "Canonical Ubuntu Blog".to_string(),
                    url: "https://ubuntu.com/blog/feed".to_string(),
                },
                RssFeed {
                    name: "Let's Do DevOps".to_string(),
                    url: "https://letsdodevops.substack.com/feed".to_string(),
                },
                RssFeed {
                    name: "DevOps Daily".to_string(),
                    url: "https://devopsdaily.substack.com/feed".to_string(),
                },
                RssFeed {
                    name: "DevOps Bulletin".to_string(),
                    url: "https://devopsbulletin.substack.com/feed".to_string(),
                },
                RssFeed {
                    name: "Terraform Blog".to_string(),
                    url: "https://www.hashicorp.com/blog/category/terraform/feed".to_string(),
                },
                RssFeed {
                    name: "DevOpsCube".to_string(),
                    url: "https://devopscube.com/feed/".to_string(),
                },
                RssFeed {
                    name: "Daily Mail".to_string(),
                    url: "https://www.dailymail.com/articles.rss".to_string(),
                },
            ],
            medium_tags: vec!["terraform".to_string()],
            silenced_sources: Vec::new(),
            source_order: Vec::new(),
            system_prompt: None,
            voice_short: None,
            voice_long: None,
            tts_engine: default_tts_engine(),
            voice_bulletin: None,
            voice_ingest: None,
            sources_short: Vec::new(),
            sources_long: Vec::new(),
            sources_bulletin: Vec::new(),
            skip_paywalled_posts: true,
            opds_enabled: true,
            llm_radio: None,
            llm_podcast: None,
            llm_tldr: None,
            llm_bulletin: None,
            enable_radio: true,
            enable_bulletin: false,
            enable_podcast: false,
            enable_tldr: true,
            bulletin_min_minutes: default_bulletin_min_minutes(),
            bulletin_max_minutes: default_bulletin_max_minutes(),
            personality_radio: true,
            personality_podcast: true,
            personality_bulletin: false,
            source_health_dead_days: 30,
            daily_run_hour: 6,
            daily_run_minute: 0,
            timezone: default_timezone(),
            radio_am_enabled: true,
            radio_am_time: default_am_time(),
            radio_pm_enabled: false,
            radio_pm_time: default_pm_time(),
            podcast_am_enabled: true,
            podcast_am_time: default_am_time(),
            podcast_pm_enabled: false,
            podcast_pm_time: default_pm_time(),
            bulletin_am_enabled: true,
            bulletin_am_time: default_am_time(),
            bulletin_pm_enabled: true,
            bulletin_pm_time: default_pm_time(),
            ingest_am_enabled: true,
            ingest_am_time: default_am_time(),
            ingest_pm_enabled: false,
            ingest_pm_time: default_pm_time(),
            dropbox_radio: false,
            dropbox_podcast: false,
            dropbox_bulletin: false,
            dropbox_ingest: false,
            dropbox_folder: String::new(),
            labs_ingest_enabled: false,
            labs_ingest_path: default_labs_ingest_path(),
            labs_ingest_notify_missing: false,
            cleanup_max_age_days: 10,
            ntfy_enabled: false,
            ntfy_server: default_ntfy_server(),
            ntfy_topic: String::new(),
            ntfy_token: None,
            ntfy_on_scheduled_run: true,
            ntfy_on_manual_run: false,
            ntfy_on_success: true,
            ntfy_on_failure: true,
            ntfy_on_token_expiry: true,
            ntfy_env_locked: Vec::new(),
            deployment_set: Vec::new(),
            runtime_overridden: Vec::new(),
            ntfy_token_set: false,
            dropbox_configured: false,
            scheduler_mode: String::new(),
        }
    }
}

// ═══════════════════════════════════════════════════════════════════
// EFFECTIVE CONFIGURATION
//
// One function — `effective_config` — answers "what settings are in force",
// and every reader (API, OPDS, schedulers, cleanup, notifications, scraper
// runs) goes through it. Layers, lowest to highest:
//
//   built-in defaults
//   ← config.json on the PVC (the Settings page)
//   ← deployment values: the `DEPLOY_CONFIG` file (a mounted ConfigMap, JSON
//     object, default /app/deploy-config.json) and `STATION_<FIELD>` env vars
//     (env wins over the file)
//   ← runtime overrides: a deployment-set value changed in the Settings page,
//     kept in memory only and lost on restart
//
// The scraper applies the same rules (scraper/station_config.py) when it can't
// reach this server.
// ═══════════════════════════════════════════════════════════════════

fn is_response_only(key: &str) -> bool {
    RESPONSE_ONLY_FIELDS.contains(&key)
}

/// Keys the deployment layers never supply: response-only fields, and the ntfy
/// token, which comes from the NTFY_TOKEN secret only.
fn is_deploy_excluded(key: &str) -> bool {
    is_response_only(key) || key == "ntfy_token"
}

fn strip_response_fields(map: &mut JsonMap) {
    for key in RESPONSE_ONLY_FIELDS {
        map.remove(*key);
    }
}

/// The built-in defaults as a JSON object, without response-only fields.
fn default_config_map() -> JsonMap {
    let mut map = match serde_json::to_value(AppConfig::default()) {
        Ok(Value::Object(m)) => m,
        _ => JsonMap::new(),
    };
    strip_response_fields(&mut map);
    map
}

/// Copy the old single daily run time into `{track}_am_time` for any track
/// whose key is absent, so installs from before per-track times keep firing at
/// the time they were using.
fn migrate_schedule_times(map: &mut JsonMap) {
    let hour = map.get("daily_run_hour").and_then(Value::as_u64);
    let minute = map.get("daily_run_minute").and_then(Value::as_u64);
    if hour.is_none() && minute.is_none() {
        return;
    }
    let time = format!(
        "{:02}:{:02}",
        hour.unwrap_or(6).min(23),
        minute.unwrap_or(0).min(59)
    );
    for track in TRACKS {
        let key = format!("{}_am_time", track);
        if !map.contains_key(&key) {
            map.insert(key, Value::String(time.clone()));
        }
    }
}

/// config.json as a JSON object (response-only fields stripped, schedule times
/// migrated). `None` when absent or unusable.
fn read_disk_config(data_dir: &Path) -> Option<JsonMap> {
    let path = data_dir.join("config.json");
    let text = match std::fs::read_to_string(&path) {
        Ok(t) => t,
        Err(e) => {
            if path.exists() {
                warn!("Cannot read config.json — using defaults: {}", e);
            }
            return None;
        }
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(mut map)) => {
            strip_response_fields(&mut map);
            migrate_schedule_times(&mut map);
            Some(map)
        }
        Ok(_) => {
            warn!("config.json is not a JSON object — using defaults (file NOT overwritten)");
            None
        }
        Err(e) => {
            warn!(
                "config.json is corrupt — using defaults (file NOT overwritten; \
                 a Save from the UI will replace it): {}",
                e
            );
            None
        }
    }
}

/// Write config.json — the only writer (startup seed and POST both use it).
///
/// Response-only fields are never written. Deployment-set keys keep whatever
/// was on disk before (or are omitted if nothing was): the deployment owns
/// their value, so the PVC must not freeze a copy of it.
fn write_config_file(
    path: &Path,
    cfg: &AppConfig,
    disk_before: Option<&JsonMap>,
    deployment_keys: &[String],
) -> std::io::Result<()> {
    let mut out = match serde_json::to_value(cfg) {
        Ok(Value::Object(m)) => m,
        _ => {
            return Err(std::io::Error::new(
                std::io::ErrorKind::Other,
                "config did not serialise to an object",
            ))
        }
    };
    strip_response_fields(&mut out);
    for key in deployment_keys {
        match disk_before.and_then(|d| d.get(key)) {
            Some(v) => {
                out.insert(key.clone(), v.clone());
            }
            None => {
                out.remove(key);
            }
        }
    }
    let json = serde_json::to_string_pretty(&Value::Object(out))
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e.to_string()))?;
    std::fs::write(path, json)
}

/// If config.json is absent (empty PVC), materialise it from the seed config
/// (`SEED_CONFIG`, default /app/seed-config.json) or the built-in defaults, so
/// every other component (the scraper's fallback path, the UI) finds a file.
/// An existing config.json always wins — UI edits are never overwritten. The
/// deployment layer is applied on read, so a fresh PVC comes back with the
/// deployment's settings.
fn ensure_config_file(data_dir: &Path) {
    let path = data_dir.join("config.json");
    if path.exists() {
        return;
    }
    let seed_path = PathBuf::from(
        std::env::var("SEED_CONFIG").unwrap_or_else(|_| "/app/seed-config.json".to_string()),
    );
    let seed: Option<JsonMap> = std::fs::read_to_string(&seed_path).ok().and_then(|s| {
        match serde_json::from_str::<Value>(&s) {
            Ok(Value::Object(m)) => {
                if serde_json::from_value::<AppConfig>(Value::Object(m.clone())).is_ok() {
                    Some(m)
                } else {
                    warn!("Seed config {:?} is invalid — ignoring it", seed_path);
                    None
                }
            }
            Ok(_) => {
                warn!("Seed config {:?} is not a JSON object — ignoring it", seed_path);
                None
            }
            Err(e) => {
                warn!("Seed config {:?} is invalid — ignoring it: {}", seed_path, e);
                None
            }
        }
    });
    let from_seed = seed.is_some();
    let mut map = seed.unwrap_or_else(default_config_map);
    strip_response_fields(&mut map);
    match serde_json::to_string_pretty(&Value::Object(map)) {
        Ok(json) => match std::fs::write(&path, json) {
            Ok(_) if from_seed => info!("Seeded config.json from {:?}", seed_path),
            Ok(_) => info!("Wrote default config.json → {:?}", path),
            Err(e) => error!("Failed to write config.json: {}", e),
        },
        Err(e) => error!("Failed to serialise config.json: {}", e),
    }
}

/// Path of the deployment's config file (a mounted ConfigMap).
fn deploy_config_path() -> PathBuf {
    PathBuf::from(
        std::env::var("DEPLOY_CONFIG").unwrap_or_else(|_| "/app/deploy-config.json".to_string()),
    )
}

/// The deployment's config file as an object; `None` when absent or unusable.
fn read_deploy_file() -> Option<JsonMap> {
    let path = deploy_config_path();
    let text = std::fs::read_to_string(&path).ok()?;
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(m)) => Some(m),
        Ok(_) => {
            warn!("Deployment config {:?} is not a JSON object — ignoring it", path);
            None
        }
        Err(e) => {
            warn!("Deployment config {:?} is not valid JSON — ignoring it: {}", path, e);
            None
        }
    }
}

/// All `STATION_*` environment variables (UTF-8 ones only).
fn station_env() -> Vec<(String, String)> {
    std::env::vars_os()
        .filter_map(|(k, v)| Some((k.into_string().ok()?, v.into_string().ok()?)))
        .filter(|(k, _)| k.starts_with("STATION_"))
        .collect()
}

/// Convert an env string to the JSON type of the field it targets.
///
/// Strings stay raw (so "0612" stays a string); bools accept
/// true/false/1/0/yes/no/on/off; numbers parse as numbers; lists and objects
/// parse as JSON (lists also accept a comma-separated string). Fields whose
/// current value is null (or unknown): JSON if it parses, else the string.
fn coerce_env_value(raw: &str, current: Option<&Value>) -> Result<Value, String> {
    let trimmed = raw.trim();
    match current {
        Some(Value::Bool(_)) => match trimmed.to_ascii_lowercase().as_str() {
            "1" | "true" | "yes" | "on" => Ok(Value::Bool(true)),
            "0" | "false" | "no" | "off" => Ok(Value::Bool(false)),
            _ => Err("not a boolean".to_string()),
        },
        Some(Value::Number(n)) => {
            if n.is_f64() {
                let f: f64 = trimmed.parse().map_err(|_| "not a number".to_string())?;
                serde_json::Number::from_f64(f)
                    .map(Value::Number)
                    .ok_or_else(|| "not a finite number".to_string())
            } else {
                trimmed
                    .parse::<i64>()
                    .map(Value::from)
                    .map_err(|_| "not an integer".to_string())
            }
        }
        Some(Value::String(_)) => Ok(Value::String(raw.to_string())),
        Some(Value::Array(_)) => {
            if trimmed.starts_with('[') {
                match serde_json::from_str::<Value>(trimmed) {
                    Ok(v @ Value::Array(_)) => Ok(v),
                    _ => Err("expected a JSON list".to_string()),
                }
            } else {
                Ok(Value::Array(
                    trimmed
                        .split(',')
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .map(|s| Value::String(s.to_string()))
                        .collect(),
                ))
            }
        }
        Some(Value::Object(_)) => match serde_json::from_str::<Value>(trimmed) {
            Ok(v @ Value::Object(_)) => Ok(v),
            _ => Err("expected a JSON object".to_string()),
        },
        Some(Value::Null) | None => Ok(serde_json::from_str::<Value>(trimmed)
            .unwrap_or_else(|_| Value::String(raw.to_string()))),
    }
}

/// The values the deployment supplies, typed against the stored config. File
/// values first, then env (env wins). Only known setting names count.
fn deployment_values(
    base: &JsonMap,
    defaults: &JsonMap,
    file: Option<&JsonMap>,
    env: &[(String, String)],
) -> JsonMap {
    let mut values = JsonMap::new();
    if let Some(file) = file {
        for (key, value) in file {
            if key.starts_with('_') || is_deploy_excluded(key) {
                continue;
            }
            if !defaults.contains_key(key) {
                warn!("Deployment config sets unknown setting '{}' — ignored", key);
                continue;
            }
            values.insert(key.clone(), value.clone());
        }
    }
    for (env_key, raw) in env {
        let Some(name) = env_key.strip_prefix("STATION_") else {
            continue;
        };
        if name == "CONFIG_URL" || name == "CONFIG_FILE" {
            continue;
        }
        let key = name.to_ascii_lowercase();
        if raw.trim().is_empty() || is_deploy_excluded(&key) || !defaults.contains_key(&key) {
            continue;
        }
        let coerced = coerce_env_value(raw, values.get(&key).or_else(|| base.get(&key)));
        match coerced {
            Ok(v) => {
                values.insert(key, v);
            }
            Err(e) => warn!("Ignoring {}: {}", env_key, e),
        }
    }
    values
}

/// The result of layering: the merged settings, the deployment's own values
/// and which of those the user has overridden at runtime.
struct Layered {
    map: JsonMap,
    deployment: JsonMap,
    overridden: Vec<String>,
}

/// Pure layering (no I/O, no process env) so the rules are testable.
fn layer_config(
    disk: Option<&JsonMap>,
    deploy_file: Option<&JsonMap>,
    env: &[(String, String)],
    overrides: &JsonMap,
) -> Layered {
    let defaults = default_config_map();
    let mut base = defaults.clone();
    if let Some(disk) = disk {
        let mut disk = disk.clone();
        migrate_schedule_times(&mut disk);
        for (k, v) in disk {
            if !is_response_only(&k) {
                base.insert(k, v);
            }
        }
    }
    let deployment = deployment_values(&base, &defaults, deploy_file, env);
    let mut map = base;
    for (k, v) in &deployment {
        map.insert(k.clone(), v.clone());
    }
    let mut overridden = Vec::new();
    for (k, v) in overrides {
        // Only deployment-set keys can be overridden; anything else is stale.
        if deployment.contains_key(k) {
            map.insert(k.clone(), v.clone());
            overridden.push(k.clone());
        }
    }
    overridden.sort();
    Layered { map, deployment, overridden }
}

/// The settings in force, as a typed struct and as a JSON object.
#[derive(Clone)]
struct Effective {
    cfg: AppConfig,
    /// The layered JSON object (before ntfy env overrides); schedule code
    /// reads `{track}_{slot}_time` style keys from it.
    map: JsonMap,
    deployment_set: Vec<String>,
    runtime_overridden: Vec<String>,
}

fn try_layer(
    disk: Option<&JsonMap>,
    deploy_file: Option<&JsonMap>,
    env: &[(String, String)],
    overrides: &JsonMap,
) -> Option<(Layered, AppConfig)> {
    let layered = layer_config(disk, deploy_file, env, overrides);
    match serde_json::from_value::<AppConfig>(Value::Object(layered.map.clone())) {
        Ok(cfg) => Some((layered, cfg)),
        Err(e) => {
            warn!("Layered configuration is invalid ({}) — falling back a layer", e);
            None
        }
    }
}

/// Layer and validate, degrading layer by layer (overrides → deployment →
/// config.json → defaults) so one bad value can never take the server down.
fn build_effective(
    disk: Option<&JsonMap>,
    deploy_file: Option<&JsonMap>,
    env: &[(String, String)],
    overrides: &JsonMap,
) -> Effective {
    let empty = JsonMap::new();
    let (layered, cfg) = try_layer(disk, deploy_file, env, overrides)
        .or_else(|| try_layer(disk, deploy_file, env, &empty))
        .or_else(|| try_layer(disk, None, &[], &empty))
        .or_else(|| try_layer(None, None, &[], &empty))
        .unwrap_or_else(|| (layer_config(None, None, &[], &empty), AppConfig::default()));
    let mut deployment_set: Vec<String> = layered.deployment.keys().cloned().collect();
    deployment_set.sort();
    Effective {
        cfg,
        map: layered.map,
        deployment_set,
        runtime_overridden: layered.overridden,
    }
}

fn env_non_empty(key: &str) -> Option<String> {
    std::env::var(key)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

static LEGACY_TOKEN_WARNED: AtomicBool = AtomicBool::new(false);

/// THE config read. Everything that needs a setting calls this.
fn effective_config(state: &AppState) -> Effective {
    ensure_config_file(&state.data_dir);
    let disk = read_disk_config(&state.data_dir);
    let deploy_file = read_deploy_file();
    let env = station_env();
    let overrides = state.overrides_snapshot();
    let mut eff = build_effective(disk.as_ref(), deploy_file.as_ref(), &env, &overrides);

    // A token already stored in config.json still works (one-time warning);
    // new tokens come from the NTFY_TOKEN secret only.
    if eff.cfg.ntfy_token.as_deref().is_some_and(|t| !t.trim().is_empty())
        && env_non_empty("NTFY_TOKEN").is_none()
        && !LEGACY_TOKEN_WARNED.swap(true, Ordering::Relaxed)
    {
        warn!(
            "ntfy_token is set in config.json — deprecated. Supply it through the \
             NTFY_TOKEN secret instead; the stored value is used as a fallback only."
        );
    }
    apply_ntfy_env_overrides(&mut eff.cfg);
    eff
}

/// Settings in force, typed. Convenience wrapper for readers that only need the struct.
fn load_app_config(state: &AppState) -> AppConfig {
    effective_config(state).cfg
}

/// Which ntfy connection fields the environment is currently supplying.
fn ntfy_env_locked() -> Vec<String> {
    [
        ("NTFY_SERVER", "server"),
        ("NTFY_TOPIC", "topic"),
        ("NTFY_TOKEN", "token"),
        ("NTFY_ENABLED", "enabled"),
    ]
    .iter()
    .filter(|(var, _)| env_non_empty(var).is_some())
    .map(|(_, field)| field.to_string())
    .collect()
}

fn dropbox_configured() -> bool {
    env_non_empty("DROPBOX_APP_KEY").is_some() && env_non_empty("DROPBOX_REFRESH_TOKEN").is_some()
}

impl Effective {
    /// The `GET /api/config` body: effective settings plus the response-only
    /// fields. The ntfy token is never included.
    fn response(&self) -> AppConfig {
        let mut c = self.cfg.clone();
        c.ntfy_token_set = c.ntfy_token.as_deref().is_some_and(|t| !t.trim().is_empty());
        c.ntfy_token = None;
        c.deployment_set = self.deployment_set.clone();
        c.runtime_overridden = self.runtime_overridden.clone();
        c.ntfy_env_locked = ntfy_env_locked();
        c.dropbox_configured = dropbox_configured();
        c.scheduler_mode = if is_k8s_mode() { "k8s" } else { "internal" }.to_string();
        c
    }
}

/// Write the effective config (no secrets, no response-only fields) to a temp
/// file outside DATA_DIR for a locally forked scraper run. Returns its path.
fn write_run_config(eff: &Effective) -> Option<PathBuf> {
    let mut map = match serde_json::to_value(&eff.cfg) {
        Ok(Value::Object(m)) => m,
        _ => return None,
    };
    strip_response_fields(&mut map);
    map.insert("ntfy_token".to_string(), Value::Null);
    let timestamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_micros())
        .unwrap_or(0);
    let path = std::env::temp_dir().join(format!(
        "station-config-{}-{}.json",
        std::process::id(),
        timestamp
    ));
    let json = serde_json::to_string(&Value::Object(map)).ok()?;
    match std::fs::write(&path, json) {
        Ok(_) => Some(path),
        Err(e) => {
            warn!("Cannot write run config {:?}: {} — scraper will fetch it itself", path, e);
            None
        }
    }
}

/// Numbers compare by value (6 == 6.0); everything else structurally.
fn values_equivalent(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => x.as_f64() == y.as_f64(),
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y.iter()).all(|(p, q)| values_equivalent(p, q))
        }
        _ => a == b,
    }
}

/// Let the environment override the ntfy connection settings.
///
/// The topic and token are credentials, and config.json lives on a PVC — so it
/// cannot be managed from git and is lost with the volume. Reading them from the
/// environment instead lets them come from a secret store (Vault via
/// ExternalSecret) while the UI keeps owning every other setting.
///
/// Supplying NTFY_TOPIC also switches notifications on: an operator who injected
/// a topic clearly wants them, and `ntfy_enabled` defaults to false, which would
/// otherwise silently discard every message. Set NTFY_ENABLED=false to override
/// that.
fn apply_ntfy_env_overrides(cfg: &mut AppConfig) {
    if let Some(server) = env_non_empty("NTFY_SERVER") {
        cfg.ntfy_server = server;
    }
    if let Some(topic) = env_non_empty("NTFY_TOPIC") {
        cfg.ntfy_topic = topic;
        cfg.ntfy_enabled = true;
    }
    if let Some(token) = env_non_empty("NTFY_TOKEN") {
        cfg.ntfy_token = Some(token);
    }
    // Explicit switch always wins, so the injected topic can be muted without
    // tearing the secret back out of the deployment.
    if let Some(enabled) = env_non_empty("NTFY_ENABLED") {
        cfg.ntfy_enabled = matches!(
            enabled.to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        );
    }
}

// ═══════════════════════════════════════════════════════════════════
// SCHEDULE LOGIC (pure — no clock, no I/O)
// ═══════════════════════════════════════════════════════════════════

fn map_bool(map: &JsonMap, key: &str, default: bool) -> bool {
    map.get(key).and_then(Value::as_bool).unwrap_or(default)
}

fn map_str<'a>(map: &'a JsonMap, key: &str) -> Option<&'a str> {
    map.get(key).and_then(Value::as_str)
}

/// Is this output switched on at all (independent of any slot)?
fn track_enabled(map: &JsonMap, track: &str) -> bool {
    match track {
        "radio" => map_bool(map, "enable_radio", true),
        "bulletin" => map_bool(map, "enable_bulletin", false),
        "podcast" => map_bool(map, "enable_podcast", false),
        "ingest" => map_bool(map, "labs_ingest_enabled", false),
        _ => false,
    }
}

fn slot_enabled(map: &JsonMap, track: &str, slot: &str) -> bool {
    map_bool(map, &format!("{}_{}_enabled", track, slot), false)
}

/// "HH:MM" → (hour, minute).
fn parse_hhmm(s: &str) -> Option<(u32, u32)> {
    let (h, m) = s.trim().split_once(':')?;
    let h: u32 = h.trim().parse().ok()?;
    let m: u32 = m.trim().parse().ok()?;
    if h < 24 && m < 60 {
        Some((h, m))
    } else {
        None
    }
}

fn parse_tz(name: &str) -> Option<Tz> {
    name.trim().parse::<Tz>().ok()
}

/// Tracks whose `{track}_{slot}` time is exactly this local hour:minute and
/// which are enabled for that slot.
fn due_tracks(map: &JsonMap, slot: &str, hour: u32, minute: u32) -> Vec<&'static str> {
    let mut out = Vec::new();
    for track in TRACKS {
        if !track_enabled(map, track) || !slot_enabled(map, track, slot) {
            continue;
        }
        let at = map_str(map, &format!("{}_{}_time", track, slot)).and_then(parse_hhmm);
        if at == Some((hour, minute)) {
            out.push(track);
        }
    }
    out
}

/// The `RUN_TRACKS` list for a scheduled run: the due tracks plus the TLDR
/// when enabled and (slot is am, or radio/podcast is due) — the scraper's own
/// rule.
fn scheduled_tracks(map: &JsonMap, slot: &str, mut due: Vec<&'static str>) -> Vec<&'static str> {
    if !due.is_empty()
        && map_bool(map, "enable_tldr", true)
        && (slot == "am" || due.contains(&"radio") || due.contains(&"podcast"))
    {
        due.push("tldr");
    }
    due
}

/// A manual "Run Scraper": the slot by the local hour and every enabled
/// track, plus the TLDR when enabled.
fn manual_run(map: &JsonMap, now: DateTime<Utc>, tz: Tz) -> (&'static str, Vec<&'static str>) {
    let slot = if now.with_timezone(&tz).hour() < 12 { "am" } else { "pm" };
    let mut tracks: Vec<&'static str> =
        TRACKS.iter().copied().filter(|t| track_enabled(map, t)).collect();
    if map_bool(map, "enable_tldr", true) {
        tracks.push("tldr");
    }
    (slot, tracks)
}

/// A scheduled run waiting for the scraper to be free.
#[derive(Debug, Clone, PartialEq)]
struct PendingRun {
    slot: &'static str,
    tracks: Vec<&'static str>,
    time: String,
    queued_at: DateTime<Utc>,
}

/// How long a queued trigger waits for a busy scraper before it is dropped.
const PENDING_MAX_MINUTES: i64 = 60;

/// Scheduler bookkeeping: what already fired, and what is waiting.
#[derive(Default)]
struct ScheduleState {
    fired: HashSet<(String, &'static str, String)>,
    pending: VecDeque<PendingRun>,
}

impl ScheduleState {
    /// Look at the clock; queue a run for each slot that has tracks due at this
    /// local minute and has not fired for (date, slot, time) yet. Tracks due
    /// at the same minute in one slot run together. Returns how many were queued.
    fn collect_due(&mut self, map: &JsonMap, now: DateTime<Utc>, tz: Tz) -> usize {
        let local = now.with_timezone(&tz);
        let date = local.format("%Y-%m-%d").to_string();
        self.fired.retain(|(d, _, _)| *d == date);
        let (hour, minute) = (local.hour(), local.minute());
        let time = format!("{:02}:{:02}", hour, minute);
        let mut queued = 0;
        for slot in SLOTS {
            let due = due_tracks(map, slot, hour, minute);
            if due.is_empty() {
                continue;
            }
            if !self.fired.insert((date.clone(), slot, time.clone())) {
                continue;
            }
            self.pending.push_back(PendingRun {
                slot,
                tracks: scheduled_tracks(map, slot, due),
                time: time.clone(),
                queued_at: now,
            });
            queued += 1;
        }
        queued
    }

    /// The next run to start, after dropping any that waited too long.
    fn take_next(&mut self, now: DateTime<Utc>) -> Option<PendingRun> {
        self.pending.retain(|p| {
            let keep = now - p.queued_at <= Duration::minutes(PENDING_MAX_MINUTES);
            if !keep {
                warn!(
                    "Scheduler: dropping {} {} run queued at {} — scraper stayed busy for over {} min",
                    p.slot, p.time, p.queued_at, PENDING_MAX_MINUTES
                );
            }
            keep
        });
        self.pending.pop_front()
    }
}

/// Env names for the CronJobs the watcher follows.
fn parse_cronjob_names(raw: Option<&str>) -> Vec<String> {
    let names: Vec<String> = raw
        .unwrap_or("news-scraper,news-scraper-pm")
        .split(',')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    if names.is_empty() {
        vec!["news-scraper".to_string(), "news-scraper-pm".to_string()]
    } else {
        names
    }
}

fn k8s_cronjob_names() -> Vec<String> {
    parse_cronjob_names(std::env::var("K8S_CRONJOB_NAMES").ok().as_deref())
}

/// Top-level API response wrapping an ordered list of media entries.
#[derive(Serialize)]
struct MediaListResponse {
    /// Entries are sorted newest-first.
    dates: Vec<MediaEntry>,
}

// ═══════════════════════════════════════════════════════════════════
// MEDIA LISTING
// ═══════════════════════════════════════════════════════════════════

/// The date key of a briefing sidecar name: `news-bulletin-<key>.json` or
/// `ingest-<key>.json`. Anything else (including `articles-*.json`) → None.
fn briefing_sidecar_key(name: &str) -> Option<&str> {
    let stem = name.strip_suffix(".json")?;
    let key = stem
        .strip_prefix("news-bulletin-")
        .or_else(|| stem.strip_prefix("ingest-"))?;
    if key.is_empty() || key.contains('/') || key.contains('\\') || key.starts_with('.') {
        None
    } else {
        Some(key)
    }
}

/// Is this a briefing audio folder name (`news-bulletin-<key>` / `ingest-<key>`)?
fn is_briefing_folder(name: &str) -> bool {
    let key = name
        .strip_prefix("news-bulletin-")
        .or_else(|| name.strip_prefix("ingest-"));
    matches!(key, Some(k) if !k.is_empty() && !k.contains('.'))
}

/// Scan `data_dir` and group files by their embedded YYYYMMDD date.
///
/// Recognised filename patterns:
///   - `daily-news-YYYYMMDD.epub`
///   - `short-radio-YYYYMMDD.mp3`
///   - `long-podcast-YYYYMMDD.mp3`
///   - `news-bulletin-<key>.json` / `ingest-<key>.json` (briefing sidecars;
///     their audio lives in the folder of the same name)
fn list_media_files(data_dir: &Path) -> Vec<MediaEntry> {
    // BTreeMap ensures dates are iterated in lexicographic (chronological) order.
    let mut groups: BTreeMap<String, MediaEntry> = BTreeMap::new();

    let date_re = Regex::new(r"(\d{8}-\d{6}|\d{8})").expect("Invalid date regex");

    let read_dir = match std::fs::read_dir(data_dir) {
        Ok(rd) => rd,
        Err(e) => {
            warn!("Cannot read data directory {:?}: {}", data_dir, e);
            return Vec::new();
        }
    };

    for entry in read_dir.flatten() {
        let file_name = entry.file_name().to_string_lossy().to_string();

        // Only process recognised file types (sidecars are matched by name,
        // so articles-*.json and the state files never create a group)
        let is_sidecar = briefing_sidecar_key(&file_name).is_some();
        if !file_name.ends_with(".epub") && !file_name.ends_with(".mp3") && !is_sidecar {
            continue;
        }
        // Briefing folders share the date pattern; only regular files count
        if !entry.path().is_file() {
            continue;
        }

        // Extract the 8-digit date embedded in the filename
        let date = match date_re.find(&file_name) {
            Some(m) => m.as_str().to_string(),
            None    => continue,
        };

        let media = groups.entry(date.clone()).or_insert_with(|| MediaEntry {
            date:    date.clone(),
            epub:    None,
            tldr:    None,
            radio:   None,
            podcast: None,
            bulletin: None,
            ingest:  None,
        });

        if file_name.starts_with("daily-news-") && file_name.ends_with(".epub") {
            // The -x4 variant (images stripped) is OPDS-only; the dashboard
            // download always gets the full edition
            if !file_name.ends_with("-x4.epub") {
                media.epub = Some(file_name);
            }
        } else if file_name.starts_with("daily-tldr-") && file_name.ends_with(".epub") {
            media.tldr = Some(file_name);
        } else if file_name.starts_with("short-radio-") && file_name.ends_with(".mp3") {
            media.radio = Some(file_name);
        } else if file_name.starts_with("long-podcast-") && file_name.ends_with(".mp3") {
            media.podcast = Some(file_name);
        } else if file_name.starts_with("news-bulletin-") && is_sidecar {
            media.bulletin = Some(file_name);
        } else if file_name.starts_with("ingest-") && is_sidecar {
            media.ingest = Some(file_name);
        }
    }

    // Collect and reverse so newest dates appear first
    let mut entries: Vec<MediaEntry> = groups.into_values().collect();
    entries.reverse();
    entries
}

/// Every bulletin / ingest sidecar's JSON plus `sidecar` (file name) and
/// `folder` (the audio folder, = sidecar name without `.json`), newest first.
/// Unparsable sidecars are skipped with a warning.
fn list_briefings(data_dir: &Path) -> Vec<Value> {
    let read_dir = match std::fs::read_dir(data_dir) {
        Ok(rd) => rd,
        Err(e) => {
            warn!("Cannot read data directory {:?}: {}", data_dir, e);
            return Vec::new();
        }
    };

    // (sort key, file name, value)
    let mut found: Vec<(String, String, Value)> = Vec::new();
    for entry in read_dir.flatten() {
        let file_name = entry.file_name().to_string_lossy().to_string();
        let Some(key) = briefing_sidecar_key(&file_name) else {
            continue;
        };
        if !entry.path().is_file() {
            continue;
        }
        let key = key.to_string();
        let parsed = std::fs::read_to_string(entry.path())
            .map_err(|e| e.to_string())
            .and_then(|s| serde_json::from_str::<Value>(&s).map_err(|e| e.to_string()));
        match parsed {
            Ok(Value::Object(mut obj)) => {
                let folder = file_name.trim_end_matches(".json").to_string();
                obj.insert("sidecar".to_string(), Value::String(file_name.clone()));
                obj.insert("folder".to_string(), Value::String(folder));
                found.push((key, file_name, Value::Object(obj)));
            }
            Ok(_) => warn!("Skipping briefing sidecar {}: not a JSON object", file_name),
            Err(e) => warn!("Skipping unparsable briefing sidecar {}: {}", file_name, e),
        }
    }

    // Newest first by the date key (not the file name: that would put every
    // `ingest-*` ahead of every `news-bulletin-*`); name breaks ties.
    found.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));
    found.into_iter().map(|(_, _, v)| v).collect()
}

// ═══════════════════════════════════════════════════════════════════
// /media ALLOW-LIST
// ═══════════════════════════════════════════════════════════════════

/// Decode %XX escapes (invalid ones are kept literally).
fn percent_decode(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let hi = (bytes[i + 1] as char).to_digit(16);
            let lo = (bytes[i + 2] as char).to_digit(16);
            if let (Some(hi), Some(lo)) = (hi, lo) {
                out.push((hi * 16 + lo) as u8);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// May this (already percent-decoded) path below `/media` be served?
///
/// Only `.mp3` / `.epub` files, briefing sidecars (`news-bulletin-*.json`,
/// `ingest-*.json`) and files inside `news-bulletin-*/` and `ingest-*/`
/// folders. Config, state files, article snapshots, dotfiles and traversal
/// are all refused.
fn is_servable_media_path(decoded: &str) -> bool {
    if decoded.contains('\0') || decoded.contains('\\') {
        return false;
    }
    let trimmed = decoded.trim_start_matches('/');
    if trimmed.is_empty() {
        return false;
    }
    let segments: Vec<&str> = trimmed.split('/').collect();
    // No empty, dot or dot-prefixed segment anywhere (covers "..", ".env", "//")
    if segments.iter().any(|s| s.is_empty() || s.starts_with('.')) {
        return false;
    }
    if segments.len() == 1 {
        let name = segments[0];
        return name.ends_with(".mp3")
            || name.ends_with(".epub")
            || briefing_sidecar_key(name).is_some();
    }
    is_briefing_folder(segments[0])
}

/// Middleware in front of the `/media` file server (`nest_service` has already
/// stripped the `/media` prefix, so this sees the path inside the data dir).
async fn media_guard(
    req: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    let decoded = percent_decode(req.uri().path());
    if !is_servable_media_path(&decoded) {
        return StatusCode::NOT_FOUND.into_response();
    }
    next.run(req).await
}


// ═══════════════════════════════════════════════════════════════════
// ROUTE HANDLERS
// ═══════════════════════════════════════════════════════════════════

/// Version information response.
#[derive(Debug, Serialize, Deserialize)]
struct VersionResponse {
    version: String,
    date: String,
    git_sha: String,
    build_date: String,
}

/// `GET /api/version` — return the running image's build identity.
///
/// `git_sha` / `build_date` are baked in at image build time via
/// `--build-arg` (see build-image.yml); "dev"/"unknown" when running
/// outside that pipeline (e.g. `cargo run` locally).
async fn handle_version() -> Json<VersionResponse> {
    let date = Utc::now().format("%Y-%m-%d").to_string();
    Json(VersionResponse {
        version: env!("CARGO_PKG_VERSION").to_string(),
        date,
        git_sha: std::env::var("GIT_SHA").unwrap_or_else(|_| "dev".to_string()),
        build_date: std::env::var("BUILD_DATE").unwrap_or_else(|_| "unknown".to_string()),
    })
}

/// `GET /api/media` — return a JSON list of all available media grouped by date.
async fn handle_list_media(
    State(state): State<AppState>,
) -> Result<Json<MediaListResponse>, StatusCode> {
    let dates = list_media_files(&state.data_dir);
    Ok(Json(MediaListResponse { dates }))
}

/// Minimal XML entity escaping for text nodes and attribute values.
fn xml_escape(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}

/// `GET /opds` — OPDS 1.2 acquisition feed of every generated EPUB, newest
/// first, so e-readers (the X4's Crosspoint OPDS browser, KOReader, etc.)
/// can pull books themselves instead of us pushing files to the device.
///
/// No auth for now — the station lives on a trusted home network. If that
/// ever changes, wrap this route and /media in basic-auth middleware.
async fn handle_opds(State(state): State<AppState>) -> Result<impl IntoResponse, StatusCode> {
    // Honour the Settings toggle — read fresh each request so flipping it
    // takes effect immediately, no restart needed. Goes through the effective
    // config, so a deployment-set `opds_enabled` applies here too.
    let enabled = effective_config(&state).cfg.opds_enabled;
    if !enabled {
        return Err(StatusCode::NOT_FOUND);
    }

    // (filename, modified) for every epub in the data dir
    let mut books: Vec<(String, DateTime<Utc>)> = Vec::new();
    if let Ok(read_dir) = std::fs::read_dir(&*state.data_dir) {
        for entry in read_dir.flatten() {
            let file_name = entry.file_name().to_string_lossy().to_string();
            if !file_name.ends_with(".epub") {
                continue;
            }
            let mtime = entry
                .metadata()
                .ok()
                .and_then(|m| m.modified().ok())
                .map(DateTime::<Utc>::from)
                .unwrap_or_else(Utc::now);
            books.push((file_name, mtime));
        }
    }
    // E-readers are offline: prefer the -x4 variant (images stripped) and
    // hide the full edition when its -x4 twin exists. Editions predating the
    // variant split still appear as themselves.
    let names: std::collections::HashSet<String> =
        books.iter().map(|(n, _)| n.clone()).collect();
    books.retain(|(n, _)| {
        n.ends_with("-x4.epub")
            || !names.contains(&n.replace(".epub", "-x4.epub"))
    });
    books.sort_by(|a, b| b.1.cmp(&a.1)); // newest first

    let feed_updated = books
        .first()
        .map(|(_, m)| *m)
        .unwrap_or_else(Utc::now)
        .to_rfc3339();

    let date_re = Regex::new(r"\d{8}").expect("Invalid date regex");
    let mut entries = String::new();
    for (file_name, mtime) in &books {
        // Compact titles — e-reader lists truncate long ones, and the date
        // is the part that matters: yymmdd-news-ai / yymmdd-newsTLDR-ai
        let title = match date_re.find(file_name) {
            Some(m) => {
                let yymmdd = &m.as_str()[2..];
                if file_name.starts_with("daily-tldr-") {
                    format!("{}-newsTLDR-ai", yymmdd)
                } else {
                    format!("{}-news-ai", yymmdd)
                }
            }
            None => file_name.clone(),
        };
        // No per-entry <author>: CrossPoint names downloads
        // "{author} - {title}.epub", so an author string just bloats the
        // filename. The feed-level <author> below keeps the Atom feed valid.
        entries.push_str(&format!(
            r#"  <entry>
    <id>urn:my-news-station:{id}</id>
    <title>{title}</title>
    <updated>{updated}</updated>
    <link rel="http://opds-spec.org/acquisition" href="/media/{href}" type="application/epub+zip"/>
  </entry>
"#,
            id = xml_escape(file_name),
            title = xml_escape(&title),
            updated = mtime.to_rfc3339(),
            href = xml_escape(file_name),
        ));
    }

    let feed = format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:my-news-station:catalog</id>
  <title>My News Station</title>
  <updated>{feed_updated}</updated>
  <author><name>AI News Station</name></author>
  <link rel="self" href="/opds" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="start" href="/opds" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
{entries}</feed>
"#
    );

    Ok((
        [(
            axum::http::header::CONTENT_TYPE,
            "application/atom+xml;profile=opds-catalog;kind=acquisition",
        )],
        feed,
    ))
}

/// `GET /api/config` — the effective settings (defaults ← config.json ←
/// deployment ← runtime overrides) plus the response-only fields. The ntfy
/// token is never included.
async fn handle_get_config(
    State(state): State<AppState>,
) -> Json<AppConfig> {
    Json(effective_config(&state).response())
}

/// `POST /api/config` — partial merge into config.json.
///
/// Merges onto the existing on-disk config at the JSON-object level rather
/// than trusting the payload as the complete state: almost every AppConfig
/// field has `#[serde(default)]`, so a payload missing a field (a stale
/// browser tab, a partial save from one settings panel) would otherwise
/// silently reset that field to its zero value and wipe it on write.
///
/// Keys the deployment supplies are never written to config.json: a value
/// equal to the deployment's clears any runtime override, a different value
/// becomes an in-memory override (lost on restart). Response-only fields and
/// `ntfy_token` are dropped from the payload.
async fn handle_post_config(
    State(state): State<AppState>,
    Json(payload): Json<Value>,
) -> Result<StatusCode, StatusCode> {
    let Value::Object(mut payload_obj) = payload else {
        return Err(StatusCode::BAD_REQUEST);
    };
    strip_response_fields(&mut payload_obj);
    payload_obj.remove("ntfy_token");

    ensure_config_file(&state.data_dir);
    let path = state.data_dir.join("config.json");
    let disk = read_disk_config(&state.data_dir);
    let deploy_file = read_deploy_file();
    let env = station_env();
    let deployment = layer_config(disk.as_ref(), deploy_file.as_ref(), &env, &JsonMap::new())
        .deployment;
    let deployment_keys: Vec<String> = deployment.keys().cloned().collect();

    // Start from the defaults so a stored file that predates some keys (or
    // lacks the required lists) still validates; stored values win over them.
    let mut merged = default_config_map();
    if let Some(stored) = &disk {
        for (k, v) in stored {
            merged.insert(k.clone(), v.clone());
        }
    }
    let mut overrides = state.overrides_snapshot();
    for (key, value) in payload_obj {
        match deployment.get(&key) {
            Some(deployed) => {
                if values_equivalent(&value, deployed) {
                    overrides.remove(&key);
                } else {
                    overrides.insert(key, value);
                }
            }
            None => {
                merged.insert(key, value);
            }
        }
    }
    // Overrides only make sense for keys the deployment still supplies.
    overrides.retain(|k, _| deployment.contains_key(k));

    // Validate before committing anything: the stored settings, and the
    // effective result with the overrides applied, must both deserialize.
    let validated: AppConfig = serde_json::from_value(Value::Object(merged.clone()))
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    let layered = layer_config(Some(&merged), deploy_file.as_ref(), &env, &overrides);
    serde_json::from_value::<AppConfig>(Value::Object(layered.map))
        .map_err(|_| StatusCode::BAD_REQUEST)?;

    match write_config_file(&path, &validated, disk.as_ref(), &deployment_keys) {
        Ok(_) => {
            *state.overrides.write().unwrap_or_else(|e| e.into_inner()) = overrides;
            info!("Successfully saved new configuration to {:?}", path);
            Ok(StatusCode::OK)
        }
        Err(e) => {
            error!("Failed to write config.json: {}", e);
            Err(StatusCode::INTERNAL_SERVER_ERROR)
        }
    }
}

#[derive(Deserialize, Default)]
struct ClearOverridesRequest {
    /// Keys to revert to the deployment value; empty = all of them.
    #[serde(default)]
    keys: Vec<String>,
}

/// `POST /api/config/overrides/clear` — drop runtime overrides.
async fn handle_clear_overrides(
    State(state): State<AppState>,
    Json(req): Json<ClearOverridesRequest>,
) -> StatusCode {
    let mut overrides = state.overrides.write().unwrap_or_else(|e| e.into_inner());
    if req.keys.is_empty() {
        overrides.clear();
    } else {
        for key in &req.keys {
            overrides.remove(key);
        }
    }
    StatusCode::OK
}

/// `GET /api/briefings` — bulletin and ingest sidecars, newest first.
async fn handle_list_briefings(State(state): State<AppState>) -> Json<Value> {
    let data_dir = Arc::clone(&state.data_dir);
    let briefings = tokio::task::spawn_blocking(move || list_briefings(&data_dir))
        .await
        .unwrap_or_default();
    Json(serde_json::json!({ "briefings": briefings }))
}

/// `GET /onair` — the On Air player page.
async fn handle_onair(State(state): State<AppState>) -> impl IntoResponse {
    match tokio::fs::read_to_string(state.frontend_dir.join("onair.html")).await {
        Ok(html) => Html(html).into_response(),
        Err(_) => StatusCode::NOT_FOUND.into_response(),
    }
}

#[derive(Serialize)]
struct DropboxTestResponse {
    ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    account: Option<String>,
}

/// Refresh a Dropbox access token and read the account name. Errors are
/// plain text safe to show; secrets are never included.
async fn dropbox_check() -> Result<String, String> {
    let app_key = env_non_empty("DROPBOX_APP_KEY").ok_or("DROPBOX_APP_KEY is not set")?;
    let refresh_token =
        env_non_empty("DROPBOX_REFRESH_TOKEN").ok_or("DROPBOX_REFRESH_TOKEN is not set")?;
    let app_secret = env_non_empty("DROPBOX_APP_SECRET");

    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(15))
        .build()
        .map_err(|e| format!("Cannot build HTTP client: {}", e))?;

    let mut form: Vec<(&str, &str)> = vec![
        ("grant_type", "refresh_token"),
        ("refresh_token", refresh_token.as_str()),
        ("client_id", app_key.as_str()),
    ];
    if let Some(secret) = app_secret.as_deref() {
        form.push(("client_secret", secret));
    }
    let resp = client
        .post("https://api.dropboxapi.com/oauth2/token")
        .form(&form)
        .send()
        .await
        .map_err(|e| format!("Token request failed: {}", e))?;
    let status = resp.status();
    let body: Value = resp.json().await.unwrap_or(Value::Null);
    if !status.is_success() {
        let reason = body
            .get("error_description")
            .or_else(|| body.get("error"))
            .and_then(Value::as_str)
            .unwrap_or("no detail");
        return Err(format!(
            "Dropbox refused the token refresh ({}): {}",
            status,
            reason.chars().take(200).collect::<String>()
        ));
    }
    let access_token = body
        .get("access_token")
        .and_then(Value::as_str)
        .ok_or_else(|| "Dropbox token response had no access_token".to_string())?
        .to_string();

    // users/get_current_account takes no arguments: POST with no body.
    let resp = client
        .post("https://api.dropboxapi.com/2/users/get_current_account")
        .bearer_auth(&access_token)
        .send()
        .await
        .map_err(|e| format!("Account request failed: {}", e))?;
    let status = resp.status();
    let body: Value = resp.json().await.unwrap_or(Value::Null);
    if !status.is_success() {
        return Err(format!("Dropbox account lookup failed ({})", status));
    }
    let name = body
        .get("name")
        .and_then(|n| n.get("display_name"))
        .and_then(Value::as_str)
        .or_else(|| body.get("email").and_then(Value::as_str))
        .unwrap_or("connected");
    Ok(name.to_string())
}

/// `POST /api/dropbox/test` — check the Dropbox connection from the environment.
async fn handle_dropbox_test() -> Json<DropboxTestResponse> {
    match dropbox_check().await {
        Ok(account) => Json(DropboxTestResponse { ok: true, error: None, account: Some(account) }),
        Err(e) => {
            warn!("Dropbox test failed: {}", e);
            Json(DropboxTestResponse { ok: false, error: Some(e), account: None })
        }
    }
}

/// `GET /api/sources/activity` — read and return source activity (last seen dates) from data/source_activity.json
async fn handle_get_source_activity(
    State(state): State<AppState>,
) -> Result<Json<serde_json::Value>, StatusCode> {
    let path = state.data_dir.join("source_activity.json");
    if path.exists() {
        if let Ok(content) = std::fs::read_to_string(&path) {
            if let Ok(activity) = serde_json::from_str::<serde_json::Value>(&content) {
                return Ok(Json(activity));
            }
        }
    }
    // Return empty object if no activity tracking exists yet
    Ok(Json(serde_json::json!({})))
}

#[derive(Serialize)]
struct ScrapeStatus {
    running: bool,
    last_run_success: bool,
}

/// `GET /api/scrape/status` — returns whether the scraper is currently running.
async fn handle_scrape_status(
    State(state): State<AppState>,
) -> Json<ScrapeStatus> {
    Json(ScrapeStatus {
        running: state.is_scraping.load(Ordering::SeqCst),
        last_run_success: state.last_run_success.load(Ordering::SeqCst),
    })
}

/// `GET /api/scrape/logs` — returns the current array of log lines.
async fn handle_scrape_logs(
    State(state): State<AppState>,
) -> Json<Vec<String>> {
    let logs = state.scraper_logs.lock().await;
    Json(logs.iter().cloned().collect())
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct RunHistoryEntry {
    pub id: String,
    pub timestamp: String,
    pub label: String,
    pub trigger: String,
    pub success: bool,
    pub lines: Vec<String>,
}

/// Persist a completed run to scrape_history.json, keeping at most 10 recent runs.
/// Lines are sanitized to strip huge API dumps or tokens.
fn record_run_history(
    data_dir: &std::path::Path,
    id: String,
    label: String,
    trigger: String,
    success: bool,
    raw_lines: &[String],
) {
    let path = data_dir.join("scrape_history.json");
    let mut history: Vec<RunHistoryEntry> = if path.exists() {
        std::fs::read_to_string(&path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    } else {
        Vec::new()
    };

    // Sanitize lines: cap line length to 500 chars to avoid prompt/payload dumps
    let sanitized_lines: Vec<String> = raw_lines
        .iter()
        .map(|line| {
            if line.len() > 500 {
                format!("{}… [payload truncated, {} chars total]", &line[..400], line.len())
            } else {
                line.clone()
            }
        })
        .collect();

    let entry = RunHistoryEntry {
        id,
        timestamp: Utc::now().to_rfc3339(),
        label,
        trigger,
        success,
        lines: sanitized_lines,
    };

    history.push(entry);
    // Retain only the last 10 runs
    if history.len() > 10 {
        let excess = history.len() - 10;
        history.drain(0..excess);
    }

    if let Ok(json) = serde_json::to_string_pretty(&history) {
        let _ = std::fs::write(&path, json);
    }
}

/// `GET /api/scrape/history` — returns the last 10 historical scrape runs.
async fn handle_scrape_history(
    State(state): State<AppState>,
) -> Json<Vec<RunHistoryEntry>> {
    let path = state.data_dir.join("scrape_history.json");
    let history: Vec<RunHistoryEntry> = if path.exists() {
        std::fs::read_to_string(&path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    Json(history)
}


#[derive(Deserialize)]
struct TriggerParams {
    voice_short: Option<String>,
    voice_long: Option<String>,
    short_sources: Option<String>,
    long_sources: Option<String>,
}

// ═══════════════════════════════════════════════════════════════════
// NTFY PUSH NOTIFICATIONS
// ═══════════════════════════════════════════════════════════════════

/// One publishable notification: ntfy maps these onto its title/priority/tags
/// headers, which is what drives the phone's banner, icon and alert sound.
struct NtfyMessage {
    title: String,
    body: String,
    /// ntfy priority 1 (min) … 5 (max).
    priority: u8,
    /// ntfy tag names — emoji shortcodes render as the notification icon.
    tags: &'static str,
}

/// Log-line fragments that mean "the LLM credentials are expired or rejected"
/// rather than "the run broke". Matched lowercase against the run's captured
/// output. Deliberately specific: a bare "401" also appears in scraped article
/// text, which would misfire the credential alert on an unrelated failure.
const TOKEN_EXPIRY_MARKERS: &[&str] = &[
    "authentication_error",
    "invalid x-api-key",
    "invalid api key",
    "api key expired",
    "oauth token has expired",
    "oauth token expired",
    "token has expired",
    "401 unauthorized",
    "status 401",
    "error 401",
    "please run /login",
    "credit balance is too low",
    "anthropic_api_key is not set",
    "google_ai_key is not set",
];

/// True if the run's output contains a credential-failure marker.
fn looks_like_token_expiry(lines: &[String]) -> bool {
    lines.iter().any(|line| {
        let lower = line.to_lowercase();
        TOKEN_EXPIRY_MARKERS.iter().any(|m| lower.contains(m))
    })
}

/// Pull out the log lines worth putting in a failure notification: the stderr
/// lines and anything logged at ERROR, capped so the push stays readable on a
/// lock screen.
fn failure_excerpt(lines: &[String]) -> String {
    const MAX_LINES: usize = 12;
    const MAX_CHARS: usize = 1500;

    let interesting: Vec<&String> = lines
        .iter()
        .filter(|l| {
            let lower = l.to_lowercase();
            l.starts_with("[ERROR] ")
                || lower.contains("[error]")
                || lower.contains("traceback")
                || lower.contains("error:")
        })
        .collect();

    // Nothing matched the filters (e.g. the process died without logging) —
    // fall back to the tail of the run, which is where the failure will be.
    let chosen: Vec<&String> = if interesting.is_empty() {
        lines.iter().rev().take(MAX_LINES).rev().collect()
    } else {
        interesting.into_iter().rev().take(MAX_LINES).rev().collect()
    };

    let mut out = chosen
        .iter()
        .map(|l| l.as_str())
        .collect::<Vec<_>>()
        .join("\n");

    if out.chars().count() > MAX_CHARS {
        out = out.chars().take(MAX_CHARS).collect::<String>() + "\n…(truncated)";
    }
    if out.trim().is_empty() {
        out = "(no output captured)".to_string();
    }
    out
}

/// POST a message to an ntfy topic. Returns the server's error text on failure
/// so the Settings "Send test" button can show why it didn't work.
///
/// Never called when notifications are disabled — the caller gates on config.
async fn ntfy_publish(
    server: &str,
    topic: &str,
    token: Option<&str>,
    msg: &NtfyMessage,
) -> Result<(), String> {
    let topic = topic.trim();
    if topic.is_empty() {
        return Err("No ntfy topic configured".to_string());
    }
    let url = format!("{}/{}", server.trim().trim_end_matches('/'), topic);

    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(10))
        .build()
        .map_err(|e| format!("Cannot build HTTP client: {}", e))?;

    let mut req = client
        .post(&url)
        .header("Title", &msg.title)
        .header("Priority", msg.priority.to_string())
        .header("Tags", msg.tags)
        .body(msg.body.clone());

    // ntfy accepts either an access token as a bearer credential or ordinary
    // username/password over Basic auth. Anything containing a colon is treated
    // as "user:password" so a plain ntfy login works without minting a token
    // first; everything else is sent as a bearer token.
    if let Some(t) = token.map(str::trim).filter(|t| !t.is_empty()) {
        match t.split_once(':') {
            Some((user, pass)) if !user.is_empty() => req = req.basic_auth(user, Some(pass)),
            _ => req = req.bearer_auth(t),
        }
    }

    let resp = req
        .send()
        .await
        .map_err(|e| format!("Request to {} failed: {}", url, e))?;

    if resp.status().is_success() {
        return Ok(());
    }

    let status = resp.status();
    let body = resp.text().await.unwrap_or_default();
    Err(format!(
        "ntfy returned {}: {}",
        status,
        body.chars().take(300).collect::<String>()
    ))
}

/// Publish using the saved config, logging rather than propagating failures —
/// a dead ntfy server must never take the pipeline down with it.
async fn notify(state: &AppState, msg: NtfyMessage) {
    let cfg = load_app_config(state);
    if !cfg.ntfy_enabled {
        return;
    }
    if let Err(e) = ntfy_publish(
        &cfg.ntfy_server,
        &cfg.ntfy_topic,
        cfg.ntfy_token.as_deref(),
        &msg,
    )
    .await
    {
        warn!("ntfy notification failed: {}", e);
    }
}

/// Marker the Labs ingest step logs when its input file is missing.
const INGEST_MISSING_MARKER: &str = "INGEST_MISSING";

/// The run-log lines carrying the ingest-missing marker.
fn ingest_missing_lines(lines: &[String]) -> Vec<&String> {
    lines.iter().filter(|l| l.contains(INGEST_MISSING_MARKER)).collect()
}

/// After any run: if the logs report a missing ingest file and the user asked
/// to be told, send an ntfy message.
async fn notify_ingest_missing(state: &AppState, cfg: &AppConfig, lines: &[String]) {
    if !cfg.labs_ingest_notify_missing {
        return;
    }
    let hits = ingest_missing_lines(lines);
    if hits.is_empty() {
        return;
    }
    let excerpt: String = hits
        .iter()
        .take(5)
        .map(|l| l.as_str())
        .collect::<Vec<_>>()
        .join("\n")
        .chars()
        .take(600)
        .collect();
    notify(
        state,
        NtfyMessage {
            title: "Ingest file missing".to_string(),
            body: format!("The Labs ingest step could not find its input file.\n\n{}", excerpt),
            priority: 3,
            tags: "warning",
        },
    )
    .await;
}

/// Body of the `POST /api/ntfy/test` request. Carries the values currently in
/// the Settings form, so the user can verify a connection before saving it.
/// Every field is optional so the UI can omit the ones the environment owns:
/// those inputs are locked and (for the token) never populated, so sending them
/// would test a blank credential and report a failure that does not reflect how
/// real notifications are sent.
#[derive(Deserialize)]
struct NtfyTestRequest {
    #[serde(default)]
    server: Option<String>,
    #[serde(default)]
    topic: Option<String>,
    #[serde(default)]
    token: Option<String>,
}

#[derive(Serialize)]
struct NtfyTestResponse {
    ok: bool,
    error: Option<String>,
}

/// `POST /api/ntfy/test` — send a one-off test notification.
async fn handle_ntfy_test(
    State(state): State<AppState>,
    Json(req): Json<NtfyTestRequest>,
) -> Json<NtfyTestResponse> {
    // Fall back to the settings actually in force for anything the form did not
    // supply, so a test exercises the same values a real notification would.
    let effective = load_app_config(&state);
    let non_empty = |v: Option<String>| v.map(|s| s.trim().to_string()).filter(|s| !s.is_empty());

    let server = non_empty(req.server).unwrap_or(effective.ntfy_server);
    let topic = non_empty(req.topic).unwrap_or(effective.ntfy_topic);
    let token = non_empty(req.token).or(effective.ntfy_token);

    let msg = NtfyMessage {
        title: "Daily News Station".to_string(),
        body: "Test notification — ntfy is wired up correctly.".to_string(),
        priority: 3,
        tags: "newspaper",
    };
    match ntfy_publish(&server, &topic, token.as_deref(), &msg).await {
        Ok(()) => Json(NtfyTestResponse { ok: true, error: None }),
        Err(e) => {
            warn!("ntfy test failed: {}", e);
            Json(NtfyTestResponse { ok: false, error: Some(e) })
        }
    }
}

/// Pump one child stream into the shared log ring buffer, line by line.
fn pump_child_stream<R>(
    stream: Option<R>,
    logs: Arc<tokio::sync::Mutex<std::collections::VecDeque<String>>>,
    prefix: &'static str,
) where
    R: tokio::io::AsyncRead + Unpin + Send + 'static,
{
    const MAX_LOG_LINES: usize = 150;
    let Some(stream) = stream else { return };
    tokio::spawn(async move {
        use tokio::io::{AsyncBufReadExt, BufReader};
        let mut reader = BufReader::new(stream).lines();
        while let Ok(Some(line)) = reader.next_line().await {
            let mut l = logs.lock().await;
            l.push_back(format!("{}{}", prefix, line));
            if l.len() > MAX_LOG_LINES {
                l.pop_front();
            }
        }
    });
}

/// Spawn the Python scraper as a background job with the given env vars,
/// streaming its output into the log ring buffer and tracking success.
///
/// What kicked off a scraper run. Only used to decide which ntfy "started"
/// toggle applies — scheduled and manual runs are opt-in separately, since a
/// manual run's result is already visible on screen.
#[derive(Clone, Copy, PartialEq, Debug)]
enum RunTrigger {
    Scheduled,
    Manual,
}

/// The caller must have already claimed the `is_scraping` flag; this function
/// releases it when the child exits. `label` names the job in log lines
/// ("Pipeline", "Audio regen").
fn spawn_scraper_job(
    state: AppState,
    envs: Vec<(&'static str, String)>,
    label: &'static str,
    trigger: RunTrigger,
) {
    let python_bin = std::env::var("PYTHON_BIN").unwrap_or_else(|_| "python3".to_string());
    let scraper_script =
        std::env::var("SCRAPER_SCRIPT").unwrap_or_else(|_| "scraper/scraper.py".to_string());

    tokio::spawn(async move {
        info!(
            "Spawning background {} process: {} {}",
            label, python_bin, scraper_script
        );

        let mut cmd = tokio::process::Command::new(&python_bin);
        cmd.arg(&scraper_script);
        for (key, value) in envs {
            cmd.env(key, value);
        }

        // Hand the scraper the effective config (deployment values and runtime
        // overrides included). Written outside DATA_DIR, with no secrets, and
        // removed when the child exits.
        let run_config = write_run_config(&effective_config(&state));
        if let Some(path) = &run_config {
            cmd.env("STATION_CONFIG_FILE", path);
        }

        // Pipe stdout & stderr to capture logs in real time
        cmd.stdout(std::process::Stdio::piped());
        cmd.stderr(std::process::Stdio::piped());

        // Clear logs at start of a new run
        {
            let mut logs = state.scraper_logs.lock().await;
            logs.clear();
            logs.push_back(format!("--- Starting {} ---", label));
        }
        state.last_run_success.store(true, Ordering::SeqCst);

        let cfg = load_app_config(&state);
        let announce_start = match trigger {
            RunTrigger::Scheduled => cfg.ntfy_on_scheduled_run,
            RunTrigger::Manual => cfg.ntfy_on_manual_run,
        };
        if announce_start {
            notify(&state,
                NtfyMessage {
                    title: "News run started".to_string(),
                    body: format!(
                        "{} started at {} UTC.",
                        label,
                        Utc::now().format("%Y-%m-%d %H:%M")
                    ),
                    priority: 2,
                    tags: "hourglass_flowing_sand",
                },
            )
            .await;
        }

        match cmd.spawn() {
            Ok(mut child) => {
                pump_child_stream(child.stdout.take(), Arc::clone(&state.scraper_logs), "");
                pump_child_stream(child.stderr.take(), Arc::clone(&state.scraper_logs), "[ERROR] ");

                match child.wait().await {
                    Ok(status) => {
                        info!("Background {} completed with status: {:?}", label, status);
                        let success = status.success();
                        state.last_run_success.store(success, Ordering::SeqCst);
                        let mut l = state.scraper_logs.lock().await;
                        if success {
                            l.push_back(format!("--- {} completed successfully ---", label));
                        } else {
                            l.push_back(format!(
                                "--- {} failed with exit status: {:?} ---",
                                label, status
                            ));
                        }
                    }
                    Err(e) => {
                        error!("Failed to wait for background {} process: {}", label, e);
                        state.last_run_success.store(false, Ordering::SeqCst);
                        let mut l = state.scraper_logs.lock().await;
                        l.push_back(format!("--- Error waiting for {}: {} ---", label, e));
                    }
                }
            }
            Err(e) => {
                error!(
                    "Failed to spawn background {} process ({} {}): {}",
                    label, python_bin, scraper_script, e
                );
                state.last_run_success.store(false, Ordering::SeqCst);
                let mut l = state.scraper_logs.lock().await;
                l.push_back(format!("--- Failed to spawn {} process: {} ---", label, e));
            }
        }

        if let Some(path) = &run_config {
            let _ = std::fs::remove_file(path);
        }

        // Let the stdout/stderr pump tasks drain the last few lines before the
        // notification snapshots them — the child exiting closes the pipes but
        // does not mean those tasks have finished writing to the ring buffer.
        time::sleep(time::Duration::from_millis(250)).await;

        let success = state.last_run_success.load(Ordering::SeqCst);
        let lines: Vec<String> = state.scraper_logs.lock().await.iter().cloned().collect();
        record_run_history(
            &state.data_dir,
            format!("local-{}", Utc::now().format("%Y%m%d-%H%M%S")),
            label.to_string(),
            format!("{:?}", trigger),
            success,
            &lines,
        );
        let cfg = load_app_config(&state);
        if cfg.ntfy_enabled {
            let msg = if success {
                cfg.ntfy_on_success.then(|| NtfyMessage {
                    title: "News run complete".to_string(),
                    body: format!("{} finished successfully.", label),
                    priority: 2,
                    tags: "white_check_mark",
                })
            } else if looks_like_token_expiry(&lines) && cfg.ntfy_on_token_expiry {
                // Credentials, not a code fault — worth a louder alert, since
                // every run stays broken until someone re-authenticates.
                Some(NtfyMessage {
                    title: "LLM credentials rejected".to_string(),
                    body: format!(
                        "{} failed: the API key or OAuth token looks expired or invalid.\n\n{}",
                        label,
                        failure_excerpt(&lines)
                    ),
                    priority: 5,
                    tags: "key,rotating_light",
                })
            } else {
                cfg.ntfy_on_failure.then(|| NtfyMessage {
                    title: "News run failed".to_string(),
                    body: format!("{} failed.\n\n{}", label, failure_excerpt(&lines)),
                    priority: 4,
                    tags: "rotating_light",
                })
            };
            if let Some(msg) = msg {
                notify(&state, msg).await;
            }
        }

        notify_ingest_missing(&state, &cfg, &lines).await;

        state.is_scraping.store(false, Ordering::SeqCst);
    });
}

/// `POST /api/scrape/trigger` — spawns the Python scraper script in the background.
async fn handle_scrape_trigger(
    State(state): State<AppState>,
    Query(params): Query<TriggerParams>,
) -> Result<Json<ScrapeStatus>, StatusCode> {
    let was_running = state.is_scraping.swap(true, Ordering::SeqCst);
    if was_running {
        return Err(StatusCode::CONFLICT);
    }

    let mut envs: Vec<(&'static str, String)> = Vec::new();
    if let Some(vs) = params.voice_short { envs.push(("VOICE_SHORT", vs)); }
    if let Some(vl) = params.voice_long { envs.push(("VOICE_LONG", vl)); }
    if let Some(ss) = params.short_sources { envs.push(("SHORT_SOURCES", ss)); }
    if let Some(ls) = params.long_sources { envs.push(("LONG_SOURCES", ls)); }

    // Manual run: every enabled track (+ TLDR), slot by the local hour.
    let eff = effective_config(&state);
    let tz = parse_tz(&eff.cfg.timezone).unwrap_or(Tz::UTC);
    let (slot, tracks) = manual_run(&eff.map, Utc::now(), tz);
    envs.push(("RUN_SLOT", slot.to_string()));
    if !tracks.is_empty() {
        envs.push(("RUN_TRACKS", tracks.join(",")));
    }

    trigger_scrape(state.clone(), envs, "news scraper pipeline", RunTrigger::Manual);

    Ok(Json(ScrapeStatus {
        running: true,
        last_run_success: state.last_run_success.load(Ordering::SeqCst),
    }))
}

/// `POST /api/scrape/regen-audio?date=DATESTR` — re-runs only LLM + TTS for an existing date,
/// loading the saved articles sidecar. No full scrape performed.
#[derive(Deserialize)]
struct RegenAudioParams {
    date: Option<String>,
    /// What to regenerate: "radio" | "podcast" | "bulletin" (that audio track only),
    /// "epub" (rebuild book from saved articles, no LLM), or "tldr"
    /// (re-summarize the digest only). Absent = both tracks + TLDR.
    track: Option<String>,
    voice_short: Option<String>,
    voice_long: Option<String>,
    short_sources: Option<String>,
    long_sources: Option<String>,
}

async fn handle_regen_audio(
    State(state): State<AppState>,
    Query(params): Query<RegenAudioParams>,
) -> Result<Json<ScrapeStatus>, StatusCode> {
    let date_str = params.date.clone().ok_or(StatusCode::BAD_REQUEST)?;

    let was_running = state.is_scraping.swap(true, Ordering::SeqCst);
    if was_running {
        return Err(StatusCode::CONFLICT);
    }

    let mut envs: Vec<(&'static str, String)> = vec![("REGEN_DATE", date_str)];
    if let Some(t) = params.track {
        if matches!(t.as_str(), "radio" | "podcast" | "bulletin" | "epub" | "tldr") {
            envs.push(("REGEN_TRACK", t));
        }
    }
    if let Some(vs) = params.voice_short { envs.push(("VOICE_SHORT", vs)); }
    if let Some(vl) = params.voice_long { envs.push(("VOICE_LONG", vl)); }
    if let Some(ss) = params.short_sources { envs.push(("SHORT_SOURCES", ss)); }
    if let Some(ls) = params.long_sources { envs.push(("LONG_SOURCES", ls)); }

    trigger_scrape(state.clone(), envs, "audio regen", RunTrigger::Manual);

    Ok(Json(ScrapeStatus {
        running: true,
        last_run_success: state.last_run_success.load(Ordering::SeqCst),
    }))
}

use std::sync::atomic::{AtomicU64, Ordering as AtomicOrdering};
static PREVIEW_COUNTER: AtomicU64 = AtomicU64::new(0);

#[derive(Deserialize)]
struct PreviewParams {
    voice: String,
    /// "phonon" or "edge"; absent = the configured `tts_engine`.
    engine: Option<String>,
}

/// `GET /api/tts/preview` — generates a short voice sample through the same
/// TTS code the pipeline uses (`scraper/tts.py preview`) and streams the audio.
async fn handle_tts_preview(
    State(state): State<AppState>,
    Query(params): Query<PreviewParams>,
) -> impl IntoResponse {
    let voice = params.voice;
    // Security check: only allow letters (accents too), digits, hyphens and
    // underscores in the voice name, and never a leading hyphen (it would read
    // as a command-line option). Accepts Phonon names like "Elodie-Rose".
    if !is_valid_voice_identifier(&voice) {
        return (StatusCode::BAD_REQUEST, "Invalid voice identifier").into_response();
    }
    let engine = match params.engine.as_deref() {
        Some(e) => match parse_tts_engine(e) {
            Some(e) => e,
            None => return (StatusCode::BAD_REQUEST, "Invalid engine").into_response(),
        },
        None => parse_tts_engine(&effective_config(&state).cfg.tts_engine).unwrap_or("phonon"),
    };

    // A friendly name for the sample text: "Freya" for Phonon, "Sonia" or "Guy"
    // from an Edge name like en-GB-SoniaNeural.
    let clean_name = if engine == "edge" {
        voice.split('-').last().unwrap_or(&voice).replace("Neural", "")
    } else {
        voice.clone()
    };
    let text = format!("Hello! This is a preview of the {} voice.", clean_name);

    let count = PREVIEW_COUNTER.fetch_add(1, AtomicOrdering::Relaxed);
    let timestamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_micros())
        .unwrap_or(0);

    let filename = format!("preview-{}-{}.mp3", timestamp, count);
    let preview_path = std::env::temp_dir().join(filename);

    // tts.py sits next to the scraper script.
    let python_bin = std::env::var("PYTHON_BIN").unwrap_or_else(|_| "python3".to_string());
    let scraper_script =
        std::env::var("SCRAPER_SCRIPT").unwrap_or_else(|_| "scraper/scraper.py".to_string());
    let scraper_dir = Path::new(&scraper_script)
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
        .to_path_buf();
    let tts_script = scraper_dir.join("tts.py");

    info!("Generating TTS preview for {} voice: {} -> {:?}", engine, voice, preview_path);

    let mut cmd = tokio::process::Command::new(&python_bin);
    cmd.arg(&tts_script)
        .arg("preview")
        .arg("--engine").arg(engine)
        .arg("--voice").arg(&voice)
        .arg("--text").arg(&text)
        .arg("--out").arg(&preview_path)
        .kill_on_drop(true);

    let success = match time::timeout(time::Duration::from_secs(60), cmd.status()).await {
        Ok(Ok(status)) => status.success(),
        Ok(Err(e)) => {
            error!("Could not run {} {:?}: {}", python_bin, tts_script, e);
            false
        }
        Err(_) => {
            error!("TTS preview timed out after 60 s");
            false
        }
    };

    if success {
        match tokio::fs::read(&preview_path).await {
            Ok(bytes) => {
                let _ = tokio::fs::remove_file(&preview_path).await;
                return (
                    [(axum::http::header::CONTENT_TYPE, "audio/mpeg")],
                    bytes,
                ).into_response();
            }
            Err(e) => {
                error!("Failed to read preview file: {}", e);
            }
        }
    } else {
        error!("tts.py preview failed to generate a sample");
    }

    // Clean up if it was created but not read
    let _ = tokio::fs::remove_file(&preview_path).await;
    (StatusCode::INTERNAL_SERVER_ERROR, "Failed to generate preview").into_response()
}


// ═══════════════════════════════════════════════════════════════════
// BACKGROUND CLEANUP TASK
// ═══════════════════════════════════════════════════════════════════

/// The moment encoded in a briefing folder's name (`…-YYYYMMDD[-HHMMSS]`, UTC).
fn briefing_folder_date(name: &str) -> Option<DateTime<Utc>> {
    let re = Regex::new(r"(\d{4})(\d{2})(\d{2})(?:-(\d{2})(\d{2})(\d{2}))?").ok()?;
    let caps = re.captures(name)?;
    let num = |i: usize| caps.get(i).and_then(|m| m.as_str().parse::<u32>().ok());
    let date = NaiveDate::from_ymd_opt(num(1)? as i32, num(2)?, num(3)?)?;
    let naive = date.and_hms_opt(num(4).unwrap_or(0), num(5).unwrap_or(0), num(6).unwrap_or(0))?;
    Some(naive.and_utc())
}

/// Delete generated files in `data_dir` older than `max_age_days`: regular
/// media files and snapshots by mtime, and briefing folders
/// (`news-bulletin-*`, `ingest-*`, whole tree) with their sidecars.
///
/// A folder's age is its sidecar's mtime, else the date in its folder name —
/// never the folder's own mtime (it changes whenever a clip is added), and a
/// folder with neither is kept. Every decision is made before anything is
/// deleted, so removing a sidecar cannot change how its folder is judged.
async fn cleanup_old_files(data_dir: &Path, max_age_days: i64) {
    let cutoff: DateTime<Utc> = Utc::now() - Duration::days(max_age_days);
    info!(
        "Running storage cleanup — removing files older than {} days (cutoff: {})",
        max_age_days,
        cutoff.format("%Y-%m-%d %H:%M UTC")
    );

    let read_dir = match std::fs::read_dir(data_dir) {
        Ok(rd) => rd,
        Err(e) => {
            warn!("Cleanup: cannot read {:?}: {}", data_dir, e);
            return;
        }
    };

    let mut doomed_files: Vec<PathBuf> = Vec::new();
    let mut doomed_dirs: Vec<PathBuf> = Vec::new();

    for entry in read_dir.flatten() {
        let path = entry.path();
        let Some(file_name) = path.file_name().and_then(|n| n.to_str()).map(str::to_string) else {
            continue;
        };

        // NEVER delete configuration, registry, or state metadata files
        if file_name == "config.json"
            || file_name == "scraped_urls.json"
            || file_name == "source_activity.json"
            || file_name == "scrape_history.json"
            || file_name.starts_with('.')
        {
            continue;
        }

        // ── Briefing folders ──────────────────────────────────────
        if path.is_dir() {
            if !is_briefing_folder(&file_name) {
                continue;
            }
            let sidecar = data_dir.join(format!("{}.json", file_name));
            let judged_at: Option<DateTime<Utc>> = std::fs::metadata(&sidecar)
                .and_then(|m| m.modified())
                .ok()
                .map(DateTime::<Utc>::from)
                .or_else(|| briefing_folder_date(&file_name));
            match judged_at {
                Some(t) if t < cutoff => doomed_dirs.push(path),
                Some(_) => {}
                None => warn!("Cleanup: cannot date folder {:?} — keeping it", path),
            }
            continue;
        }

        if !path.is_file() {
            continue;
        }

        // Only clean up generated media files, briefing sidecars and snapshots
        let is_deletable = file_name.ends_with(".epub")
            || file_name.ends_with(".mp3")
            || briefing_sidecar_key(&file_name).is_some()
            || file_name.starts_with("articles-")
            || file_name.starts_with("preview-");
        if !is_deletable {
            continue;
        }

        let modified: DateTime<Utc> = match entry.metadata().and_then(|m| m.modified()) {
            Ok(sys_time) => sys_time.into(),
            Err(e) => {
                warn!("Cleanup: could not read mtime for {:?}: {}", path, e);
                continue;
            }
        };

        if modified < cutoff {
            doomed_files.push(path);
        }
    }

    for path in doomed_files {
        match std::fs::remove_file(&path) {
            Ok(_)  => info!("Cleanup: deleted {:?}", path),
            Err(e) => error!("Cleanup: failed to delete {:?}: {}", path, e),
        }
    }
    for path in doomed_dirs {
        match std::fs::remove_dir_all(&path) {
            Ok(_)  => info!("Cleanup: deleted folder {:?}", path),
            Err(e) => error!("Cleanup: failed to delete folder {:?}: {}", path, e),
        }
    }
}


// ═══════════════════════════════════════════════════════════════════
// KUBERNETES JOB RUNNER  (active when SCRAPE_RUNNER=k8s)
//
// When deployed in Kubernetes the server must NOT fork Playwright in its
// own pod: a 512Mi server pod cannot host a Chromium process.  Setting
// SCRAPE_RUNNER=k8s makes the server create a Kubernetes Job from the
// existing CronJob's jobTemplate instead, which runs in the CronJob's
// properly sized pod (3Gi request / 6Gi limit).
//
// The internal daily scheduler is also disabled in this mode — the
// CronJob owns the schedule, keeping it declarative and in Git.
//
// SCRAPE_RUNNER=local (default) preserves the original fork behaviour so
// docker-compose users are unaffected.
// ═══════════════════════════════════════════════════════════════════

fn is_k8s_mode() -> bool {
    std::env::var("SCRAPE_RUNNER").as_deref() == Ok("k8s")
}

/// Namespace for Job creation: explicit env var first, then the
/// projected ServiceAccount file (present inside any k8s pod).
fn k8s_namespace() -> String {
    std::env::var("K8S_NAMESPACE")
        .ok()
        .filter(|s| !s.is_empty())
        .or_else(|| {
            std::fs::read_to_string(
                "/var/run/secrets/kubernetes.io/serviceaccount/namespace",
            )
            .ok()
            .map(|s| s.trim().to_string())
        })
        .unwrap_or_else(|| "my-news".to_string())
}

/// Stream the logs of the first pod belonging to a Job into the log ring
/// buffer.  Waits up to 5 minutes for a pod to be scheduled, then up to
/// 2 minutes for it to leave Pending.  Silently returns on timeout so the
/// job status poller can still mark the run as failed if appropriate.
async fn stream_pod_logs_for_job(
    client: kube::Client,
    namespace: String,
    job_name: String,
    logs: Arc<tokio::sync::Mutex<std::collections::VecDeque<String>>>,
) {
    use futures::{io::AsyncBufReadExt as _, StreamExt as _};
    use k8s_openapi::api::core::v1::Pod;
    use kube::{api::ListParams, api::LogParams, Api};

    let pod_api: Api<Pod> = Api::namespaced(client, &namespace);
    let label = format!("batch.kubernetes.io/job-name={}", job_name);
    let lp = ListParams::default().labels(&label);

    /// Record why the run's output is missing, in the log buffer as well as the
    /// server log. Without this the UI console is silently blank and, worse,
    /// `failure_excerpt` has nothing to quote and `looks_like_token_expiry`
    /// cannot match — so an expired API key would alert as a generic failure.
    async fn report_unavailable(
        logs: &Arc<tokio::sync::Mutex<std::collections::VecDeque<String>>>,
        reason: String,
    ) {
        warn!("{}", reason);
        let mut l = logs.lock().await;
        l.push_back(format!("[ERROR] {}", reason));
    }

    // Wait up to 5 min (60 × 5 s) for the pod to be created.
    let pod_name = {
        let mut found: Option<String> = None;
        for _ in 0..60_u32 {
            time::sleep(time::Duration::from_secs(5)).await;
            match pod_api.list(&lp).await {
                Ok(list) => {
                    if let Some(name) = list.items.into_iter().find_map(|p| p.metadata.name) {
                        found = Some(name);
                        break;
                    }
                }
                // 403 will not fix itself by retrying for five minutes: the
                // ServiceAccount needs pods:list and pods/log:get in its Role.
                Err(kube::Error::Api(ref resp)) if resp.code == 403 => {
                    report_unavailable(&logs, format!(
                        "Cannot read scraper logs: the ServiceAccount is not allowed to list pods \
                         in this namespace (needs pods: list,get and pods/log: get). \
                         Run output will be missing from the dashboard and from failure notifications."
                    )).await;
                    return;
                }
                Err(e) => warn!("Waiting for pod for job {}: {}", job_name, e),
            }
        }
        match found {
            Some(n) => n,
            None => {
                report_unavailable(&logs, format!(
                    "No pod appeared for job {} within 5 minutes — no run output captured",
                    job_name
                )).await;
                return;
            }
        }
    };

    // Wait up to 2 min for the pod to leave Pending.
    for _ in 0..24_u32 {
        match pod_api.get_status(&pod_name).await {
            Ok(pod) => {
                let phase = pod.status.and_then(|s| s.phase).unwrap_or_default();
                if !phase.is_empty() && phase != "Pending" {
                    break;
                }
            }
            Err(_) => {}
        }
        time::sleep(time::Duration::from_secs(5)).await;
    }

    // Stream logs line-by-line into the ring buffer.
    // kube 4.x: log_stream() returns impl futures::AsyncBufRead, not a byte Stream.
    let log_params = LogParams { follow: true, timestamps: false, ..Default::default() };
    match pod_api.log_stream(&pod_name, &log_params).await {
        Ok(reader) => {
            const MAX_LOG_LINES: usize = 150;
            let mut lines = reader.lines();
            while let Some(result) = lines.next().await {
                match result {
                    Ok(line) => {
                        let mut l = logs.lock().await;
                        l.push_back(line);
                        if l.len() > MAX_LOG_LINES { l.pop_front(); }
                    }
                    Err(e) => {
                        warn!("Log stream error for pod {}: {}", pod_name, e);
                        break;
                    }
                }
            }
        }
        Err(e) => warn!("Could not stream logs for pod {}: {}", pod_name, e),
    }
}

/// Fetch the tail of a finished Job's pod logs in one shot (no follow).
///
/// The streaming path only starts when a Job is observed *running*, so a Job
/// that begins and ends between two polls — or one that was already running
/// when the server restarted — would otherwise leave no output at all. That
/// matters beyond the dashboard console: `failure_excerpt` would have nothing
/// to quote, and `looks_like_token_expiry` could not match, downgrading an
/// expired-credentials alert to a generic failure.
async fn fetch_job_logs_once(
    client: kube::Client,
    namespace: &str,
    job_name: &str,
    logs: &Arc<tokio::sync::Mutex<std::collections::VecDeque<String>>>,
) {
    use k8s_openapi::api::core::v1::Pod;
    use kube::{api::ListParams, api::LogParams, Api};

    let pod_api: Api<Pod> = Api::namespaced(client, namespace);
    let selector = format!("batch.kubernetes.io/job-name={}", job_name);

    let pods = match pod_api.list(&ListParams::default().labels(&selector)).await {
        Ok(list) => list.items,
        Err(e) => {
            warn!("Cannot list pods for finished job {}: {}", job_name, e);
            return;
        }
    };
    let Some(pod_name) = pods.into_iter().find_map(|p| p.metadata.name) else {
        warn!("No pod found for finished job {} — its pod may already be deleted", job_name);
        return;
    };

    let params = LogParams { tail_lines: Some(200), ..Default::default() };
    match pod_api.logs(&pod_name, &params).await {
        Ok(text) => {
            const MAX_LOG_LINES: usize = 150;
            let mut l = logs.lock().await;
            for line in text.lines() {
                l.push_back(line.to_string());
                if l.len() > MAX_LOG_LINES {
                    l.pop_front();
                }
            }
        }
        Err(e) => warn!("Cannot read logs for pod {}: {}", pod_name, e),
    }
}

/// Create a Kubernetes Job from the `news-scraper` CronJob's jobTemplate,
/// inject optional env vars, then poll until the Job completes.
///
/// Mirrors `spawn_scraper_job` in calling convention: spawns a background
/// task, releases `is_scraping` on completion, and fires ntfy notifications.
fn spawn_k8s_job(
    state: AppState,
    extra_envs: Vec<(&'static str, String)>,
    label: &'static str,
    trigger: RunTrigger,
) {
    use k8s_openapi::api::batch::v1::{CronJob, Job};
    use k8s_openapi::api::core::v1::EnvVar;
    use k8s_openapi::apimachinery::pkg::apis::meta::v1::ObjectMeta;
    use kube::{api::PostParams, Api};

    let namespace = k8s_namespace();
    let cronjob_name =
        std::env::var("K8S_CRONJOB_NAME").unwrap_or_else(|_| "news-scraper".to_string());
    let ts = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let job_prefix = if label.contains("regen") { "news-scraper-regen" } else { "news-scraper-manual" };
    let job_name = format!("{}-{}", job_prefix, ts);

    tokio::spawn(async move {
        // Clear log buffer for this run.
        {
            let mut l = state.scraper_logs.lock().await;
            l.clear();
            l.push_back(format!("--- Starting {} (k8s mode) ---", label));
        }
        state.last_run_success.store(true, Ordering::SeqCst);

        // ── Build the k8s client ──────────────────────────────────────
        let client = match kube::Client::try_default().await {
            Ok(c) => c,
            Err(e) => {
                let msg = format!("Cannot connect to Kubernetes API: {}", e);
                error!("{}", msg);
                let mut l = state.scraper_logs.lock().await;
                l.push_back(format!("[ERROR] {}", msg));
                state.last_run_success.store(false, Ordering::SeqCst);
                state.is_scraping.store(false, Ordering::SeqCst);
                return;
            }
        };

        // ── Fetch CronJob → extract jobTemplate.spec ──────────────────
        let cj_api: Api<CronJob> = Api::namespaced(client.clone(), &namespace);
        let mut job_spec = match cj_api.get(&cronjob_name).await {
            Ok(cj) => match cj.spec.and_then(|s| s.job_template.spec) {
                Some(js) => js,
                None => {
                    let msg = format!("CronJob {} has no jobTemplate.spec", cronjob_name);
                    error!("{}", msg);
                    let mut l = state.scraper_logs.lock().await;
                    l.push_back(format!("[ERROR] {}", msg));
                    state.last_run_success.store(false, Ordering::SeqCst);
                    state.is_scraping.store(false, Ordering::SeqCst);
                    return;
                }
            },
            Err(e) => {
                let msg = format!("Cannot get CronJob {}: {}", cronjob_name, e);
                error!("{}", msg);
                let mut l = state.scraper_logs.lock().await;
                l.push_back(format!("[ERROR] {}", msg));
                state.last_run_success.store(false, Ordering::SeqCst);
                state.is_scraping.store(false, Ordering::SeqCst);
                return;
            }
        };

        // ── Inject env vars into every container ──────────────────────
        // RUN_SLOT / RUN_TRACKS are never inherited from the CronJob template
        // (it carries the slot of its own schedule); a manual run names them
        // explicitly in `extra_envs`, a regen run leaves them to the scraper.
        // REGEN_DATE, REGEN_TRACK etc are passed this way too.
        let add: Vec<EnvVar> = extra_envs.iter().map(|(k, v)| EnvVar {
            name: k.to_string(),
            value: Some(v.clone()),
            ..Default::default()
        }).collect();
        if let Some(pod_spec) = job_spec.template.spec.as_mut() {
            for c in pod_spec.containers.iter_mut() {
                let mut envs = c.env.take().unwrap_or_default();
                envs.retain(|x| x.name != "RUN_SLOT" && x.name != "RUN_TRACKS");
                for e in &add {
                    envs.retain(|x| x.name != e.name);
                    envs.push(e.clone());
                }
                c.env = Some(envs);
            }
        }

        // ── Create the Job ─────────────────────────────────────────────
        let job = Job {
            metadata: ObjectMeta {
                name: Some(job_name.clone()),
                namespace: Some(namespace.clone()),
                ..Default::default()
            },
            spec: Some(job_spec),
            ..Default::default()
        };
        let job_api: Api<Job> = Api::namespaced(client.clone(), &namespace);
        if let Err(e) = job_api.create(&PostParams::default(), &job).await {
            let msg = format!("Failed to create Job {}: {}", job_name, e);
            error!("{}", msg);
            let mut l = state.scraper_logs.lock().await;
            l.push_back(format!("[ERROR] {}", msg));
            state.last_run_success.store(false, Ordering::SeqCst);
            state.is_scraping.store(false, Ordering::SeqCst);
            return;
        }
        {
            let mut l = state.scraper_logs.lock().await;
            l.push_back(format!("--- Kubernetes Job {} created ---", job_name));
        }
        info!("Created Kubernetes Job {} for {}", job_name, label);

        // ── ntfy: run started ──────────────────────────────────────────
        let cfg = load_app_config(&state);
        let announce_start = match trigger {
            RunTrigger::Scheduled => cfg.ntfy_on_scheduled_run,
            RunTrigger::Manual    => cfg.ntfy_on_manual_run,
        };
        if announce_start {
            notify(&state, NtfyMessage {
                title: "News run started".to_string(),
                body: format!(
                    "{} started at {} UTC (job: {}).",
                    label, Utc::now().format("%Y-%m-%d %H:%M"), job_name
                ),
                priority: 2,
                tags: "hourglass_flowing_sand",
            }).await;
        }

        // ── Stream pod logs in a background task ───────────────────────
        tokio::spawn(stream_pod_logs_for_job(
            client.clone(),
            namespace.clone(),
            job_name.clone(),
            Arc::clone(&state.scraper_logs),
        ));

        // ── Poll job status until it completes ─────────────────────────
        let success = loop {
            time::sleep(time::Duration::from_secs(15)).await;

            let status = match job_api.get_status(&job_name).await {
                Ok(j) => j.status.unwrap_or_default(),
                Err(kube::Error::Api(ref resp)) if resp.code == 404 => {
                    // Cleaned up by ttlSecondsAfterFinished before we polled.
                    info!("Job {} no longer exists (TTL cleanup) — ending poll", job_name);
                    break state.last_run_success.load(Ordering::SeqCst);
                }
                Err(e) => {
                    warn!("Error polling Job {}: {}", job_name, e);
                    continue;
                }
            };

            let succeeded = status.succeeded.unwrap_or(0);
            let failed    = status.failed.unwrap_or(0);
            let active    = status.active.unwrap_or(0);

            if succeeded > 0 {
                info!("Job {} succeeded", job_name);
                break true;
            }
            if failed > 0 && active == 0 {
                // backoffLimit exhausted — no more pods will be started.
                info!("Job {} failed (failed={}, active={})", job_name, failed, active);
                break false;
            }
        };

        state.last_run_success.store(success, Ordering::SeqCst);
        {
            let mut l = state.scraper_logs.lock().await;
            if success {
                l.push_back(format!("--- {} completed successfully ---", label));
            } else {
                l.push_back(format!("--- {} failed ---", label));
            }
        }

        // ── ntfy: completion ───────────────────────────────────────────
        time::sleep(time::Duration::from_millis(250)).await;
        let lines: Vec<String> = state.scraper_logs.lock().await.iter().cloned().collect();
        record_run_history(
            &state.data_dir,
            job_name.clone(),
            label.to_string(),
            format!("{:?}", trigger),
            success,
            &lines,
        );
        let cfg = load_app_config(&state);
        if cfg.ntfy_enabled {
            let msg = if success {
                cfg.ntfy_on_success.then(|| NtfyMessage {
                    title: "News run complete".to_string(),
                    body: format!("{} finished successfully.", label),
                    priority: 2,
                    tags: "white_check_mark",
                })
            } else if looks_like_token_expiry(&lines) && cfg.ntfy_on_token_expiry {
                Some(NtfyMessage {
                    title: "LLM credentials rejected".to_string(),
                    body: format!(
                        "{} failed: the API key or OAuth token looks expired or invalid.\n\n{}",
                        label, failure_excerpt(&lines)
                    ),
                    priority: 5,
                    tags: "key,rotating_light",
                })
            } else {
                cfg.ntfy_on_failure.then(|| NtfyMessage {
                    title: "News run failed".to_string(),
                    body: format!("{} failed.\n\n{}", label, failure_excerpt(&lines)),
                    priority: 4,
                    tags: "rotating_light",
                })
            };
            if let Some(msg) = msg {
                notify(&state, msg).await;
            }
        }

        notify_ingest_missing(&state, &cfg, &lines).await;

        state.is_scraping.store(false, Ordering::SeqCst);
    });
}

/// Watch Jobs created by the CronJob and report their outcome over ntfy.
///
/// Under `SCRAPE_RUNNER=k8s` the daily run is a pod the CronJob creates — the
/// server neither spawns it nor is told about it, so without this loop the
/// unattended 06:00 run is the one run that never notifies. All ntfy code lives
/// in this binary (the scraper has none), so the server has to observe those
/// Jobs itself.
///
/// CronJob-created Jobs carry an ownerReference back to the CronJob; Jobs this
/// server creates do not. That is the discriminator, so the two paths cannot
/// double-notify for the same run.
async fn cronjob_watcher_loop(state: AppState) {
    use k8s_openapi::api::batch::v1::Job;
    use kube::{api::ListParams, Api};
    use std::collections::HashSet;

    if !is_k8s_mode() {
        return;
    }

    let namespace = k8s_namespace();
    let cronjob_names = k8s_cronjob_names();

    let client = match kube::Client::try_default().await {
        Ok(c) => c,
        Err(e) => {
            error!("CronJob watcher: cannot connect to Kubernetes API: {} — scheduled runs will not notify", e);
            return;
        }
    };
    let job_api: Api<Job> = Api::namespaced(client.clone(), &namespace);

    info!(
        "CronJob watcher: watching Jobs owned by CronJob(s) '{}' in namespace '{}'",
        cronjob_names.join("', '"), namespace
    );

    // Jobs already finished before this loop started. Seeded on the first pass
    // so a server restart does not replay notifications for old runs.
    let mut settled: HashSet<String> = HashSet::new();
    let mut announced_start: HashSet<String> = HashSet::new();
    let mut first_pass = true;

    loop {
        let jobs = match job_api.list(&ListParams::default()).await {
            Ok(list) => list.items,
            Err(e) => {
                warn!("CronJob watcher: cannot list Jobs: {}", e);
                time::sleep(time::Duration::from_secs(30)).await;
                continue;
            }
        };

        for job in jobs {
            let owned_by_cronjob = job
                .metadata
                .owner_references
                .as_deref()
                .unwrap_or_default()
                .iter()
                .any(|o| o.kind == "CronJob" && cronjob_names.contains(&o.name));
            if !owned_by_cronjob {
                continue;
            }

            let Some(name) = job.metadata.name.clone() else { continue };
            if settled.contains(&name) {
                continue;
            }

            let status = job.status.unwrap_or_default();
            let succeeded = status.succeeded.unwrap_or(0);
            let failed = status.failed.unwrap_or(0);
            let active = status.active.unwrap_or(0);
            let is_terminal = succeeded > 0 || (failed > 0 && active == 0);

            // ── Running: mirror it into the UI, announce once ──────────
            if !is_terminal && active > 0 && announced_start.insert(name.clone()) {
                if first_pass {
                    // Already running when we started — adopt it silently
                    // rather than claiming it just began.
                    info!("CronJob watcher: adopting in-flight Job {}", name);
                } else {
                    info!("CronJob watcher: scheduled Job {} started", name);
                }
                if !state.is_scraping.swap(true, Ordering::SeqCst) {
                    let mut l = state.scraper_logs.lock().await;
                    l.clear();
                    l.push_back(format!("--- Scheduled run started (job {}) ---", name));
                    drop(l);
                    tokio::spawn(stream_pod_logs_for_job(
                        client.clone(),
                        namespace.clone(),
                        name.clone(),
                        Arc::clone(&state.scraper_logs),
                    ));
                }
                if !first_pass {
                    let cfg = load_app_config(&state);
                    if cfg.ntfy_on_scheduled_run {
                        notify(&state, NtfyMessage {
                            title: "News run started".to_string(),
                            body: format!(
                                "Scheduled daily run started at {} UTC (job: {}).",
                                Utc::now().format("%Y-%m-%d %H:%M"),
                                name
                            ),
                            priority: 2,
                            tags: "hourglass_flowing_sand",
                        })
                        .await;
                    }
                }
            }

            if !is_terminal {
                continue;
            }

            // ── Terminal: record it, then notify unless we're seeding ───
            settled.insert(name.clone());
            let success = succeeded > 0;

            if first_pass {
                // Pre-existing completed Job — remember it, stay quiet.
                continue;
            }

            info!(
                "CronJob watcher: scheduled Job {} finished ({})",
                name,
                if success { "succeeded" } else { "failed" }
            );

            state.last_run_success.store(success, Ordering::SeqCst);
            state.is_scraping.store(false, Ordering::SeqCst);

            // Give the log stream a moment to flush the tail of the run before
            // the failure excerpt snapshots it.
            time::sleep(time::Duration::from_millis(500)).await;

            // If we never saw this Job running we never streamed its logs, so
            // pull them now — the excerpt and the credential check both depend
            // on having the run's output.
            let have_output = state
                .scraper_logs
                .lock()
                .await
                .iter()
                .any(|l| !l.starts_with("---") && !l.trim().is_empty());
            if !have_output {
                fetch_job_logs_once(
                    client.clone(),
                    &namespace,
                    &name,
                    &Arc::clone(&state.scraper_logs),
                )
                .await;
            }

            let lines: Vec<String> = state.scraper_logs.lock().await.iter().cloned().collect();
            record_run_history(
                &state.data_dir,
                name.clone(),
                "daily scheduled run".to_string(),
                "cron".to_string(),
                success,
                &lines,
            );

            let cfg = load_app_config(&state);
            notify_ingest_missing(&state, &cfg, &lines).await;
            if !cfg.ntfy_enabled {
                continue;
            }
            let msg = if success {
                cfg.ntfy_on_success.then(|| NtfyMessage {
                    title: "News run complete".to_string(),
                    body: format!("Scheduled daily run finished successfully (job: {}).", name),
                    priority: 2,
                    tags: "white_check_mark",
                })
            } else if looks_like_token_expiry(&lines) && cfg.ntfy_on_token_expiry {
                Some(NtfyMessage {
                    title: "LLM credentials rejected".to_string(),
                    body: format!(
                        "Scheduled daily run failed: the API key or OAuth token looks expired or invalid.\n\n{}",
                        failure_excerpt(&lines)
                    ),
                    priority: 5,
                    tags: "key,rotating_light",
                })
            } else {
                cfg.ntfy_on_failure.then(|| NtfyMessage {
                    title: "News run failed".to_string(),
                    body: format!(
                        "Scheduled daily run failed (job: {}).\n\n{}",
                        name,
                        failure_excerpt(&lines)
                    ),
                    priority: 4,
                    tags: "rotating_light",
                })
            };
            if let Some(msg) = msg {
                notify(&state, msg).await;
            }
        }

        if first_pass {
            info!(
                "CronJob watcher: seeded {} already-finished Job(s) — notifications start from the next run",
                settled.len()
            );
        }

        // Drop bookkeeping for Jobs the TTL controller has deleted, so these
        // sets cannot grow without bound in a long-lived server. Re-seeding on
        // the next pass rather than clearing outright means the reset cannot
        // replay notifications for runs that finished long ago.
        if settled.len() > 200 {
            settled.clear();
            announced_start.clear();
            first_pass = true;
        } else {
            first_pass = false;
        }

        time::sleep(time::Duration::from_secs(30)).await;
    }
}

/// Dispatch to the Kubernetes Job runner or the local process fork,
/// depending on the `SCRAPE_RUNNER` environment variable.
fn trigger_scrape(
    state: AppState,
    envs: Vec<(&'static str, String)>,
    label: &'static str,
    trigger: RunTrigger,
) {
    if is_k8s_mode() {
        spawn_k8s_job(state, envs, label, trigger);
    } else {
        spawn_scraper_job(state, envs, label, trigger);
    }
}

/// Wakes every 30 s and fires each enabled `{track}_{slot}_time`, read in the
/// configured `timezone`. Tracks due at the same minute run together
/// (`RUN_SLOT` + `RUN_TRACKS`). Each (date, slot, time) fires once, regardless
/// of how often the loop wakes; a trigger that finds the scraper busy is queued
/// and started when it is free (dropped after 60 minutes).
///
/// In k8s mode this loop exits immediately: the CronJobs own the schedule,
/// keeping it declarative and in Git.  The server only handles UI/manual triggers.
async fn daily_scheduler_loop(state: AppState) {
    if is_k8s_mode() {
        info!("SCRAPE_RUNNER=k8s — internal scheduler disabled; CronJobs own the schedule");
        return;
    }
    let mut sched = ScheduleState::default();
    let mut warned_tz: Option<String> = None;
    loop {
        time::sleep(time::Duration::from_secs(30)).await;
        let eff = effective_config(&state);
        let tz = match parse_tz(&eff.cfg.timezone) {
            Some(tz) => tz,
            None => {
                if warned_tz.as_deref() != Some(eff.cfg.timezone.as_str()) {
                    warn!("Invalid timezone '{}' in settings — using UTC", eff.cfg.timezone);
                    warned_tz = Some(eff.cfg.timezone.clone());
                }
                Tz::UTC
            }
        };
        let now = Utc::now();
        let queued = sched.collect_due(&eff.map, now, tz);
        if sched.pending.is_empty() {
            continue;
        }
        if state.is_scraping.swap(true, Ordering::SeqCst) {
            if queued > 0 {
                info!("Scheduler: scraper busy — queued {} run(s) until it is free", queued);
            }
            continue;
        }
        match sched.take_next(now) {
            Some(run) => {
                info!(
                    "Scheduler: triggering {} run at {} ({}) — tracks: {}",
                    run.slot, run.time, eff.cfg.timezone, run.tracks.join(",")
                );
                let envs = vec![
                    ("RUN_SLOT", run.slot.to_string()),
                    ("RUN_TRACKS", run.tracks.join(",")),
                ];
                trigger_scrape(state.clone(), envs, "scheduled run", RunTrigger::Scheduled);
            }
            None => state.is_scraping.store(false, Ordering::SeqCst),
        }
    }
}

/// Infinite loop that fires the cleanup task every 6 hours. Retention is
/// read from the effective config each cycle so a Settings change applies
/// without restart.
async fn cleanup_loop(state: AppState) {
    // Run once immediately on startup so stale files from a previous run are cleared.
    cleanup_old_files(&state.data_dir, load_app_config(&state).cleanup_max_age_days as i64).await;

    let mut interval = time::interval(time::Duration::from_secs(6 * 60 * 60)); // 6 hours
    loop {
        interval.tick().await;
        cleanup_old_files(&state.data_dir, load_app_config(&state).cleanup_max_age_days as i64).await;
    }
}

// ═══════════════════════════════════════════════════════════════════
// SERVER ENTRY POINT
// ═══════════════════════════════════════════════════════════════════

/// The application router. Shared by `main` and the router tests.
fn build_router(state: AppState) -> Router {
    // /media serves the data dir, but only media files and briefing material
    // (see `is_servable_media_path`). ServeDir stays underneath so byte-range
    // requests work for the audio player.
    let media = tower::Layer::layer(
        &axum::middleware::from_fn(media_guard),
        ServeDir::new(&*state.data_dir),
    );
    let frontend = ServeDir::new(&*state.frontend_dir);

    Router::new()
        // Version check for frontend upgrades
        .route("/api/version", get(handle_version))
        // JSON API for the frontend to discover media files
        .route("/api/media", get(handle_list_media))
        .route("/api/briefings", get(handle_list_briefings))
        .route("/onair", get(handle_onair))
        .route("/opds", get(handle_opds))
        .route("/api/config", get(handle_get_config).post(handle_post_config))
        .route("/api/config/overrides/clear", post(handle_clear_overrides))
        .route("/api/sources/activity", get(handle_get_source_activity))
        .route("/api/scrape/status", get(handle_scrape_status))
        .route("/api/scrape/trigger", post(handle_scrape_trigger))
        .route("/api/scrape/regen-audio", post(handle_regen_audio))
        .route("/api/scrape/logs", get(handle_scrape_logs))
        .route("/api/scrape/history", get(handle_scrape_history))
        .route("/api/tts/preview", get(handle_tts_preview))
        .route("/api/ntfy/test", post(handle_ntfy_test))
        .route("/api/dropbox/test", post(handle_dropbox_test))
        // Serve generated media (EPUB + MP3 + briefings) under /media/
        .nest_service("/media", media)
        // Serve the single-page frontend for all other routes
        // (ServeDir with fallback to index.html enables client-side routing)
        .fallback_service(frontend)
        // Permissive CORS — tighten in production if needed
        .layer(CorsLayer::permissive())
        // HTTP access logging via tracing
        .layer(TraceLayer::new_for_http())
        .with_state(state)
}

#[tokio::main]
async fn main() {
    // Initialise structured logging; level controllable via RUST_LOG env var.
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::from_default_env()
                .add_directive("news_server=info".parse().unwrap())
                .add_directive("tower_http=warn".parse().unwrap()),
        )
        .init();

    // ── Resolve directories from environment variables ────────────
    let data_dir = PathBuf::from(
        std::env::var("DATA_DIR").unwrap_or_else(|_| "/app/data".to_string()),
    );
    let frontend_dir = PathBuf::from(
        std::env::var("FRONTEND_DIR").unwrap_or_else(|_| "/app/frontend".to_string()),
    );

    // Ensure both directories exist before serving
    for dir in [&data_dir, &frontend_dir] {
        std::fs::create_dir_all(dir)
            .unwrap_or_else(|e| panic!("Cannot create directory {:?}: {}", dir, e));
    }

    info!("Data directory    : {:?}", data_dir);
    info!("Frontend directory: {:?}", frontend_dir);
    info!(
        "Scrape runner     : {} (set SCRAPE_RUNNER=k8s to delegate to a Kubernetes Job)",
        std::env::var("SCRAPE_RUNNER").unwrap_or_else(|_| "local".to_string())
    );

    // Single source of truth for default sources: materialise config.json on
    // first boot (from SEED_CONFIG if valid, else built-in defaults). An
    // existing config.json always wins — UI edits are never overwritten.
    ensure_config_file(&data_dir);

    let state = AppState::new(data_dir, frontend_dir);

    // Which settings does the deployment supply? Names only, never values.
    let deployed = effective_config(&state).deployment_set;
    if deployed.is_empty() {
        info!("Deployment config : no settings supplied (DEPLOY_CONFIG / STATION_*)");
    } else {
        info!(
            "Deployment config : sets {} setting(s): {}",
            deployed.len(),
            deployed.join(", ")
        );
    }

    // ── Spawn background cleanup task ─────────────────────────────
    tokio::spawn(cleanup_loop(state.clone()));

    // ── Spawn internal scheduler ──────────────────────────────────
    // (exits immediately under SCRAPE_RUNNER=k8s — the CronJobs own the schedule)
    tokio::spawn(daily_scheduler_loop(state.clone()));

    // ── Watch CronJob-created Jobs so the scheduled run notifies ──
    // (exits immediately unless SCRAPE_RUNNER=k8s)
    tokio::spawn(cronjob_watcher_loop(state.clone()));

    let app = build_router(state);

    // ── Bind and serve ────────────────────────────────────────────
    let bind_addr = std::env::var("BIND_ADDR")
        .unwrap_or_else(|_| "0.0.0.0:3000".to_string());

    let listener = tokio::net::TcpListener::bind(&bind_addr)
        .await
        .unwrap_or_else(|e| panic!("Cannot bind to {}: {}", bind_addr, e));

    info!("╔══════════════════════════════════════════╗");
    info!("║  News Server listening on http://{}  ║", bind_addr);
    info!("╚══════════════════════════════════════════╝");

    axum::serve(listener, app)
        .await
        .expect("Server error");
}

// ═══════════════════════════════════════════════════════════════════
// TESTS
// ═══════════════════════════════════════════════════════════════════

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn xml_escape_entities() {
        assert_eq!(
            xml_escape(r#"a & b <tag> "quoted""#),
            "a &amp; b &lt;tag&gt; &quot;quoted&quot;"
        );
        assert_eq!(xml_escape("plain"), "plain");
    }

    /// Temp dir that cleans itself up even if the test panics.
    struct TempDir(PathBuf);
    impl TempDir {
        fn new(name: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("news-test-{}-{}", name, std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            TempDir(dir)
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn media_files_grouped_by_date_key_newest_first() {
        let tmp = TempDir::new("media");
        for f in [
            "daily-news-20260704-060101.epub",
            "daily-news-20260704-060101-x4.epub", // OPDS-only variant: never the dashboard epub
            "daily-tldr-20260704-060101.epub",
            "short-radio-20260704-060101.mp3",
            "long-podcast-20260704-060101.mp3",
            "daily-news-20260703-060131.epub",
            "notes.txt",           // ignored: not epub/mp3
            "random.epub",         // ignored: no embedded date
        ] {
            std::fs::write(tmp.0.join(f), b"").unwrap();
        }

        let entries = list_media_files(&tmp.0);
        assert_eq!(entries.len(), 2);

        // Newest date group first, with every artifact slotted correctly
        assert_eq!(entries[0].date, "20260704-060101");
        assert_eq!(entries[0].epub.as_deref(), Some("daily-news-20260704-060101.epub"));
        assert_eq!(entries[0].tldr.as_deref(), Some("daily-tldr-20260704-060101.epub"));
        assert_eq!(entries[0].radio.as_deref(), Some("short-radio-20260704-060101.mp3"));
        assert_eq!(entries[0].podcast.as_deref(), Some("long-podcast-20260704-060101.mp3"));

        assert_eq!(entries[1].date, "20260703-060131");
        assert_eq!(entries[1].tldr, None);
        assert_eq!(entries[1].radio, None);
    }

    #[test]
    fn app_config_defaults_are_permissive() {
        // A config.json written before these fields existed must deserialize
        // with everything enabled — this is what protects old installs.
        let cfg: AppConfig = serde_json::from_str(
            r#"{"rss_feeds": [], "medium_tags": []}"#
        ).unwrap();
        assert!(cfg.opds_enabled);
        assert!(cfg.enable_radio && cfg.enable_tldr);
        assert!(!cfg.enable_podcast, "podcast now defaults off (existing files keep their explicit value)");
        assert!(cfg.skip_paywalled_posts);
        assert!(cfg.llm_radio.is_none());
    }

    /// The env overrides exist so the ntfy topic/token can come from a secret
    /// store instead of config.json on a PVC. These assertions pin the two
    /// behaviours that are easy to regress: a supplied topic switching
    /// notifications on, and an explicit NTFY_ENABLED still winning.
    ///
    /// Single test rather than several: env vars are process-global, so
    /// separate #[test] fns would race each other under the default harness.
    #[test]
    fn ntfy_env_overrides_config() {
        let _env = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // Baseline: nothing set, config.json values survive untouched.
        for k in ["NTFY_SERVER", "NTFY_TOPIC", "NTFY_TOKEN", "NTFY_ENABLED"] {
            std::env::remove_var(k);
        }
        let mut cfg = AppConfig::default();
        cfg.ntfy_server = "https://from-config".to_string();
        cfg.ntfy_topic = "config-topic".to_string();
        apply_ntfy_env_overrides(&mut cfg);
        assert_eq!(cfg.ntfy_server, "https://from-config");
        assert_eq!(cfg.ntfy_topic, "config-topic");
        assert!(!cfg.ntfy_enabled, "default stays disabled without a topic");

        // A topic from the environment wins and turns notifications on —
        // otherwise ntfy_enabled's false default silently drops every message.
        std::env::set_var("NTFY_SERVER", "https://ntfy.internal");
        std::env::set_var("NTFY_TOPIC", "env-topic");
        std::env::set_var("NTFY_TOKEN", "tk_secret");
        let mut cfg = AppConfig::default();
        cfg.ntfy_server = "https://from-config".to_string();
        cfg.ntfy_topic = "config-topic".to_string();
        apply_ntfy_env_overrides(&mut cfg);
        assert_eq!(cfg.ntfy_server, "https://ntfy.internal");
        assert_eq!(cfg.ntfy_topic, "env-topic");
        assert_eq!(cfg.ntfy_token.as_deref(), Some("tk_secret"));
        assert!(cfg.ntfy_enabled);

        // Explicit disable beats the implicit enable, so an injected topic can
        // be muted without removing the secret from the deployment.
        std::env::set_var("NTFY_ENABLED", "false");
        let mut cfg = AppConfig::default();
        apply_ntfy_env_overrides(&mut cfg);
        assert!(!cfg.ntfy_enabled);

        // Blank values are ignored rather than blanking real config — an unset
        // ExternalSecret key renders as "".
        std::env::set_var("NTFY_TOPIC", "   ");
        std::env::remove_var("NTFY_ENABLED");
        let mut cfg = AppConfig::default();
        cfg.ntfy_topic = "config-topic".to_string();
        apply_ntfy_env_overrides(&mut cfg);
        assert_eq!(cfg.ntfy_topic, "config-topic");
        assert!(!cfg.ntfy_enabled);

        for k in ["NTFY_SERVER", "NTFY_TOPIC", "NTFY_TOKEN", "NTFY_ENABLED"] {
            std::env::remove_var(k);
        }
    }

    #[tokio::test]
    async fn cleanup_preserves_config_and_state_files() {
        let tmp = TempDir::new("cleanup_preserves_config");
        let config_file = tmp.0.join("config.json");
        let urls_file = tmp.0.join("scraped_urls.json");
        let activity_file = tmp.0.join("source_activity.json");
        let old_epub = tmp.0.join("daily-news-20200101-000000.epub");
        let old_mp3 = tmp.0.join("short-radio-20200101-000000.mp3");

        std::fs::write(&config_file, "{}").unwrap();
        std::fs::write(&urls_file, "[]").unwrap();
        std::fs::write(&activity_file, "{}").unwrap();
        std::fs::write(&old_epub, "epub content").unwrap();
        std::fs::write(&old_mp3, "mp3 content").unwrap();

        // Run cleanup with max_age_days = -1 so every file is older than cutoff
        cleanup_old_files(&tmp.0, -1).await;

        // Configuration and state files must survive
        assert!(config_file.exists(), "config.json must never be deleted by cleanup");
        assert!(urls_file.exists(), "scraped_urls.json must never be deleted by cleanup");
        assert!(activity_file.exists(), "source_activity.json must never be deleted by cleanup");

        // Old media files must be deleted
        assert!(!old_epub.exists(), "old epub should be deleted");
        assert!(!old_mp3.exists(), "old mp3 should be deleted");
    }

    #[test]
    fn test_record_run_history_caps_at_10_and_sanitizes() {
        let tmp = TempDir::new("scrape_history_test");
        let huge_line = "A".repeat(1000);

        for i in 1..=15 {
            record_run_history(
                &tmp.0,
                format!("run-{}", i),
                "test run".to_string(),
                "manual".to_string(),
                i % 2 == 0,
                &[format!("Line 1 of run {}", i), huge_line.clone()],
            );
        }

        let history_file = tmp.0.join("scrape_history.json");
        assert!(history_file.exists());
        let history: Vec<RunHistoryEntry> = serde_json::from_str(&std::fs::read_to_string(&history_file).unwrap()).unwrap();

        // Exactly 10 runs retained (runs 6 to 15)
        assert_eq!(history.len(), 10);
        assert_eq!(history[0].id, "run-6");
        assert_eq!(history[9].id, "run-15");

        // Huge line was sanitized / truncated
        assert!(history[9].lines[1].contains("payload truncated"));
        assert!(history[9].lines[1].len() < 500);
    }

    // ═══════════════════════════════════════════════════════════════
    // Config layering
    // ═══════════════════════════════════════════════════════════════

    use serde_json::json;
    use tower::ServiceExt as _;

    /// Env vars are process-global: every test that touches the environment
    /// (or reads it through `effective_config`) holds this lock.
    static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn obj(v: Value) -> JsonMap {
        match v {
            Value::Object(m) => m,
            other => panic!("not an object: {}", other),
        }
    }

    fn env_pairs(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
    }

    /// Default settings with some keys replaced.
    fn cfg_map(changes: Value) -> JsonMap {
        let mut m = default_config_map();
        for (k, v) in obj(changes) {
            m.insert(k, v);
        }
        m
    }

    fn utc(s: &str) -> DateTime<Utc> {
        DateTime::parse_from_rfc3339(s).unwrap().with_timezone(&Utc)
    }

    #[test]
    fn defaults_short_on_bulletin_off_long_off() {
        let cfg: AppConfig =
            serde_json::from_str(r#"{"rss_feeds": [], "medium_tags": []}"#).unwrap();
        assert!(cfg.enable_radio, "short (Flash Briefing) defaults on");
        assert!(!cfg.enable_bulletin, "bulletin defaults off");
        assert!(!cfg.enable_podcast, "long (Full Podcast) defaults off");
        assert!(cfg.enable_tldr);
        assert_eq!((cfg.bulletin_min_minutes, cfg.bulletin_max_minutes), (6, 15));
        assert!(cfg.personality_radio && cfg.personality_podcast && !cfg.personality_bulletin);
        assert_eq!(cfg.timezone, "UTC");
        assert_eq!(cfg.tts_engine, "phonon", "Phonon is the default engine");
        assert!(cfg.voice_short.is_none() && cfg.voice_bulletin.is_none(), "voices follow the engine default");
        assert!(cfg.bulletin_pm_enabled && !cfg.radio_pm_enabled);
        assert!(!cfg.podcast_pm_enabled && !cfg.ingest_pm_enabled);
        assert!(cfg.radio_am_enabled && cfg.bulletin_am_enabled);
        assert!(cfg.podcast_am_enabled && cfg.ingest_am_enabled);
        assert_eq!(cfg.radio_am_time, "06:00");
        assert_eq!(cfg.bulletin_pm_time, "12:30");
        assert!(!cfg.labs_ingest_enabled && !cfg.labs_ingest_notify_missing);
        assert_eq!(cfg.labs_ingest_path, "dropbox://inbox/{yyyy}-{mm}-{dd}-{slot}.md");
        assert!(!cfg.dropbox_radio && !cfg.dropbox_bulletin && cfg.dropbox_folder.is_empty());

        // An existing config.json with an explicit true keeps it.
        let old: AppConfig = serde_json::from_str(
            r#"{"rss_feeds": [], "medium_tags": [], "enable_podcast": true}"#,
        )
        .unwrap();
        assert!(old.enable_podcast);
    }

    #[test]
    fn existing_installs_with_edge_voices_load_and_keep_their_names() {
        // Upgrading: config.json has Edge voice names and no tts_engine. The
        // names are kept as stored; the scraper falls back per engine.
        let old: AppConfig = serde_json::from_str(
            r#"{"rss_feeds": [], "medium_tags": [], "voice_short": "en-GB-SoniaNeural",
                "voice_long": "en-US-GuyNeural", "voice_bulletin": "en-GB-RyanNeural"}"#,
        )
        .unwrap();
        assert_eq!(old.tts_engine, "phonon");
        assert_eq!(old.voice_short.as_deref(), Some("en-GB-SoniaNeural"));
        let edge: AppConfig = serde_json::from_str(
            r#"{"rss_feeds": [], "medium_tags": [], "tts_engine": "edge"}"#,
        )
        .unwrap();
        assert_eq!(edge.tts_engine, "edge");
        assert_eq!(AppConfig::default().tts_engine, "phonon");
    }

    #[test]
    fn preview_voice_identifier_accepts_phonon_and_edge_names() {
        for ok in ["Freya", "Elodie-Rose", "Maeve", "Lucía-Sol", "Noémie", "en-GB-SoniaNeural",
                   "en-US-AvaMultilingualNeural", "voice_1"] {
            assert!(is_valid_voice_identifier(ok), "{ok} should be accepted");
        }
        for bad in ["", "-Freya", "--out", "a b", "Freya;rm", "../x", "a/b", "Freya\n", "a$b",
                    &"x".repeat(65)] {
            assert!(!is_valid_voice_identifier(bad), "{bad:?} should be rejected");
        }
    }

    #[test]
    fn preview_engine_names_parse() {
        assert_eq!(parse_tts_engine("phonon"), Some("phonon"));
        assert_eq!(parse_tts_engine(" Edge "), Some("edge"));
        assert_eq!(parse_tts_engine("festival"), None);
        assert_eq!(parse_tts_engine(""), None);
    }

    /// `Default` and the serde defaults must describe the same configuration,
    /// otherwise a missing key and a fresh install would behave differently.
    #[test]
    fn default_impl_matches_serde_defaults() {
        let from_serde: AppConfig =
            serde_json::from_str(r#"{"rss_feeds": [], "medium_tags": []}"#).unwrap();
        let mut a = serde_json::to_value(AppConfig::default()).unwrap();
        let mut b = serde_json::to_value(from_serde).unwrap();
        for v in [&mut a, &mut b] {
            let m = v.as_object_mut().unwrap();
            m.remove("rss_feeds");
            m.remove("medium_tags");
        }
        assert_eq!(a, b);
    }

    #[test]
    fn env_values_are_coerced_by_field_type() {
        // strings stay raw
        assert_eq!(coerce_env_value("0612", Some(&json!("06:00"))).unwrap(), json!("0612"));
        // bools
        for t in ["true", "1", "YES", "on"] {
            assert_eq!(coerce_env_value(t, Some(&json!(false))).unwrap(), json!(true));
        }
        for f in ["false", "0", "no", "OFF"] {
            assert_eq!(coerce_env_value(f, Some(&json!(true))).unwrap(), json!(false));
        }
        assert!(coerce_env_value("maybe", Some(&json!(true))).is_err());
        // numbers
        assert_eq!(coerce_env_value(" 20 ", Some(&json!(10))).unwrap(), json!(20));
        assert!(coerce_env_value("abc", Some(&json!(10))).is_err());
        assert_eq!(coerce_env_value("1.5", Some(&json!(1.0))).unwrap(), json!(1.5));
        // lists: JSON or comma separated
        assert_eq!(coerce_env_value(r#"["a","b"]"#, Some(&json!([]))).unwrap(), json!(["a", "b"]));
        assert_eq!(coerce_env_value("a, b ,,c", Some(&json!([]))).unwrap(), json!(["a", "b", "c"]));
        // null / unknown: JSON if it parses, else the string
        assert_eq!(coerce_env_value("gemini", Some(&Value::Null)).unwrap(), json!("gemini"));
        assert_eq!(coerce_env_value("true", Some(&Value::Null)).unwrap(), json!(true));
        assert_eq!(coerce_env_value("[1,2]", None).unwrap(), json!([1, 2]));
    }

    #[test]
    fn deployment_layer_precedence_and_overrides() {
        let disk = obj(json!({
            "opds_enabled": false,          // stored, not deployment-set → survives
            "enable_tldr": false,
            "timezone": "Europe/London",    // stored, but the deployment wins
        }));
        let file = obj(json!({
            "_comment": "ignored",
            "timezone": "UTC",
            "cleanup_max_age_days": 20,
            "ntfy_token": "never-from-deployment",
            "scheduler_mode": "k8s",
            "no_such_setting": 1,
        }));
        let env = env_pairs(&[
            ("STATION_TIMEZONE", "Europe/Paris"),          // env beats the file
            ("STATION_CLEANUP_MAX_AGE_DAYS", "30"),         // coerced to a number
            ("STATION_ENABLE_BULLETIN", "yes"),             // coerced to a bool
            ("STATION_CONFIG_URL", "http://server/api/config"), // not a setting
            ("STATION_BOGUS", "1"),                         // unknown → ignored
            ("STATION_RADIO_AM_TIME", "0705"),              // string stays raw
            ("STATION_DROPBOX_FOLDER", "   "),              // blank → ignored
        ]);

        let layered = layer_config(Some(&disk), Some(&file), &env, &JsonMap::new());
        assert_eq!(layered.map["timezone"], json!("Europe/Paris"));
        assert_eq!(layered.map["cleanup_max_age_days"], json!(30));
        assert_eq!(layered.map["enable_bulletin"], json!(true));
        assert_eq!(layered.map["radio_am_time"], json!("0705"));
        assert_eq!(layered.map["opds_enabled"], json!(false), "stored key survives");
        assert_eq!(layered.map["enable_tldr"], json!(false));
        assert_eq!(layered.map["ntfy_token"], Value::Null, "deployment never sets the token");
        let mut keys: Vec<&String> = layered.deployment.keys().collect();
        keys.sort();
        assert_eq!(
            keys,
            vec!["cleanup_max_age_days", "enable_bulletin", "radio_am_time", "timezone"]
        );
        assert!(layered.overridden.is_empty());

        // A runtime override beats the deployment — but only for deployment-set keys.
        let overrides = obj(json!({ "timezone": "Asia/Tokyo", "opds_enabled": true }));
        let layered = layer_config(Some(&disk), Some(&file), &env, &overrides);
        assert_eq!(layered.map["timezone"], json!("Asia/Tokyo"));
        assert_eq!(layered.map["opds_enabled"], json!(false), "non-deployment key is not overridable");
        assert_eq!(layered.overridden, vec!["timezone".to_string()]);

        // Env is typed against the file's value when the file set the key.
        let eff = build_effective(Some(&disk), Some(&file), &env, &overrides);
        assert_eq!(eff.cfg.timezone, "Asia/Tokyo");
        assert_eq!(eff.runtime_overridden, vec!["timezone".to_string()]);
        assert!(eff.deployment_set.contains(&"cleanup_max_age_days".to_string()));

        // "Fresh state": no overrides → back to the deployment value.
        let eff = build_effective(Some(&disk), Some(&file), &env, &JsonMap::new());
        assert_eq!(eff.cfg.timezone, "Europe/Paris");
        assert!(eff.runtime_overridden.is_empty());
    }

    #[test]
    fn an_invalid_layer_degrades_instead_of_failing() {
        let file = obj(json!({ "cleanup_max_age_days": "not a number" }));
        let eff = build_effective(None, Some(&file), &[], &JsonMap::new());
        assert_eq!(eff.cfg.cleanup_max_age_days, 10, "fell back to a valid layer");
    }

    #[test]
    fn schedule_times_migrate_from_the_old_daily_run() {
        let disk = obj(json!({
            "daily_run_hour": 7, "daily_run_minute": 15,
            "bulletin_am_time": "08:00",           // explicit key is kept
        }));
        let layered = layer_config(Some(&disk), None, &[], &JsonMap::new());
        assert_eq!(layered.map["radio_am_time"], json!("07:15"));
        assert_eq!(layered.map["podcast_am_time"], json!("07:15"));
        assert_eq!(layered.map["ingest_am_time"], json!("07:15"));
        assert_eq!(layered.map["bulletin_am_time"], json!("08:00"));
        assert_eq!(layered.map["radio_pm_time"], json!("12:30"), "pm times are not migrated");

        // No legacy keys at all → plain defaults.
        let layered = layer_config(Some(&obj(json!({}))), None, &[], &JsonMap::new());
        assert_eq!(layered.map["radio_am_time"], json!("06:00"));
    }

    fn write_json(path: &Path, v: &Value) {
        std::fs::write(path, serde_json::to_string_pretty(v).unwrap()).unwrap();
    }

    fn read_json(path: &Path) -> JsonMap {
        obj(serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap())
    }

    /// POST /api/config against a deployment-supplied setting, end to end
    /// through `effective_config`. Single test: it sets process-global env.
    #[tokio::test]
    async fn post_config_stores_overrides_and_never_writes_deployment_keys() {
        let _env = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let tmp = TempDir::new("post_config");
        let data = tmp.0.join("data");
        std::fs::create_dir_all(&data).unwrap();
        let deploy = tmp.0.join("deploy-config.json");
        write_json(&deploy, &json!({ "timezone": "Europe/London", "cleanup_max_age_days": 20 }));
        std::env::set_var("DEPLOY_CONFIG", &deploy);
        std::env::set_var("SEED_CONFIG", tmp.0.join("no-seed.json"));
        std::env::remove_var("NTFY_TOKEN");
        // A legacy token already stored on the PVC (test value, not a secret).
        write_json(&data.join("config.json"), &json!({ "ntfy_token": "legacy-test-value" }));

        let state = AppState::new(data.clone(), tmp.0.join("frontend"));
        let eff = effective_config(&state);
        assert_eq!(eff.cfg.timezone, "Europe/London");
        assert_eq!(eff.deployment_set, vec!["cleanup_max_age_days", "timezone"]);

        // GET: effective + response-only fields, token never returned.
        let Json(got) = handle_get_config(State(state.clone())).await;
        assert!(got.ntfy_token.is_none());
        assert!(got.ntfy_token_set, "a legacy stored token counts as set");
        assert_eq!(got.deployment_set, vec!["cleanup_max_age_days", "timezone"]);
        assert!(got.runtime_overridden.is_empty());
        assert!(matches!(got.scheduler_mode.as_str(), "internal" | "k8s"));

        // POST: a deployment key with a different value → override, not disk.
        let body = json!({
            "timezone": "Asia/Tokyo",
            "enable_tldr": false,                 // ordinary key → disk
            "deployment_set": ["x"],              // response-only → dropped
            "ntfy_token": "should-be-ignored",    // never accepted
        });
        let status = handle_post_config(State(state.clone()), Json(body)).await.unwrap();
        assert_eq!(status, StatusCode::OK);

        let eff = effective_config(&state);
        assert_eq!(eff.cfg.timezone, "Asia/Tokyo");
        assert!(!eff.cfg.enable_tldr);
        assert_eq!(eff.runtime_overridden, vec!["timezone"]);

        let disk = read_json(&data.join("config.json"));
        assert_ne!(disk.get("timezone"), Some(&json!("Asia/Tokyo")), "override never written to disk");
        assert_ne!(disk.get("cleanup_max_age_days"), Some(&json!(20)));
        assert_eq!(disk["enable_tldr"], json!(false));
        assert!(!disk.contains_key("deployment_set") && !disk.contains_key("runtime_overridden"));
        assert_eq!(disk["ntfy_token"], json!("legacy-test-value"), "legacy token kept, payload ignored");

        // POST the deployment's own value → the override is cleared.
        handle_post_config(State(state.clone()), Json(json!({ "timezone": "Europe/London" })))
            .await
            .unwrap();
        let eff = effective_config(&state);
        assert_eq!(eff.cfg.timezone, "Europe/London");
        assert!(eff.runtime_overridden.is_empty());

        // Clear by key, and clear all (empty list).
        handle_post_config(State(state.clone()), Json(json!({ "timezone": "Asia/Tokyo", "cleanup_max_age_days": 5 })))
            .await
            .unwrap();
        assert_eq!(effective_config(&state).runtime_overridden, vec!["cleanup_max_age_days", "timezone"]);
        handle_clear_overrides(
            State(state.clone()),
            Json(ClearOverridesRequest { keys: vec!["timezone".to_string()] }),
        )
        .await;
        assert_eq!(effective_config(&state).runtime_overridden, vec!["cleanup_max_age_days"]);
        handle_clear_overrides(State(state.clone()), Json(ClearOverridesRequest::default())).await;
        assert!(effective_config(&state).runtime_overridden.is_empty());

        // A bad value is rejected and changes nothing.
        let bad = handle_post_config(State(state.clone()), Json(json!({ "cleanup_max_age_days": "soon" }))).await;
        assert_eq!(bad, Err(StatusCode::BAD_REQUEST));
        assert!(effective_config(&state).runtime_overridden.is_empty());

        // Overrides live in memory only: a fresh state starts clean.
        handle_post_config(State(state.clone()), Json(json!({ "timezone": "Asia/Tokyo" }))).await.unwrap();
        assert_eq!(effective_config(&state).cfg.timezone, "Asia/Tokyo");
        let fresh = AppState::new(data.clone(), tmp.0.join("frontend"));
        assert_eq!(effective_config(&fresh).cfg.timezone, "Europe/London");

        // OPDS goes through the effective config: the deployment can switch it off
        // even though config.json says it is on.
        assert!(read_json(&data.join("config.json"))["opds_enabled"].as_bool().unwrap_or(true));
        write_json(&deploy, &json!({ "opds_enabled": false }));
        let res = handle_opds(State(fresh.clone())).await;
        assert_eq!(res.err(), Some(StatusCode::NOT_FOUND));
        write_json(&deploy, &json!({}));
        assert!(handle_opds(State(fresh)).await.is_ok());

        // A fresh (empty) PVC comes back with the deployment's settings.
        write_json(&deploy, &json!({ "enable_bulletin": true }));
        let empty = tmp.0.join("empty-pvc");
        std::fs::create_dir_all(&empty).unwrap();
        let state = AppState::new(empty.clone(), tmp.0.join("frontend"));
        assert!(effective_config(&state).cfg.enable_bulletin);
        assert!(empty.join("config.json").exists(), "config.json is materialised");

        std::env::remove_var("DEPLOY_CONFIG");
        std::env::remove_var("SEED_CONFIG");
    }

    // ═══════════════════════════════════════════════════════════════
    // Scheduling
    // ═══════════════════════════════════════════════════════════════

    #[test]
    fn due_tracks_follow_the_local_time_slot_and_enabled_flags() {
        let m = cfg_map(json!({
            "enable_bulletin": true,
            "enable_podcast": true,
            "bulletin_pm_time": "12:30",
            "radio_pm_enabled": true,
            "radio_pm_time": "18:00",
        }));
        assert_eq!(due_tracks(&m, "am", 6, 0), vec!["radio", "bulletin", "podcast"]);
        assert_eq!(due_tracks(&m, "pm", 12, 30), vec!["bulletin"]);
        assert_eq!(due_tracks(&m, "pm", 18, 0), vec!["radio"]);
        assert!(due_tracks(&m, "am", 6, 1).is_empty());
        assert!(due_tracks(&m, "pm", 6, 0).is_empty(), "times are per slot");

        // ingest needs labs_ingest_enabled as well as its slot flag
        assert!(!due_tracks(&m, "am", 6, 0).contains(&"ingest"));
        let m = cfg_map(json!({ "labs_ingest_enabled": true }));
        assert!(due_tracks(&m, "am", 6, 0).contains(&"ingest"));

        // a track switched off is never due
        let m = cfg_map(json!({ "enable_radio": false }));
        assert!(!due_tracks(&m, "am", 6, 0).contains(&"radio"));
    }

    #[test]
    fn scheduler_uses_the_configured_timezone_including_bst() {
        let m = cfg_map(json!({ "enable_bulletin": true }));
        let london = parse_tz("Europe/London").unwrap();

        // 05:00 UTC in July is 06:00 BST → fires
        let mut s = ScheduleState::default();
        assert_eq!(s.collect_due(&m, utc("2026-07-01T05:00:00Z"), london), 1);
        // the same instant in UTC is 05:00 → nothing due
        let mut s = ScheduleState::default();
        assert_eq!(s.collect_due(&m, utc("2026-07-01T05:00:00Z"), Tz::UTC), 0);
        // winter: 06:00 UTC is 06:00 GMT
        let mut s = ScheduleState::default();
        assert_eq!(s.collect_due(&m, utc("2026-12-14T06:00:00Z"), london), 1);

        assert!(parse_tz("Not/AZone").is_none());
        assert_eq!(parse_hhmm("06:05"), Some((6, 5)));
        assert_eq!(parse_hhmm("24:00"), None);
        assert_eq!(parse_hhmm("0605"), None);
    }

    #[test]
    fn each_slot_and_time_fires_once_and_same_minute_tracks_merge() {
        let m = cfg_map(json!({ "enable_bulletin": true, "enable_podcast": true }));
        let mut s = ScheduleState::default();
        let t0 = utc("2026-07-01T06:00:05Z");

        assert_eq!(s.collect_due(&m, t0, Tz::UTC), 1);
        // radio + bulletin + podcast run together, with the TLDR (am slot)
        let run = s.take_next(t0).unwrap();
        assert_eq!(run.slot, "am");
        assert_eq!(run.tracks, vec!["radio", "bulletin", "podcast", "tldr"]);
        assert_eq!(run.tracks.join(","), "radio,bulletin,podcast,tldr");

        // the loop wakes again inside the same minute → no second run
        assert_eq!(s.collect_due(&m, utc("2026-07-01T06:00:35Z"), Tz::UTC), 0);
        assert!(s.take_next(t0).is_none());

        // the same slot at a different time later the same day is a new trigger
        let m2 = cfg_map(json!({ "radio_am_time": "06:05" }));
        assert_eq!(s.collect_due(&m2, utc("2026-07-01T06:05:00Z"), Tz::UTC), 1);
        assert_eq!(s.take_next(t0).unwrap().tracks, vec!["radio", "tldr"]);

        // next day, same time → fires again
        assert_eq!(s.collect_due(&m, utc("2026-07-02T06:00:00Z"), Tz::UTC), 1);

        // pm bulletin alone: no TLDR (not am, no radio/podcast)
        assert_eq!(s.collect_due(&m, utc("2026-07-02T12:30:00Z"), Tz::UTC), 1);
        let _am = s.take_next(t0).unwrap();
        let pm = s.take_next(t0).unwrap();
        assert_eq!((pm.slot, pm.tracks), ("pm", vec!["bulletin"]));

        // ingest with its own time runs on its own
        let m3 = cfg_map(json!({ "labs_ingest_enabled": true, "ingest_am_time": "07:00" }));
        assert_eq!(s.collect_due(&m3, utc("2026-07-02T07:00:00Z"), Tz::UTC), 1);
        assert_eq!(s.take_next(t0).unwrap().tracks, vec!["ingest", "tldr"]);
    }

    #[test]
    fn a_trigger_waits_for_a_busy_scraper_but_not_forever() {
        let m = cfg_map(json!({}));
        let mut s = ScheduleState::default();
        let t0 = utc("2026-07-01T06:00:00Z");
        assert_eq!(s.collect_due(&m, t0, Tz::UTC), 1);
        // 10 minutes later it is still waiting and can be started
        assert_eq!(s.pending.len(), 1);
        let later = t0 + Duration::minutes(10);
        assert!(s.take_next(later).is_some());

        // after 61 minutes a queued trigger is dropped
        let mut s = ScheduleState::default();
        s.collect_due(&m, t0, Tz::UTC);
        assert!(s.take_next(t0 + Duration::minutes(61)).is_none());
        assert!(s.pending.is_empty());
    }

    #[test]
    fn manual_run_uses_all_enabled_tracks_and_the_local_slot() {
        let m = cfg_map(json!({ "enable_bulletin": true, "enable_podcast": true }));
        let london = parse_tz("Europe/London").unwrap();
        let (slot, tracks) = manual_run(&m, utc("2026-07-01T10:00:00Z"), london); // 11:00 BST
        assert_eq!(slot, "am");
        assert_eq!(tracks, vec!["radio", "bulletin", "podcast", "tldr"]);
        let (slot, _) = manual_run(&m, utc("2026-07-01T11:30:00Z"), london); // 12:30 BST
        assert_eq!(slot, "pm");

        // ingest only when labs ingest is on; TLDR only when enabled
        let m = cfg_map(json!({ "labs_ingest_enabled": true, "enable_tldr": false }));
        let (_, tracks) = manual_run(&m, utc("2026-07-01T10:00:00Z"), Tz::UTC);
        assert_eq!(tracks, vec!["radio", "ingest"]);
    }

    #[test]
    fn cronjob_names_default_and_parse() {
        assert_eq!(parse_cronjob_names(None), vec!["news-scraper", "news-scraper-pm"]);
        assert_eq!(parse_cronjob_names(Some(" a , b ,, ")), vec!["a", "b"]);
        assert_eq!(parse_cronjob_names(Some(" , ")), vec!["news-scraper", "news-scraper-pm"]);
    }

    // ═══════════════════════════════════════════════════════════════
    // Media, briefings, cleanup, /media
    // ═══════════════════════════════════════════════════════════════

    #[test]
    fn media_listing_includes_briefing_sidecars_but_not_folders_or_snapshots() {
        let tmp = TempDir::new("media_briefings");
        std::fs::write(tmp.0.join("daily-news-20260704-060101.epub"), b"").unwrap();
        std::fs::write(tmp.0.join("news-bulletin-20260704-060101.json"), b"{}").unwrap();
        std::fs::create_dir_all(tmp.0.join("news-bulletin-20260704-060101")).unwrap();
        std::fs::write(tmp.0.join("news-bulletin-20260704-060101/full.mp3"), b"x").unwrap();
        std::fs::write(tmp.0.join("ingest-20260704-070000.json"), b"{}").unwrap();
        std::fs::create_dir_all(tmp.0.join("ingest-20260704-070000")).unwrap();
        std::fs::write(tmp.0.join("articles-20250101-000000.json"), b"[]").unwrap(); // not media
        std::fs::write(tmp.0.join("scraped_urls.json"), b"[]").unwrap();
        std::fs::write(tmp.0.join("config.json"), b"{}").unwrap();

        let entries = list_media_files(&tmp.0);
        assert_eq!(entries.len(), 2, "articles-*.json must not create a group: {:?}", entries);
        assert_eq!(entries[0].date, "20260704-070000");
        assert_eq!(entries[0].ingest.as_deref(), Some("ingest-20260704-070000.json"));
        assert_eq!(entries[0].bulletin, None);
        assert_eq!(entries[1].date, "20260704-060101");
        assert_eq!(entries[1].bulletin.as_deref(), Some("news-bulletin-20260704-060101.json"));
        assert_eq!(entries[1].epub.as_deref(), Some("daily-news-20260704-060101.epub"));
    }

    #[test]
    fn briefings_are_newest_first_across_kinds_and_skip_bad_sidecars() {
        let tmp = TempDir::new("briefings");
        let w = |name: &str, body: &str| std::fs::write(tmp.0.join(name), body).unwrap();
        w("news-bulletin-20260703-060000.json", r#"{"track":"bulletin","title":"old"}"#);
        w("news-bulletin-20260704-060101.json", r#"{"track":"bulletin","title":"mid"}"#);
        w("ingest-20260704-070000.json", r#"{"track":"ingest","title":"new"}"#);
        w("ingest-20260705-000000.json", "{ not json");
        w("articles-20260706-000000.json", "[]");

        let list = list_briefings(&tmp.0);
        let titles: Vec<&str> = list.iter().map(|b| b["title"].as_str().unwrap()).collect();
        assert_eq!(titles, vec!["new", "mid", "old"]);
        assert_eq!(list[0]["sidecar"], json!("ingest-20260704-070000.json"));
        assert_eq!(list[0]["folder"], json!("ingest-20260704-070000"));
        assert_eq!(list[1]["folder"], json!("news-bulletin-20260704-060101"));
    }

    fn set_age(path: &Path, days: u64) {
        let f = std::fs::File::options().write(true).open(path).unwrap();
        f.set_modified(std::time::SystemTime::now() - std::time::Duration::from_secs(days * 86_400))
            .unwrap();
    }

    #[tokio::test]
    async fn cleanup_removes_old_briefing_folders_with_sidecars_and_keeps_state_files() {
        let tmp = TempDir::new("cleanup_briefings");
        let d = &tmp.0;
        let mk = |folder: &str, sidecar: bool| {
            std::fs::create_dir_all(d.join(folder).join("sub")).unwrap();
            std::fs::write(d.join(folder).join("full.mp3"), b"x").unwrap();
            std::fs::write(d.join(folder).join("sub").join("01.mp3"), b"x").unwrap();
            if sidecar {
                std::fs::write(d.join(format!("{}.json", folder)), b"{}").unwrap();
            }
        };
        // old sidecar → folder and sidecar go, even though the name says "future"
        mk("ingest-20990101-000000", true);
        set_age(&d.join("ingest-20990101-000000.json"), 30);
        // fresh sidecar → kept, even though the folder name's date is ancient
        mk("news-bulletin-20200101-060000", true);
        // no sidecar: judged by the date in the folder name
        mk("news-bulletin-20200102-060000", false);
        // no sidecar and no date → kept
        mk("ingest-nodate", false);
        // orphan old sidecar
        std::fs::write(d.join("ingest-20200103-000000.json"), b"{}").unwrap();
        set_age(&d.join("ingest-20200103-000000.json"), 30);
        // unrelated folder is never touched
        std::fs::create_dir_all(d.join("other-20200101")).unwrap();
        // state files
        for f in ["config.json", "scrape_history.json", "scraped_urls.json", "source_activity.json"] {
            std::fs::write(d.join(f), b"{}").unwrap();
            set_age(&d.join(f), 400);
        }

        cleanup_old_files(d, 10).await;

        assert!(!d.join("ingest-20990101-000000").exists());
        assert!(!d.join("ingest-20990101-000000.json").exists());
        assert!(d.join("news-bulletin-20200101-060000").exists(), "fresh sidecar protects its folder");
        assert!(d.join("news-bulletin-20200101-060000.json").exists());
        assert!(!d.join("news-bulletin-20200102-060000").exists(), "name date decides without a sidecar");
        assert!(d.join("ingest-nodate").exists());
        assert!(!d.join("ingest-20200103-000000.json").exists());
        assert!(d.join("other-20200101").exists());
        for f in ["config.json", "scrape_history.json", "scraped_urls.json", "source_activity.json"] {
            assert!(d.join(f).exists(), "{} must survive cleanup", f);
        }
    }

    #[test]
    fn media_path_allow_list() {
        for ok in [
            "/a.mp3", "/book.epub", "/news-bulletin-20260101-000000.json",
            "/ingest-20260101-000000.json", "/news-bulletin-20260101-000000/full.mp3",
            "/ingest-20260101-000000/01.mp3", "/ingest-20260101-000000/sub/02.mp3",
        ] {
            assert!(is_servable_media_path(ok), "{} should be served", ok);
        }
        for bad in [
            "", "/", "/config.json", "/scrape_history.json", "/scraped_urls.json",
            "/source_activity.json", "/articles-20260101-000000.json", "/.hidden.mp3",
            "/../config.json", "/news-bulletin-20260101-000000/../config.json",
            "/news-bulletin-20260101-000000/.secret", "/some-folder/a.mp3",
            "/news-bulletin-20260101-000000", "/x.mp3/", "//config.json", "/a\\b.mp3",
        ] {
            assert!(!is_servable_media_path(bad), "{:?} must be refused", bad);
        }
        assert_eq!(percent_decode("%2e%2e/a%20b%2Fc%zz%"), "../a b/c%zz%");
    }

    async fn get(app: &Router, uri: &str, range: Option<&str>) -> (StatusCode, Vec<u8>) {
        let mut req = axum::http::Request::builder().uri(uri);
        if let Some(r) = range {
            req = req.header("range", r);
        }
        let resp = app
            .clone()
            .oneshot(req.body(axum::body::Body::empty()).unwrap())
            .await
            .unwrap();
        let status = resp.status();
        let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX).await.unwrap();
        (status, bytes.to_vec())
    }

    #[tokio::test]
    async fn media_route_serves_only_the_allow_list_and_supports_byte_ranges() {
        let tmp = TempDir::new("media_route");
        let data = tmp.0.join("data");
        let frontend = tmp.0.join("frontend");
        std::fs::create_dir_all(data.join("news-bulletin-20260101-000000")).unwrap();
        std::fs::create_dir_all(&frontend).unwrap();
        std::fs::write(data.join("a.mp3"), b"0123456789").unwrap();
        std::fs::write(data.join("config.json"), b"{\"x\":1}").unwrap();
        std::fs::write(data.join("scrape_history.json"), b"[]").unwrap();
        std::fs::write(data.join("articles-20260101-000000.json"), b"[]").unwrap();
        std::fs::write(data.join(".dot.mp3"), b"x").unwrap();
        std::fs::write(data.join("news-bulletin-20260101-000000.json"), b"{\"title\":\"t\"}").unwrap();
        std::fs::write(data.join("news-bulletin-20260101-000000/full.mp3"), b"abcdef").unwrap();
        std::fs::write(frontend.join("onair.html"), b"<html>on air</html>").unwrap();
        std::fs::write(
            data.join("ingest-20260102-000000.json"),
            br#"{"track":"ingest","title":"i"}"#,
        )
        .unwrap();

        let app = build_router(AppState::new(data.clone(), frontend.clone()));

        // byte range → 206 with exactly 4 bytes
        let (status, body) = get(&app, "/media/a.mp3", Some("bytes=0-3")).await;
        assert_eq!(status, StatusCode::PARTIAL_CONTENT);
        assert_eq!(body, b"0123");
        // whole file
        let (status, body) = get(&app, "/media/a.mp3", None).await;
        assert_eq!((status, body.len()), (StatusCode::OK, 10));

        // state files, snapshots, dotfiles, traversal → 404
        for uri in [
            "/media/config.json",
            "/media/scrape_history.json",
            "/media/articles-20260101-000000.json",
            "/media/.dot.mp3",
            "/media/%2e%2e/config.json",
            "/media/..%2fconfig.json",
            "/media/news-bulletin-20260101-000000/%2e%2e/config.json",
            "/media/",
        ] {
            let (status, _) = get(&app, uri, None).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{} must be refused", uri);
        }

        // briefing sidecar and folder audio are served, with range support
        let (status, _) = get(&app, "/media/news-bulletin-20260101-000000.json", None).await;
        assert_eq!(status, StatusCode::OK);
        let (status, body) = get(&app, "/media/news-bulletin-20260101-000000/full.mp3", Some("bytes=1-2")).await;
        assert_eq!((status, body), (StatusCode::PARTIAL_CONTENT, b"bc".to_vec()));

        // /api/briefings and /onair are routed
        let (status, body) = get(&app, "/api/briefings", None).await;
        assert_eq!(status, StatusCode::OK);
        let v: Value = serde_json::from_slice(&body).unwrap();
        let titles: Vec<&str> = v["briefings"].as_array().unwrap().iter()
            .map(|b| b["title"].as_str().unwrap()).collect();
        assert_eq!(titles, vec!["i", "t"]);
        let (status, body) = get(&app, "/onair", None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, b"<html>on air</html>");
    }

    #[test]
    fn ingest_missing_marker_is_detected_in_run_logs() {
        let lines: Vec<String> = [
            "--- Starting news scraper pipeline ---",
            "[ERROR] INGEST_MISSING: dropbox://inbox/2026-12-14-am.md",
            "all fine otherwise",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        let hits = ingest_missing_lines(&lines);
        assert_eq!(hits.len(), 1);
        assert!(hits[0].contains("2026-12-14-am.md"));
        assert!(ingest_missing_lines(&lines[..1]).is_empty());
    }
}
