mod updater;

use std::fs;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use tauri::path::BaseDirectory;
use tauri::Manager;
use tauri_plugin_deep_link::DeepLinkExt;
use tauri_plugin_shell::process::CommandChild;
use tauri_plugin_shell::ShellExt;

const APP_NAME: &str = "music-dl";
const LOG_DIR_NAME: &str = "logs";
const DESKTOP_LOG_FILE_NAME: &str = "music-dl-desktop";
const LOG_MAX_BYTES: u128 = 1024 * 1024;
const LOG_KEEP_FILES: usize = 3;
const READY_STATUS: &str = "ready";
const BROWSER_MODE: &str = "browser";
const SIDECAR_MODE: &str = "tauri-sidecar";
const HEALTH_PATH: &str = "/api/server/health";
// Onedir PyInstaller bundle shipped as a Tauri resource (bundle.resources).
const SIDECAR_RESOURCE_DIR: &str = "binaries/music-dl-server";
const DEEP_LINK_SCHEME: &str = "music-dl";
const POLL_INTERVAL: Duration = Duration::from_millis(200);
const POLL_TIMEOUT: Duration = Duration::from_secs(30);
const HEALTH_TIMEOUT: Duration = Duration::from_secs(2);
const STALE_STOP_TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Clone, Debug, PartialEq, Eq)]
struct HealthEndpoint {
    port: u16,
    path: String,
}

#[derive(Clone, Debug, serde::Deserialize)]
struct DaemonMetadata {
    app: String,
    status: String,
    pid: u32,
    base_url: String,
    health_url: String,
    mode: String,
    #[serde(default)]
    version: Option<String>,
}

#[derive(Debug, serde::Deserialize)]
struct HealthResponse {
    app: String,
    status: String,
    #[serde(default)]
    version: Option<String>,
    #[serde(default)]
    pid: Option<u32>,
}

/// Lifecycle phase of the sidecar server. Each phase owns the data that is
/// valid while the shell is in that phase.
enum SidecarPhase {
    /// Nothing is running and no spawn is in flight.
    Stopped,
    /// A spawn is reserved (`child: None`, `orphaned_pid: None`) or in flight
    /// (`child: Some`). `token` identifies the reservation so a stale spawn
    /// cannot clear a newer one. `orphaned_pid` retains a child whose handle
    /// was consumed by a failed kill so a retry can still terminate it.
    Spawning {
        token: u64,
        child: Option<CommandChild>,
        orphaned_pid: Option<u32>,
    },
    /// The bundled sidecar we spawned is ready. `child: None` means a kill was
    /// attempted and failed; `pid` still names the process the shell owns.
    OwnedReady {
        child: Option<CommandChild>,
        pid: u32,
        base_url: String,
        health_url: String,
    },
    /// A server process we did not spawn. `owns_child` is true only for an
    /// adopted tauri-sidecar process, false for a browser-mode server.
    AdoptedExternal {
        pid: u32,
        base_url: String,
        health_url: String,
        owns_child: bool,
    },
}

struct AdoptedServer {
    pid: u32,
    base_url: String,
    health_url: String,
    owns_child: bool,
}

pub(crate) struct SidecarState {
    phase: SidecarPhase,
    next_reservation: u64,
}

impl Default for SidecarState {
    fn default() -> Self {
        Self {
            phase: SidecarPhase::Stopped,
            next_reservation: 0,
        }
    }
}

impl SidecarState {
    fn phase_name(&self) -> &'static str {
        match self.phase {
            SidecarPhase::Stopped => "stopped",
            SidecarPhase::Spawning { .. } => "spawning",
            SidecarPhase::OwnedReady { .. } => "owned_ready",
            SidecarPhase::AdoptedExternal { .. } => "adopted_external",
        }
    }

    fn base_url(&self) -> Option<&str> {
        match &self.phase {
            SidecarPhase::Stopped | SidecarPhase::Spawning { .. } => None,
            SidecarPhase::OwnedReady { base_url, .. }
            | SidecarPhase::AdoptedExternal { base_url, .. } => Some(base_url),
        }
    }

    fn health_url(&self) -> Option<&str> {
        match &self.phase {
            SidecarPhase::Stopped | SidecarPhase::Spawning { .. } => None,
            SidecarPhase::OwnedReady { health_url, .. }
            | SidecarPhase::AdoptedExternal { health_url, .. } => Some(health_url),
        }
    }

    fn is_owned(&self) -> bool {
        match &self.phase {
            SidecarPhase::Stopped => false,
            SidecarPhase::Spawning { .. } | SidecarPhase::OwnedReady { .. } => true,
            SidecarPhase::AdoptedExternal { owns_child, .. } => *owns_child,
        }
    }

    /// Reserve the spawn slot. `replace` is true for restart (an owned server
    /// is torn down first), false for start (a healthy server is left alone).
    /// Callers hold the mutex, so the reservation is atomic with the check.
    /// Returns the reservation token; a failed teardown leaves the phase
    /// unchanged and propagates the error.
    fn reserve_spawn(&mut self, replace: bool) -> Result<u64, String> {
        let probe_url = match &self.phase {
            SidecarPhase::Stopped => None,
            SidecarPhase::Spawning { .. } => return Err("Sidecar is already starting".into()),
            SidecarPhase::OwnedReady { health_url, .. }
            | SidecarPhase::AdoptedExternal { health_url, .. } => Some(health_url.clone()),
        };
        if let Some(url) = probe_url.as_deref() {
            if !replace && health_url_is_ready(url) {
                return Err("Daemon is already running".into());
            }
        }
        // Start may take over from an external server that stopped answering.
        // Restart may not: the shell never kills a server it does not own.
        if replace
            && matches!(
                self.phase,
                SidecarPhase::AdoptedExternal {
                    owns_child: false,
                    ..
                }
            )
        {
            return Err("Daemon is external".into());
        }
        if !matches!(self.phase, SidecarPhase::Stopped) {
            shutdown_owned_sidecar(self)?;
        }
        self.next_reservation += 1;
        let token = self.next_reservation;
        self.phase = SidecarPhase::Spawning {
            token,
            child: None,
            orphaned_pid: None,
        };
        Ok(token)
    }

    /// Attach the freshly spawned child to the reserved spawn slot. Hands the
    /// child back if the reservation was cancelled meanwhile.
    fn register_spawned_child(&mut self, child: CommandChild) -> Result<(), CommandChild> {
        match &mut self.phase {
            SidecarPhase::Spawning {
                child: slot,
                orphaned_pid: None,
                ..
            } if slot.is_none() => {
                *slot = Some(child);
                Ok(())
            }
            _ => Err(child),
        }
    }

    /// Promote a still-registered spawn to OwnedReady. Fails if the spawn was
    /// cancelled (stop, restart, or window destroy) while we waited.
    fn commit_owned_ready(
        &mut self,
        pid: u32,
        meta_pid: u32,
        base_url: String,
        health_url: String,
    ) -> Result<(), String> {
        let reserved = matches!(
            &self.phase,
            SidecarPhase::Spawning { child: Some(child), .. } if child.pid() == pid
        );
        if !reserved {
            return Err("Sidecar start was cancelled".into());
        }
        let SidecarPhase::Spawning { child, .. } =
            std::mem::replace(&mut self.phase, SidecarPhase::Stopped)
        else {
            unreachable!("checked Spawning above");
        };
        self.phase = SidecarPhase::OwnedReady {
            child,
            pid: meta_pid,
            base_url,
            health_url,
        };
        Ok(())
    }

    /// Cancel an in-flight spawn for `pid`: move to Stopped and hand the child
    /// back so the caller kills it. Returns None if another path already did.
    fn cancel_spawn(&mut self, pid: u32) -> Option<CommandChild> {
        let reserved = matches!(
            &self.phase,
            SidecarPhase::Spawning { child: Some(child), .. } if child.pid() == pid
        );
        if !reserved {
            return None;
        }
        match std::mem::replace(&mut self.phase, SidecarPhase::Stopped) {
            SidecarPhase::Spawning { child, .. } => child,
            _ => unreachable!("checked Spawning above"),
        }
    }

    /// Release the reservation `token` if it is still the live one. A stale
    /// spawn's failure must not clear a newer reservation.
    fn abandon_reservation(&mut self, token: u64) {
        if matches!(
            self.phase,
            SidecarPhase::Spawning {
                token: active,
                child: None,
                orphaned_pid: None,
            } if active == token
        ) {
            self.phase = SidecarPhase::Stopped;
        }
    }

    /// Adopt a running server. Only legal from Stopped; a busy lifecycle is
    /// left untouched.
    fn adopt_external(&mut self, server: AdoptedServer) -> Result<(), String> {
        if !matches!(self.phase, SidecarPhase::Stopped) {
            return Err("Sidecar lifecycle is busy".into());
        }
        self.phase = SidecarPhase::AdoptedExternal {
            pid: server.pid,
            base_url: server.base_url,
            health_url: server.health_url,
            owns_child: server.owns_child,
        };
        Ok(())
    }
}

// Wrapper so we can manage CommandChild in Tauri state (needs Send + Sync).
//
// NOTE: lifecycle callers run blocking work under this single mutex (health
// probes, `ps` descendant scans, and process kills). That is a liveness
// concern, not a deadlock: a slow probe or kill blocks other lifecycle
// commands until it returns. Kept serialized on purpose for now.
pub(crate) struct Sidecar(pub(crate) Mutex<SidecarState>);

pub(crate) struct UiSecret(pub(crate) String);

fn generate_ui_secret() -> String {
    let mut buf = [0u8; 32];
    if fill_random_bytes(&mut buf) {
        return buf.iter().map(|byte| format!("{byte:02x}")).collect();
    }
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    format!("{:08x}{nanos:032x}", std::process::id())
}

fn fill_random_bytes(buf: &mut [u8]) -> bool {
    #[cfg(unix)]
    {
        if let Ok(mut file) = fs::File::open("/dev/urandom") {
            return file.read_exact(buf).is_ok();
        }
    }
    let _ = buf;
    false
}

pub(crate) struct LaunchTarget(pub(crate) Mutex<Option<String>>);

// Boot starts the sidecar before the window is built, so the first navigation
// can arrive before `main` exists. BootNav makes exactly one initial
// navigation happen (thread or setup, whichever finds the window first).
#[derive(Default)]
pub(crate) struct BootNav(pub(crate) Mutex<bool>);

#[derive(Default)]
pub(crate) struct PendingBootError(pub(crate) Mutex<Option<String>>);

#[derive(Default)]
pub(crate) struct BootPageReady(pub(crate) AtomicBool);

fn parse_health_url(url: &str) -> Result<HealthEndpoint, String> {
    let rest = url
        .strip_prefix("http://127.0.0.1:")
        .ok_or_else(|| "health_url must use http://127.0.0.1".to_string())?;
    let (port, path) = rest
        .split_once('/')
        .ok_or_else(|| "health_url must include a path".to_string())?;
    let port = port
        .parse::<u16>()
        .map_err(|_| "health_url must include a valid port".to_string())?;
    let path = format!("/{path}");

    if path != HEALTH_PATH {
        return Err("health_url must point at /api/server/health".to_string());
    }

    Ok(HealthEndpoint { port, path })
}

fn base_url_for(endpoint: &HealthEndpoint) -> String {
    format!("http://127.0.0.1:{}", endpoint.port)
}

fn metadata_base_url(meta: &DaemonMetadata) -> Result<String, String> {
    let endpoint = parse_health_url(&meta.health_url)?;
    let base_url = base_url_for(&endpoint);

    if meta.base_url != base_url {
        return Err("daemon metadata base_url does not match health_url".to_string());
    }

    Ok(base_url)
}

fn reusable_metadata(meta: &DaemonMetadata, health_ready: bool) -> bool {
    meta.app == APP_NAME && meta.status == READY_STATUS && health_ready
}

fn reusable_local_metadata(meta: &DaemonMetadata, health_ready: bool) -> bool {
    (meta.mode == BROWSER_MODE || meta.mode == SIDECAR_MODE)
        && reusable_metadata(meta, health_ready)
}

#[cfg(not(windows))]
fn process_parent_pid(pid: u32) -> Option<u32> {
    let output = std::process::Command::new("ps")
        .args(["-o", "ppid=", "-p", &pid.to_string()])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }

    String::from_utf8_lossy(&output.stdout).trim().parse().ok()
}

#[cfg(not(windows))]
fn process_has_ancestor(mut pid: u32, ancestor: u32) -> bool {
    for _ in 0..16 {
        let Some(parent) = process_parent_pid(pid) else {
            return false;
        };
        if parent == ancestor {
            return true;
        }
        if parent == 0 || parent == 1 || parent == pid {
            return false;
        }
        pid = parent;
    }

    false
}

fn sidecar_metadata_matches(meta: &DaemonMetadata, spawned_pid: u32) -> bool {
    if meta.mode != SIDECAR_MODE {
        return false;
    }

    #[cfg(windows)]
    {
        let _ = spawned_pid;
        true
    }

    #[cfg(not(windows))]
    {
        meta.pid == spawned_pid || process_has_ancestor(meta.pid, spawned_pid)
    }
}

fn resolve_daemon_home(
    home: Option<String>,
    home_drive: Option<String>,
    home_path: Option<String>,
) -> Result<PathBuf, String> {
    if let Some(home) = home.filter(|value| !value.trim().is_empty()) {
        return Ok(PathBuf::from(home));
    }

    match (home_drive, home_path) {
        (Some(drive), Some(path)) if !drive.trim().is_empty() && !path.trim().is_empty() => {
            Ok(PathBuf::from(format!("{drive}{path}")))
        }
        _ => Err("HOME is not set".to_string()),
    }
}

fn config_dir() -> Result<PathBuf, String> {
    if let Ok(config_dir) = std::env::var("MUSIC_DL_CONFIG_DIR") {
        if !config_dir.trim().is_empty() {
            return Ok(PathBuf::from(config_dir));
        }
    }

    #[cfg(windows)]
    let (home_drive, home_path) = (
        std::env::var("HOMEDRIVE").ok(),
        std::env::var("HOMEPATH").ok(),
    );
    #[cfg(not(windows))]
    let (home_drive, home_path) = (None, None);

    let home = resolve_daemon_home(std::env::var("HOME").ok(), home_drive, home_path)?;
    Ok(home.join(".config").join(APP_NAME))
}

fn daemon_metadata_path() -> Result<PathBuf, String> {
    Ok(config_dir()?.join("daemon.json"))
}

fn desktop_log_dir() -> Result<PathBuf, String> {
    Ok(config_dir()?.join(LOG_DIR_NAME))
}

pub(crate) fn desktop_log_file() -> Result<PathBuf, String> {
    Ok(desktop_log_dir()?.join(format!("{DESKTOP_LOG_FILE_NAME}.log")))
}

fn desktop_log_builder(log_dir: PathBuf) -> tauri_plugin_log::Builder {
    let mut builder = tauri_plugin_log::Builder::default()
        .level(log::LevelFilter::Info)
        .max_file_size(LOG_MAX_BYTES)
        .rotation_strategy(tauri_plugin_log::RotationStrategy::KeepSome(
            LOG_KEEP_FILES - 1,
        ))
        .file_open_strategy(tauri_plugin_log::FileOpenStrategy::Append)
        .clear_targets()
        .target(
            tauri_plugin_log::Target::new(tauri_plugin_log::TargetKind::Folder {
                path: log_dir,
                file_name: Some(DESKTOP_LOG_FILE_NAME.to_string()),
            })
            .filter(|metadata| {
                let target = metadata.target();
                target.starts_with("app_lib") || target.starts_with("music_dl")
            }),
        );
    if cfg!(debug_assertions) {
        builder = builder.target(tauri_plugin_log::Target::new(
            tauri_plugin_log::TargetKind::Stdout,
        ));
    }
    builder
}

fn read_daemon_metadata() -> Option<DaemonMetadata> {
    let path = daemon_metadata_path().ok()?;
    let body = fs::read_to_string(path).ok()?;
    serde_json::from_str(&body).ok()
}

fn health_url_is_ready(health_url: &str) -> bool {
    parse_health_url(health_url)
        .and_then(|endpoint| read_health(&endpoint))
        .map(|health| health.app == APP_NAME && health.status == READY_STATUS)
        .unwrap_or(false)
}

fn metadata_is_ready(meta: &DaemonMetadata) -> bool {
    metadata_base_url(meta).is_ok()
        && reusable_metadata(meta, health_url_is_ready(&meta.health_url))
}

fn local_metadata_is_ready(meta: &DaemonMetadata) -> bool {
    metadata_base_url(meta).is_ok()
        && reusable_local_metadata(meta, health_url_is_ready(&meta.health_url))
}

fn read_health(endpoint: &HealthEndpoint) -> Result<HealthResponse, String> {
    let addr = format!("127.0.0.1:{}", endpoint.port)
        .parse()
        .map_err(|_| "invalid health endpoint".to_string())?;
    let mut stream =
        TcpStream::connect_timeout(&addr, HEALTH_TIMEOUT).map_err(|e| e.to_string())?;
    stream
        .set_read_timeout(Some(HEALTH_TIMEOUT))
        .map_err(|e| e.to_string())?;
    stream
        .set_write_timeout(Some(HEALTH_TIMEOUT))
        .map_err(|e| e.to_string())?;

    let request = format!(
        "GET {} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nAccept: application/json\r\nConnection: close\r\n\r\n",
        endpoint.path, endpoint.port
    );
    stream
        .write_all(request.as_bytes())
        .map_err(|e| e.to_string())?;

    let mut response = String::new();
    stream
        .read_to_string(&mut response)
        .map_err(|e| e.to_string())?;
    let (head, body) = response
        .split_once("\r\n\r\n")
        .ok_or_else(|| "invalid health response".to_string())?;

    if !(head.starts_with("HTTP/1.1 200") || head.starts_with("HTTP/1.0 200")) {
        return Err("health endpoint returned a non-200 response".to_string());
    }

    serde_json::from_str(body).map_err(|e| e.to_string())
}

fn wait_for_ready_metadata(expected_pid: Option<u32>) -> Result<DaemonMetadata, String> {
    let start = Instant::now();
    while start.elapsed() < POLL_TIMEOUT {
        if let Some(meta) = read_daemon_metadata() {
            let pid_matches = expected_pid
                .map(|pid| sidecar_metadata_matches(&meta, pid))
                .unwrap_or(true);

            if pid_matches && metadata_is_ready(&meta) {
                return Ok(meta);
            }
        }
        thread::sleep(POLL_INTERVAL);
    }

    Err("Timed out waiting for daemon readiness".to_string())
}

fn adopted_from_metadata(meta: DaemonMetadata) -> Result<AdoptedServer, String> {
    let base_url = metadata_base_url(&meta)?;
    Ok(AdoptedServer {
        pid: meta.pid,
        base_url,
        health_url: meta.health_url,
        owns_child: meta.mode == SIDECAR_MODE,
    })
}

fn normalize_internal_view(view: &str) -> String {
    let raw = view.trim();
    if raw.is_empty() {
        return "home".to_string();
    }

    match raw {
        "home" | "search" | "library" | "recent-added" | "recent" | "playlists" | "favorites"
        | "downloads" | "settings" | "djai" | "upgrades" => raw.to_string(),
        _ if raw.starts_with("artist:")
            && raw.len() > "artist:".len()
            && !raw["artist:".len()..].contains(&['/', '?', '#'][..]) =>
        {
            raw.to_string()
        }
        _ if raw.starts_with("album:")
            && raw["album:".len()..]
                .chars()
                .all(|char| char.is_ascii_digit())
            && raw.len() > "album:".len() =>
        {
            raw.to_string()
        }
        _ if raw.starts_with("localalbum:") => {
            let mut parts = raw["localalbum:".len()..].split(':');
            let artist = parts.next().unwrap_or_default();
            let album = parts.next().unwrap_or_default();
            if parts.next().is_none()
                && !artist.is_empty()
                && !album.is_empty()
                && !artist.contains(&[':', '/', '?', '#'][..])
                && !album.contains(&[':', '/', '?', '#'][..])
            {
                raw.to_string()
            } else {
                "home".to_string()
            }
        }
        _ => "home".to_string(),
    }
}

fn raw_view_query_param(query: &str) -> Option<&str> {
    query
        .split('&')
        .find_map(|part| part.strip_prefix("view="))
        .filter(|value| !value.is_empty())
}

fn launch_view_from_url(raw_url: &str) -> Option<String> {
    let url = tauri::Url::parse(raw_url).ok()?;
    if url.scheme() != DEEP_LINK_SCHEME {
        return None;
    }

    let route = url
        .fragment()
        .filter(|fragment| !fragment.is_empty())
        .or_else(|| url.query().and_then(raw_view_query_param))
        .unwrap_or("home");

    Some(normalize_internal_view(route))
}

fn navigation_script_for_url(url: &str) -> String {
    let encoded = serde_json::to_string(url).unwrap_or_else(|_| "\"/\"".to_string());
    format!("window.location.replace({encoded})")
}

fn navigation_url(base_url: &str, view: Option<&str>) -> String {
    match view {
        Some(view) => format!("{base_url}#{view}"),
        None => base_url.to_string(),
    }
}

fn sidecar_base_url(handle: &tauri::AppHandle) -> Option<String> {
    let sidecar = handle.try_state::<Sidecar>()?;
    let base_url = sidecar.0.lock().ok()?.base_url().map(str::to_string);
    base_url
}

fn take_launch_view(handle: &tauri::AppHandle) -> Option<String> {
    let target = handle.try_state::<LaunchTarget>()?;
    let view = target.0.lock().ok()?.take();
    view
}

fn set_launch_view(handle: &tauri::AppHandle, view: String) {
    if let Some(target) = handle.try_state::<LaunchTarget>() {
        if let Ok(mut guard) = target.0.lock() {
            *guard = Some(view);
        }
    }
}

fn navigate_to_view(handle: &tauri::AppHandle, base_url: &str, view: Option<&str>) {
    navigate_to(handle, &navigation_url(base_url, view));
}

fn handle_launch_url(handle: &tauri::AppHandle, raw_url: &str) {
    let Some(view) = launch_view_from_url(raw_url) else {
        return;
    };

    if let Some(base_url) = sidecar_base_url(handle) {
        navigate_to_view(handle, &base_url, Some(&view));
    } else {
        set_launch_view(handle, view);
    }
}

fn handle_launch_urls<'a, I>(handle: &tauri::AppHandle, urls: I)
where
    I: IntoIterator<Item = &'a str>,
{
    for url in urls {
        handle_launch_url(handle, url);
    }
}

fn sidecar_server_path(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    let relative = format!(
        "{SIDECAR_RESOURCE_DIR}/music-dl-server{}",
        std::env::consts::EXE_SUFFIX
    );
    app.path()
        .resolve(relative, BaseDirectory::Resource)
        .map_err(|e| format!("Failed to resolve sidecar path: {e}"))
}

fn spawn_sidecar(app: &tauri::AppHandle) -> Result<CommandChild, String> {
    let secret = app
        .try_state::<UiSecret>()
        .map(|state| state.0.clone())
        .unwrap_or_else(generate_ui_secret);
    let server_path = sidecar_server_path(app)?;
    let sidecar_cmd = app
        .shell()
        .command(server_path)
        .env("MUSIC_DL_UI_SECRET", secret)
        .env("MUSIC_DL_PARENT_PID", std::process::id().to_string());
    let (_rx, child) = sidecar_cmd
        .spawn()
        .map_err(|e| format!("Failed to spawn sidecar: {e}"))?;

    Ok(child)
}

#[tauri::command]
fn get_ui_secret(secret: tauri::State<'_, UiSecret>) -> String {
    secret.0.clone()
}

#[cfg(windows)]
fn windows_sidecar_kill_args(pid: u32) -> Vec<String> {
    vec![
        "/PID".to_string(),
        pid.to_string(),
        "/T".to_string(),
        "/F".to_string(),
    ]
}

fn parse_process_parent_pairs(output: &str) -> Vec<(u32, u32)> {
    output
        .lines()
        .filter_map(|line| {
            let mut fields = line.split_whitespace();
            let pid = fields.next()?.parse::<u32>().ok()?;
            let parent_pid = fields.next()?.parse::<u32>().ok()?;
            (pid != 0 && fields.next().is_none()).then_some((pid, parent_pid))
        })
        .collect()
}

fn owned_sidecar_descendants(parent_pairs: &[(u32, u32)], wrapper_pid: u32) -> Vec<u32> {
    let mut descendants = Vec::new();
    let mut pending = vec![(wrapper_pid, 0)];
    let mut seen = std::collections::BTreeSet::new();

    while let Some((parent_pid, depth)) = pending.pop() {
        for (pid, candidate_parent_pid) in parent_pairs {
            if *candidate_parent_pid == parent_pid && seen.insert(*pid) {
                descendants.push((*pid, depth + 1));
                pending.push((*pid, depth + 1));
            }
        }
    }

    descendants.sort_by(|(left_pid, left_depth), (right_pid, right_depth)| {
        right_depth
            .cmp(left_depth)
            .then_with(|| left_pid.cmp(right_pid))
    });
    descendants.into_iter().map(|(pid, _)| pid).collect()
}

#[cfg(not(windows))]
fn owned_sidecar_descendants_from_ps(wrapper_pid: u32) -> Vec<u32> {
    let output = std::process::Command::new("ps")
        .args(["-axo", "pid=,ppid="])
        .output();
    let Ok(output) = output else {
        return Vec::new();
    };
    if !output.status.success() {
        return Vec::new();
    }

    owned_sidecar_descendants(
        &parse_process_parent_pairs(&String::from_utf8_lossy(&output.stdout)),
        wrapper_pid,
    )
}

fn kill_owned_sidecar(child: CommandChild) -> Result<(), String> {
    #[cfg(windows)]
    {
        let status = std::process::Command::new("taskkill")
            .args(windows_sidecar_kill_args(child.pid()))
            .status();
        if matches!(status, Ok(status) if status.success()) {
            return Ok(());
        }
    }

    #[cfg(not(windows))]
    for pid in owned_sidecar_descendants_from_ps(child.pid()) {
        let _ = std::process::Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .status();
    }

    child.kill().map_err(|error| error.to_string())
}

fn kill_pid(pid: u32) -> Result<(), String> {
    #[cfg(windows)]
    {
        let status = std::process::Command::new("taskkill")
            .args(windows_sidecar_kill_args(pid))
            .status()
            .map_err(|error| error.to_string())?;
        return if status.success() {
            Ok(())
        } else {
            Err(format!("taskkill /PID {pid} exited with {status}"))
        };
    }
    #[cfg(not(windows))]
    {
        let status = std::process::Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .status()
            .map_err(|error| error.to_string())?;
        if status.success() {
            Ok(())
        } else {
            Err(format!("kill {pid} exited with {status}"))
        }
    }
}

pub(crate) fn shutdown_owned_sidecar(state: &mut SidecarState) -> Result<(), String> {
    let previous = std::mem::replace(&mut state.phase, SidecarPhase::Stopped);

    match previous {
        SidecarPhase::Stopped => Ok(()),
        SidecarPhase::Spawning {
            token,
            child,
            orphaned_pid,
        } => {
            let mut pending_pid = orphaned_pid;
            if let Some(child) = child {
                let pid = child.pid();
                if let Err(err) = kill_owned_sidecar(child) {
                    // Keep the pid so a retry can still kill the child.
                    state.phase = SidecarPhase::Spawning {
                        token,
                        child: None,
                        orphaned_pid: Some(pid),
                    };
                    return Err(err);
                }
            }
            if let Some(pid) = pending_pid.take() {
                if let Err(err) = kill_pid(pid) {
                    state.phase = SidecarPhase::Spawning {
                        token,
                        child: None,
                        orphaned_pid: Some(pid),
                    };
                    return Err(err);
                }
            }
            Ok(())
        }
        SidecarPhase::OwnedReady {
            child,
            pid,
            base_url,
            health_url,
        } => {
            let mut error = None;
            let mut child_pid = None;
            if let Some(child) = child {
                child_pid = Some(child.pid());
                if let Err(err) = kill_owned_sidecar(child) {
                    error = Some(err);
                }
            }
            // Without a child handle (first attempt failed, or a retry) the
            // recorded pid is the only way to reach the process.
            let kill_pid_needed = match child_pid {
                Some(child_pid) => pid != child_pid,
                None => true,
            };
            if kill_pid_needed {
                if let Err(err) = kill_pid(pid) {
                    error.get_or_insert(err);
                }
            }
            match error {
                Some(error) => {
                    state.phase = SidecarPhase::OwnedReady {
                        child: None,
                        pid,
                        base_url,
                        health_url,
                    };
                    Err(error)
                }
                None => Ok(()),
            }
        }
        SidecarPhase::AdoptedExternal {
            pid,
            base_url,
            health_url,
            owns_child,
        } => {
            if !owns_child {
                return Ok(());
            }
            if let Err(err) = kill_pid(pid) {
                state.phase = SidecarPhase::AdoptedExternal {
                    pid,
                    base_url,
                    health_url,
                    owns_child,
                };
                return Err(err);
            }
            Ok(())
        }
    }
}

fn navigate_to(handle: &tauri::AppHandle, base_url: &str) {
    if let Some(window) = handle.get_webview_window("main") {
        let _ = window.eval(&navigation_script_for_url(base_url));
    }
}

#[derive(Debug, PartialEq, Eq)]
enum AttachDecision {
    Attach,
    ReplaceStale,
    SpawnOwn,
}

fn normalized_version(version: &str) -> &str {
    let trimmed = version.trim();
    trimmed.strip_prefix('v').unwrap_or(trimmed)
}

fn versions_equal(left: &str, right: &str) -> bool {
    normalized_version(left) == normalized_version(right)
}

fn decide_attach(
    meta_version: Option<&str>,
    own_version: &str,
    mode: &str,
    verified: bool,
) -> AttachDecision {
    if meta_version.is_some_and(|version| versions_equal(version, own_version)) {
        return AttachDecision::Attach;
    }
    if mode == SIDECAR_MODE && verified {
        AttachDecision::ReplaceStale
    } else {
        AttachDecision::SpawnOwn
    }
}

fn is_own_bundle_server_command(cmd: &str, own_dir: &str) -> bool {
    let own_dir = own_dir.trim().trim_end_matches('/');
    if own_dir.is_empty() {
        return false;
    }
    let expected = format!("{own_dir}/music-dl-server");
    match cmd.trim().strip_prefix(&expected) {
        Some(rest) => rest.is_empty() || rest.starts_with(char::is_whitespace),
        None => false,
    }
}

#[cfg(not(windows))]
fn process_command_line(pid: u32) -> Option<String> {
    let output = std::process::Command::new("ps")
        .args(["-o", "command=", "-p", &pid.to_string()])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let command = String::from_utf8_lossy(&output.stdout).trim().to_string();
    (!command.is_empty()).then_some(command)
}

#[cfg(not(windows))]
fn own_server_dir(app: &tauri::AppHandle) -> Option<String> {
    app.path()
        .resolve(SIDECAR_RESOURCE_DIR, BaseDirectory::Resource)
        .ok()
        .map(|dir| dir.to_string_lossy().into_owned())
}

// daemon.json and /health must not contradict each other about the version. A
// version missing from either side (older servers did not report one) is not a
// contradiction, so the pid and process checks decide.
fn recorded_versions_consistent(file_version: Option<&str>, live_version: Option<&str>) -> bool {
    match (file_version, live_version) {
        (Some(file), Some(live)) => versions_equal(file, live),
        _ => true,
    }
}

fn verified_stale_sidecar(meta: &DaemonMetadata, app: &tauri::AppHandle) -> bool {
    let Ok(endpoint) = parse_health_url(&meta.health_url) else {
        return false;
    };
    let Ok(health) = read_health(&endpoint) else {
        return false;
    };
    if health.pid != Some(meta.pid) {
        return false;
    }
    if !recorded_versions_consistent(meta.version.as_deref(), health.version.as_deref()) {
        return false;
    }

    #[cfg(windows)]
    {
        let _ = app;
        return true;
    }

    #[cfg(not(windows))]
    {
        let Some(own_dir) = own_server_dir(app) else {
            return false;
        };
        let Some(command) = process_command_line(meta.pid) else {
            return false;
        };
        is_own_bundle_server_command(&command, &own_dir)
    }
}

fn signal_external_sidecar(pid: u32) {
    #[cfg(windows)]
    let _ = std::process::Command::new("taskkill")
        .args(windows_sidecar_kill_args(pid))
        .status();

    #[cfg(not(windows))]
    let _ = std::process::Command::new("kill")
        .args(["-TERM", &pid.to_string()])
        .status();
}

fn health_answers(health_url: &str) -> bool {
    parse_health_url(health_url)
        .and_then(|endpoint| read_health(&endpoint))
        .is_ok()
}

fn wait_for_health_to_stop(health_url: &str) -> bool {
    let start = Instant::now();
    while start.elapsed() < STALE_STOP_TIMEOUT {
        if !health_answers(health_url) {
            return true;
        }
        thread::sleep(POLL_INTERVAL);
    }
    !health_answers(health_url)
}

fn apply_loading_error(window: &tauri::WebviewWindow, message: &str) {
    let script = format!(
        "(function(){{var msg={};var tries=0;function apply(){{var s=document.getElementById('spinner');var e=document.getElementById('error');if(!s||!e){{if(++tries<100)setTimeout(apply,50);return;}}s.style.display='none';e.style.display='block';e.textContent=msg;}}apply();}})();",
        serde_json::to_string(message).unwrap_or_else(|_| {
            "\"Server failed to start. Please restart the app.\"".to_string()
        })
    );
    let _ = window.eval(&script);
}

fn show_loading_error(handle: &tauri::AppHandle, message: &str) {
    if let Some(pending) = handle.try_state::<PendingBootError>() {
        if let Ok(mut guard) = pending.0.lock() {
            let ready = handle
                .try_state::<BootPageReady>()
                .is_some_and(|state| state.0.load(Ordering::SeqCst));
            if ready {
                if let Some(window) = handle.get_webview_window("main") {
                    apply_loading_error(&window, message);
                }
            } else {
                *guard = Some(message.to_string());
            }
            return;
        }
    }
    if let Some(window) = handle.get_webview_window("main") {
        apply_loading_error(&window, message);
    }
}

fn navigate_initial(handle: &tauri::AppHandle, base_url: &str) {
    let Some(nav) = handle.try_state::<BootNav>() else {
        return;
    };
    let Ok(mut state) = nav.0.lock() else {
        return;
    };
    if *state {
        return;
    }
    let Some(window) = handle.get_webview_window("main") else {
        return;
    };
    let view = take_launch_view(handle);
    let url = navigation_url(base_url, view.as_deref());
    if let Ok(parsed) = tauri::Url::parse(&url) {
        if window.navigate(parsed).is_ok() {
            *state = true;
        }
    }
}

fn launch_initial_sidecar(handle: tauri::AppHandle) {
    thread::spawn(move || {
        if let Some(meta) = read_daemon_metadata() {
            if local_metadata_is_ready(&meta) {
                let own_version = env!("CARGO_PKG_VERSION");
                let verified = meta.mode == SIDECAR_MODE
                    && !meta
                        .version
                        .as_deref()
                        .is_some_and(|version| versions_equal(version, own_version))
                    && verified_stale_sidecar(&meta, &handle);
                match decide_attach(meta.version.as_deref(), own_version, &meta.mode, verified) {
                    AttachDecision::Attach => {
                        match adopted_from_metadata(meta) {
                            Ok(server) => {
                                let base_url = server.base_url.clone();
                                // Boot-only race: a concurrent start/restart can
                                // reserve the lifecycle first, making adopt_external
                                // return "busy". The winning path owns webview
                                // navigation, so boot logs and does not navigate.
                                // Left as-is; latent, not a deadlock.
                                let adopted = handle.try_state::<Sidecar>().map(|sidecar| {
                                    let mut guard = sidecar.0.lock().unwrap();
                                    guard.adopt_external(server)
                                });
                                match adopted {
                                    Some(Ok(())) => {
                                        navigate_initial(&handle, &base_url);
                                    }
                                    Some(Err(err)) => {
                                        eprintln!("music-dl: not adopting running server: {err}");
                                    }
                                    None => {}
                                }
                            }
                            Err(err) => show_loading_error(&handle, &err),
                        }
                        return;
                    }
                    AttachDecision::ReplaceStale => {
                        eprintln!(
                            "music-dl: replacing stale tauri-sidecar version {} (shell {own_version}) pid {}",
                            meta.version.as_deref().unwrap_or("missing"),
                            meta.pid
                        );
                        signal_external_sidecar(meta.pid);
                        if !wait_for_health_to_stop(&meta.health_url) {
                            eprintln!(
                                "music-dl: stale sidecar pid {} still answering after stop; spawning bundled sidecar without SIGKILL",
                                meta.pid
                            );
                        }
                    }
                    AttachDecision::SpawnOwn => {
                        eprintln!(
                            "music-dl: leaving {} server version {} alone (verified={verified}); spawning bundled sidecar",
                            meta.mode,
                            meta.version.as_deref().unwrap_or("missing")
                        );
                    }
                }
            }
        }

        // Reserve the spawn slot atomically: a concurrent start/restart that
        // already owns the lifecycle wins and we back off instead of double-
        // spawning or killing its child.
        let Some(sidecar) = handle.try_state::<Sidecar>() else {
            return;
        };
        let reserved = {
            let mut guard = sidecar.0.lock().unwrap();
            guard.reserve_spawn(false)
        };
        let token = match reserved {
            Ok(token) => token,
            Err(err) => {
                eprintln!("music-dl: skipping initial sidecar spawn: {err}");
                return;
            }
        };

        let child = match spawn_sidecar(&handle) {
            Ok(child) => child,
            Err(err) => {
                sidecar.0.lock().unwrap().abandon_reservation(token);
                show_loading_error(&handle, &err);
                return;
            }
        };
        let pid = child.pid();

        let registered = {
            let mut guard = sidecar.0.lock().unwrap();
            guard.register_spawned_child(child)
        };
        if let Err(child) = registered {
            // Stop/restart cancelled the reservation before the child landed.
            let _ = kill_owned_sidecar(child);
            return;
        }

        match wait_for_ready_metadata(Some(pid)) {
            Ok(meta) => {
                let base_url = match metadata_base_url(&meta) {
                    Ok(base_url) => base_url,
                    Err(err) => {
                        let cancelled = sidecar.0.lock().unwrap().cancel_spawn(pid);
                        if let Some(child) = cancelled {
                            let _ = kill_owned_sidecar(child);
                        }
                        show_loading_error(&handle, &err);
                        return;
                    }
                };

                let committed = sidecar.0.lock().unwrap().commit_owned_ready(
                    pid,
                    meta.pid,
                    base_url.clone(),
                    meta.health_url,
                );
                match committed {
                    Ok(()) => {
                        navigate_initial(&handle, &base_url);
                    }
                    Err(err) => {
                        // A stop/restart cancelled the spawn; that path owns
                        // the outcome and already killed the child.
                        eprintln!("music-dl: initial sidecar spawn did not commit: {err}");
                    }
                }
            }
            Err(err) => {
                let cancelled = sidecar.0.lock().unwrap().cancel_spawn(pid);
                if let Some(child) = cancelled {
                    let _ = kill_owned_sidecar(child);
                    show_loading_error(&handle, &err);
                }
                // Otherwise the spawn was cancelled by stop/restart; no error.
            }
        }
    });
}

// ── Sidecar lifecycle commands ───────────────────────────────────────────────

#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
struct SidecarStatus {
    /// Backward-compatible readiness flag: health endpoint answered ready.
    ready: bool,
    /// Explicit lifecycle phase: stopped | spawning | owned_ready | adopted_external.
    phase: &'static str,
    /// Whether the health endpoint is answering ready right now.
    healthy: bool,
    /// Whether the desktop shell owns the server process.
    owned: bool,
}

fn sidecar_status_snapshot(state: &SidecarState) -> SidecarStatus {
    let healthy = state.health_url().map(health_url_is_ready).unwrap_or(false);
    SidecarStatus {
        ready: healthy,
        phase: state.phase_name(),
        healthy,
        owned: state.is_owned(),
    }
}

fn stop_sidecar_state(state: &mut SidecarState) -> Result<(), String> {
    match &state.phase {
        SidecarPhase::Stopped => Err("Sidecar is not running".into()),
        SidecarPhase::AdoptedExternal {
            owns_child: false, ..
        } => Err("Daemon is external".into()),
        _ => shutdown_owned_sidecar(state),
    }
}

pub(crate) fn spawn_owned_sidecar(
    app: &tauri::AppHandle,
    sidecar: &Mutex<SidecarState>,
    replace: bool,
) -> Result<(), String> {
    // Note: if the boot thread is concurrently adopting an external server,
    // this reserve wins the mutex first; boot's adopt_external then fails busy
    // and skips webview navigation, leaving navigation to this start path.
    let token = {
        let mut guard = sidecar.lock().unwrap();
        guard.reserve_spawn(replace)?
    };

    // Brief pause so a replaced server releases the port before we respawn.
    thread::sleep(Duration::from_millis(500));

    let child = match spawn_sidecar(app) {
        Ok(child) => child,
        Err(err) => {
            sidecar.lock().unwrap().abandon_reservation(token);
            return Err(err);
        }
    };
    let pid = child.pid();

    let registered = {
        let mut guard = sidecar.lock().unwrap();
        guard.register_spawned_child(child)
    };
    if let Err(child) = registered {
        let _ = kill_owned_sidecar(child);
        return Err("Sidecar start was cancelled".into());
    }

    let meta = match wait_for_ready_metadata(Some(pid)) {
        Ok(meta) => meta,
        Err(err) => {
            let cancelled = sidecar.lock().unwrap().cancel_spawn(pid);
            if let Some(child) = cancelled {
                let _ = kill_owned_sidecar(child);
            }
            return Err(err);
        }
    };

    let base_url = match metadata_base_url(&meta) {
        Ok(base_url) => base_url,
        Err(err) => {
            let cancelled = sidecar.lock().unwrap().cancel_spawn(pid);
            if let Some(child) = cancelled {
                let _ = kill_owned_sidecar(child);
            }
            return Err(err);
        }
    };

    let mut guard = sidecar.lock().unwrap();
    guard.commit_owned_ready(pid, meta.pid, base_url, meta.health_url)
}

#[tauri::command]
fn sidecar_status(sidecar: tauri::State<'_, Sidecar>) -> SidecarStatus {
    let guard = sidecar.0.lock().unwrap();
    sidecar_status_snapshot(&guard)
}

#[tauri::command]
fn stop_sidecar(sidecar: tauri::State<'_, Sidecar>) -> Result<(), String> {
    let mut guard = sidecar.0.lock().unwrap();
    stop_sidecar_state(&mut guard)
}

#[tauri::command]
fn start_sidecar(app: tauri::AppHandle, sidecar: tauri::State<'_, Sidecar>) -> Result<(), String> {
    spawn_owned_sidecar(&app, &sidecar.0, false)
}

#[tauri::command]
fn restart_sidecar(
    app: tauri::AppHandle,
    sidecar: tauri::State<'_, Sidecar>,
) -> Result<(), String> {
    spawn_owned_sidecar(&app, &sidecar.0, true)
}

// ── App entry ────────────────────────────────────────────────────────────────

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let mut builder = tauri::Builder::default();

    #[cfg(any(target_os = "macos", windows, target_os = "linux"))]
    {
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.set_focus();
            }
            handle_launch_urls(app, argv.iter().map(String::as_str));
        }));
    }

    builder
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_window_state::Builder::default().build())
        .invoke_handler(tauri::generate_handler![
            updater::get_updater_state,
            updater::get_update_report_details,
            updater::check_for_updates,
            updater::install_update,
            sidecar_status,
            stop_sidecar,
            start_sidecar,
            restart_sidecar,
            get_ui_secret,
        ])
        .setup(|app| {
            if let Ok(log_dir) = desktop_log_dir() {
                if let Err(error) = app.handle().plugin(desktop_log_builder(log_dir).build()) {
                    eprintln!("music-dl: desktop file log disabled: {error}");
                }
            }

            // Manage updater shared state
            app.manage(updater::UpdaterSharedState(Mutex::new(
                updater::UpdaterState::default(),
            )));
            app.manage(updater::StagedUpdate(Mutex::new(None)));

            app.manage(Sidecar(Mutex::new(SidecarState::default())));
            app.manage(LaunchTarget(Mutex::new(None)));
            app.manage(BootNav::default());
            app.manage(PendingBootError::default());
            app.manage(BootPageReady::default());
            app.manage(UiSecret(generate_ui_secret()));

            #[cfg(any(target_os = "linux", all(debug_assertions, windows)))]
            app.deep_link().register_all()?;

            if let Some(urls) = app.deep_link().get_current()? {
                for url in urls {
                    handle_launch_url(app.handle(), url.as_str());
                }
            }

            let deep_link_handle = app.handle().clone();
            app.deep_link().on_open_url(move |event| {
                for url in event.urls() {
                    handle_launch_url(&deep_link_handle, url.as_str());
                }
            });

            // Spawn the sidecar before building the window so Python boot
            // overlaps WebKit/window init (~0.3s). The window config has
            // create=false; navigate_initial picks whichever side is ready last.
            launch_initial_sidecar(app.handle().clone());

            if let Some(window_config) = app.config().app.windows.first() {
                tauri::WebviewWindowBuilder::from_config(app.handle(), window_config)?
                    .on_page_load(|window, payload| {
                        if payload.event() == tauri::webview::PageLoadEvent::Finished {
                            if let Some(ready) = window.try_state::<BootPageReady>() {
                                ready.0.store(true, Ordering::SeqCst);
                            }
                            let pending = window
                                .try_state::<PendingBootError>()
                                .and_then(|pending| pending.0.lock().ok().and_then(|mut guard| guard.take()));
                            if let Some(message) = pending {
                                apply_loading_error(&window, &message);
                            }
                        }
                    })
                    .build()?;
            }

            if let Some(base_url) = sidecar_base_url(app.handle()) {
                navigate_initial(app.handle(), &base_url);
            }

            // Spawn background update check (non-blocking, release only)
            updater::spawn_update_check(app.handle());

            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::Destroyed = event {
                // Kill sidecar when window is destroyed
                if let Some(state) = window.try_state::<Sidecar>() {
                    if let Ok(mut guard) = state.0.lock() {
                        let _ = shutdown_owned_sidecar(&mut guard);
                    }
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_health_url_extracts_dynamic_port() {
        let endpoint = parse_health_url("http://127.0.0.1:8766/api/server/health").unwrap();

        assert_eq!(endpoint.port, 8766);
        assert_eq!(endpoint.path, "/api/server/health");
    }

    #[test]
    fn parse_health_url_rejects_unsupported_hosts() {
        assert!(parse_health_url("http://localhost:8766/api/server/health").is_err());
        assert!(parse_health_url("https://127.0.0.1:8766/api/server/health").is_err());
        assert!(parse_health_url("http://127.0.0.1:8766/").is_err());
    }

    #[test]
    fn desktop_log_uses_rotated_file_in_config_logs_dir() {
        assert_eq!(LOG_DIR_NAME, "logs");
        assert_eq!(DESKTOP_LOG_FILE_NAME, "music-dl-desktop");
        assert_eq!(LOG_MAX_BYTES, 1024 * 1024);
        assert_eq!(LOG_KEEP_FILES, 3);
        let plugin = desktop_log_builder(PathBuf::from("/tmp/example-logs")).build::<tauri::Wry>();
        drop(plugin);
    }

    #[test]
    fn updater_logs_check_download_and_install_outcomes() {
        let updater_source = include_str!("updater.rs");
        assert!(updater_source.contains("updater: check failed"));
        assert!(updater_source.contains("updater: download failed"));
        assert!(updater_source.contains("updater: install failed"));
        assert!(!updater_source.contains("unsupported install context — {msg}"));
    }

    #[test]
    fn reusable_metadata_requires_music_dl_ready_health() {
        let meta = DaemonMetadata {
            app: APP_NAME.to_string(),
            status: READY_STATUS.to_string(),
            pid: 123,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: "http://127.0.0.1:8766/api/server/health".to_string(),
            mode: "browser".to_string(),
            version: None,
        };

        assert!(reusable_metadata(&meta, true));
        assert!(!reusable_metadata(&meta, false));
    }

    #[test]
    fn launch_view_extracts_hash_routes() {
        assert_eq!(
            launch_view_from_url("music-dl://open#search").as_deref(),
            Some("search")
        );
        assert_eq!(
            launch_view_from_url("music-dl://open#artist:AC%2FDC").as_deref(),
            Some("artist:AC%2FDC")
        );
    }

    #[test]
    fn launch_view_extracts_query_route() {
        assert_eq!(
            launch_view_from_url("music-dl://open?view=album:12345").as_deref(),
            Some("album:12345")
        );
    }

    #[test]
    fn launch_view_rejects_wrong_scheme() {
        assert_eq!(launch_view_from_url("https://evil.example/#search"), None);
    }

    #[test]
    fn launch_view_falls_back_to_home_for_bad_internal_route() {
        assert_eq!(
            launch_view_from_url("music-dl://open#artist:../../etc/passwd").as_deref(),
            Some("home")
        );
    }

    #[test]
    fn navigation_script_json_encodes_url() {
        let script = navigation_script_for_url("http://127.0.0.1:8765#artist:O'Hara");

        assert_eq!(
            script,
            "window.location.replace(\"http://127.0.0.1:8765#artist:O'Hara\")"
        );
    }

    #[test]
    fn reusable_local_metadata_accepts_browser_and_sidecar_modes() {
        let meta = DaemonMetadata {
            app: APP_NAME.to_string(),
            status: READY_STATUS.to_string(),
            pid: 123,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: "http://127.0.0.1:8766/api/server/health".to_string(),
            mode: SIDECAR_MODE.to_string(),
            version: None,
        };

        assert!(reusable_local_metadata(&meta, true));

        let browser_meta = DaemonMetadata {
            mode: BROWSER_MODE.to_string(),
            ..meta
        };
        assert!(reusable_local_metadata(&browser_meta, true));
    }

    fn sample_sidecar_metadata(pid: u32, mode: &str) -> DaemonMetadata {
        DaemonMetadata {
            app: APP_NAME.to_string(),
            status: READY_STATUS.to_string(),
            pid,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: "http://127.0.0.1:8766/api/server/health".to_string(),
            mode: mode.to_string(),
            version: None,
        }
    }

    #[test]
    fn sidecar_metadata_rejects_wrong_mode() {
        let meta = sample_sidecar_metadata(123, BROWSER_MODE);
        assert!(!sidecar_metadata_matches(&meta, 123));
    }

    #[cfg(not(windows))]
    #[test]
    fn sidecar_metadata_requires_matching_pid_on_unix() {
        let meta = sample_sidecar_metadata(123, SIDECAR_MODE);
        assert!(sidecar_metadata_matches(&meta, 123));
        assert!(!sidecar_metadata_matches(&meta, 456));
    }

    #[cfg(windows)]
    #[test]
    fn sidecar_metadata_accepts_pyinstaller_child_pid_on_windows() {
        let meta = sample_sidecar_metadata(123, SIDECAR_MODE);
        assert!(sidecar_metadata_matches(&meta, 456));
    }

    #[cfg(windows)]
    #[test]
    fn windows_sidecar_kill_targets_process_tree() {
        assert_eq!(
            windows_sidecar_kill_args(123),
            vec!["/PID", "123", "/T", "/F"]
        );
    }

    #[test]
    fn parse_process_parent_pairs_reads_numeric_ps_lines() {
        assert_eq!(
            parse_process_parent_pairs("  42     1\n  43    42\n"),
            vec![(42, 1), (43, 42)]
        );
    }

    #[test]
    fn parse_process_parent_pairs_ignores_malformed_ps_lines() {
        assert_eq!(
            parse_process_parent_pairs("42 1\ninvalid\n43 nope\n0 1\n44 1 extra\n"),
            vec![(42, 1)]
        );
    }

    #[test]
    fn owned_sidecar_descendants_are_recursive_and_deepest_first() {
        let descendants = owned_sidecar_descendants(
            &[(40, 10), (41, 40), (42, 40), (43, 41), (44, 43), (90, 1)],
            10,
        );

        assert_eq!(descendants, vec![44, 43, 41, 42, 40]);
    }

    #[test]
    fn updater_shutdown_uses_shared_owned_sidecar_cleanup() {
        let mut state = SidecarState::default();
        state
            .adopt_external(AdoptedServer {
                pid: 4242,
                base_url: "http://127.0.0.1:8766".to_string(),
                health_url: "http://127.0.0.1:8766/api/server/health".to_string(),
                owns_child: false,
            })
            .unwrap();

        shutdown_owned_sidecar(&mut state).unwrap();

        assert_eq!(state.phase_name(), "stopped");
        assert!(state.base_url().is_none());
        assert!(state.health_url().is_none());
        assert!(!state.is_owned());

        let updater_source = include_str!("updater.rs");
        assert!(updater_source.contains("shutdown_owned_sidecar(&mut guard)"));
        assert!(!updater_source.contains("child.kill()"));
    }

    #[test]
    fn adopted_tauri_sidecar_is_owned_but_browser_server_is_not() {
        let tauri = DaemonMetadata {
            app: APP_NAME.to_string(),
            status: READY_STATUS.to_string(),
            pid: 4242,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: "http://127.0.0.1:8766/api/server/health".to_string(),
            mode: SIDECAR_MODE.to_string(),
            version: Some("1.8.0".to_string()),
        };
        let server = adopted_from_metadata(tauri).unwrap();
        assert!(server.owns_child);
        assert_eq!(server.pid, 4242);
        let mut state = SidecarState::default();
        state.adopt_external(server).unwrap();
        assert_eq!(state.phase_name(), "adopted_external");
        assert!(state.is_owned());
        assert_eq!(state.base_url(), Some("http://127.0.0.1:8766"));

        let browser = DaemonMetadata {
            app: APP_NAME.to_string(),
            status: READY_STATUS.to_string(),
            pid: 4242,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: "http://127.0.0.1:8766/api/server/health".to_string(),
            mode: BROWSER_MODE.to_string(),
            version: Some("1.8.0".to_string()),
        };
        let server = adopted_from_metadata(browser).unwrap();
        assert!(!server.owns_child);
        assert_eq!(server.pid, 4242);
    }

    #[test]
    fn daemon_home_prefers_home() {
        let path = resolve_daemon_home(
            Some("C:\\primary".to_string()),
            Some("D:".to_string()),
            Some("\\fallback".to_string()),
        )
        .unwrap();

        assert_eq!(path, PathBuf::from("C:\\primary"));
    }

    #[test]
    fn daemon_home_uses_windows_parts_without_home() {
        let path = resolve_daemon_home(
            None,
            Some("C:".to_string()),
            Some("\\Users\\tester".to_string()),
        )
        .unwrap();

        assert_eq!(path, PathBuf::from("C:\\Users\\tester"));
    }

    #[test]
    fn same_version_attaches() {
        assert_eq!(
            decide_attach(Some("1.7.12"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::Attach
        );
    }

    #[test]
    fn older_sidecar_is_replaced_when_verified() {
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::ReplaceStale
        );
    }

    #[test]
    fn newer_sidecar_is_replaced_when_verified() {
        assert_eq!(
            decide_attach(Some("1.7.13"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::ReplaceStale
        );
    }

    #[test]
    fn missing_sidecar_version_is_replaced_when_verified() {
        assert_eq!(
            decide_attach(None, "1.7.12", SIDECAR_MODE, true),
            AttachDecision::ReplaceStale
        );
    }

    #[test]
    fn version_missing_only_in_daemon_json_is_still_verifiable() {
        assert!(recorded_versions_consistent(None, Some("1.7.11")));
        assert_eq!(
            decide_attach(None, "1.7.12", SIDECAR_MODE, true),
            AttachDecision::ReplaceStale
        );
    }

    #[test]
    fn version_missing_only_in_health_is_still_verifiable() {
        assert!(recorded_versions_consistent(Some("1.7.11"), None));
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::ReplaceStale
        );
    }

    #[test]
    fn version_missing_in_both_is_still_verifiable() {
        assert!(recorded_versions_consistent(None, None));
    }

    #[test]
    fn contradicting_recorded_versions_are_not_verifiable() {
        assert!(!recorded_versions_consistent(
            Some("1.7.11"),
            Some("1.7.10")
        ));
        assert!(recorded_versions_consistent(
            Some("v1.7.11"),
            Some("1.7.11")
        ));
    }

    #[test]
    fn browser_mode_with_stale_version_spawns_own() {
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", BROWSER_MODE, true),
            AttachDecision::SpawnOwn
        );
    }

    #[test]
    fn unverified_stale_sidecar_spawns_own() {
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", SIDECAR_MODE, false),
            AttachDecision::SpawnOwn
        );
    }

    #[test]
    fn leading_v_versions_are_equal() {
        assert_eq!(
            decide_attach(Some("v1.7.12"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::Attach
        );
        assert_eq!(
            decide_attach(Some("1.7.12"), "v1.7.12", SIDECAR_MODE, false),
            AttachDecision::Attach
        );
    }

    #[test]
    fn mismatched_daemon_json_version_never_attaches() {
        // A stale daemon.json version must never be adopted: a verified
        // tauri-sidecar is SIGTERMed and respawned, anything else is left alone
        // and the bundled sidecar starts on its own.
        assert_ne!(
            decide_attach(Some("1.7.11"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::Attach
        );
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::ReplaceStale
        );
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", SIDECAR_MODE, false),
            AttachDecision::SpawnOwn
        );
        assert_eq!(
            decide_attach(Some("1.7.11"), "1.7.12", BROWSER_MODE, true),
            AttachDecision::SpawnOwn
        );
    }

    #[test]
    fn versions_are_compared_after_trimming_whitespace() {
        assert!(versions_equal("  v1.7.12\n", "1.7.12"));
        assert!(versions_equal("1.7.12 ", "\tv1.7.12 "));
        assert!(!versions_equal("1.7.12", "1.7.13"));
        assert_eq!(
            decide_attach(Some(" v1.7.12 "), "1.7.12", SIDECAR_MODE, true),
            AttachDecision::Attach
        );
    }

    #[test]
    fn bundle_server_command_accepts_macos_resource_bundle_path() {
        let own_dir = "/Applications/music-dl.app/Contents/Resources/binaries/music-dl-server";
        assert!(is_own_bundle_server_command(
            "/Applications/music-dl.app/Contents/Resources/binaries/music-dl-server/music-dl-server",
            own_dir
        ));
        assert!(is_own_bundle_server_command(
            "  /Applications/music-dl.app/Contents/Resources/binaries/music-dl-server/music-dl-server --port 9000\n",
            own_dir
        ));
    }

    #[test]
    fn bundle_server_command_rejects_lookalikes() {
        let own_dir = "/Applications/music-dl.app/Contents/Resources/binaries/music-dl-server";
        assert!(!is_own_bundle_server_command(
            "/tmp/evil/music-dl-server",
            own_dir
        ));
        assert!(!is_own_bundle_server_command(
            "/Applications/music-dl.app/Contents/Resources/binaries/music-dl-server/music-dl-server-old",
            own_dir
        ));
        assert!(!is_own_bundle_server_command(
            "music-dl-server-old",
            own_dir
        ));
    }

    // ── Sidecar lifecycle state machine ──────────────────────────────────────

    fn adopted_server(port: u16, owns_child: bool) -> AdoptedServer {
        AdoptedServer {
            pid: 4242,
            base_url: format!("http://127.0.0.1:{port}"),
            health_url: format!("http://127.0.0.1:{port}/api/server/health"),
            owns_child,
        }
    }

    /// Port 1 on loopback is closed, so health probes fail fast.
    fn closed_health_url() -> String {
        "http://127.0.0.1:1/api/server/health".to_string()
    }

    fn fake_ready_health_server() -> (u16, thread::JoinHandle<()>) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 512];
                let _ = stream.read(&mut buf);
                let body = r#"{"app":"music-dl","status":"ready"}"#;
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(response.as_bytes());
            }
        });
        (port, handle)
    }

    #[test]
    fn legal_transitions_stopped_to_spawning_and_adopted() {
        let mut state = SidecarState::default();
        assert_eq!(state.phase_name(), "stopped");

        state.reserve_spawn(false).unwrap();
        assert_eq!(state.phase_name(), "spawning");
        assert!(state.is_owned());
        assert!(state.base_url().is_none());

        stop_sidecar_state(&mut state).unwrap();
        assert_eq!(state.phase_name(), "stopped");

        state
            .adopt_external(AdoptedServer {
                pid: 4242,
                base_url: "http://127.0.0.1:8766".to_string(),
                health_url: closed_health_url(),
                owns_child: false,
            })
            .unwrap();
        assert_eq!(state.phase_name(), "adopted_external");
        assert_eq!(state.base_url(), Some("http://127.0.0.1:8766"));
        assert!(!state.is_owned());

        // Restart-style reserve from Stopped is legal.
        let mut stopped = SidecarState::default();
        stopped.reserve_spawn(true).unwrap();
        assert_eq!(stopped.phase_name(), "spawning");
    }

    #[test]
    fn illegal_transitions_are_rejected() {
        let mut state = SidecarState::default();

        // No spawn can be committed without a registered child.
        assert_eq!(
            state
                .commit_owned_ready(7, 7, "http://127.0.0.1:1".to_string(), closed_health_url())
                .unwrap_err(),
            "Sidecar start was cancelled"
        );
        assert!(state.cancel_spawn(7).is_none());

        // Adopting a server while a spawn is in flight is rejected.
        state.reserve_spawn(false).unwrap();
        assert_eq!(
            state.adopt_external(adopted_server(1, false)).unwrap_err(),
            "Sidecar lifecycle is busy"
        );
        assert_eq!(state.phase_name(), "spawning");

        // A second start/restart while spawning is rejected, not a kill.
        assert_eq!(
            state.reserve_spawn(false).unwrap_err(),
            "Sidecar is already starting"
        );
        assert_eq!(
            state.reserve_spawn(true).unwrap_err(),
            "Sidecar is already starting"
        );
        assert_eq!(state.phase_name(), "spawning");

        // A reservation with no registered child cannot be committed.
        assert_eq!(
            state
                .commit_owned_ready(7, 7, "http://127.0.0.1:1".to_string(), closed_health_url())
                .unwrap_err(),
            "Sidecar start was cancelled"
        );

        // Adopting over an already-adopted server is rejected.
        let mut adopted = SidecarState::default();
        adopted.adopt_external(adopted_server(1, false)).unwrap();
        assert_eq!(
            adopted
                .adopt_external(adopted_server(1, false))
                .unwrap_err(),
            "Sidecar lifecycle is busy"
        );

        // An external browser server cannot be restarted from the shell.
        assert_eq!(
            adopted.reserve_spawn(true).unwrap_err(),
            "Daemon is external"
        );
        assert_eq!(adopted.phase_name(), "adopted_external");

        // Once it stops answering, Start launches the bundled sidecar.
        adopted.reserve_spawn(false).unwrap();
        assert_eq!(adopted.phase_name(), "spawning");
    }

    #[test]
    fn boot_spawn_vs_start_race_losing_path_errors_cleanly() {
        let mut state = SidecarState::default();
        // Boot thread wins the reservation.
        state.reserve_spawn(false).unwrap();

        // start_sidecar and restart_sidecar now lose with a clear error.
        assert_eq!(
            state.reserve_spawn(false).unwrap_err(),
            "Sidecar is already starting"
        );
        assert_eq!(
            state.reserve_spawn(true).unwrap_err(),
            "Sidecar is already starting"
        );

        // The boot reservation is intact and can still be committed.
        assert!(state
            .commit_owned_ready(7, 7, "http://127.0.0.1:1".to_string(), closed_health_url())
            .is_err());
        assert_eq!(state.phase_name(), "spawning");
    }

    #[test]
    fn stop_during_boot_spawn_cancels_commit_without_dropping_the_child() {
        let mut state = SidecarState::default();
        state.reserve_spawn(false).unwrap();

        // Stop during Spawning transitions to Stopped.
        stop_sidecar_state(&mut state).unwrap();
        assert_eq!(state.phase_name(), "stopped");

        // The boot thread's late commit is rejected rather than overwriting.
        assert_eq!(
            state
                .commit_owned_ready(7, 7, "http://127.0.0.1:1".to_string(), closed_health_url())
                .unwrap_err(),
            "Sidecar start was cancelled"
        );
        assert_eq!(state.phase_name(), "stopped");
        assert!(state.cancel_spawn(7).is_none());
    }

    #[test]
    fn stop_from_each_phase() {
        // Stopped.
        let mut state = SidecarState::default();
        assert_eq!(
            stop_sidecar_state(&mut state).unwrap_err(),
            "Sidecar is not running"
        );
        assert_eq!(state.phase_name(), "stopped");

        // Spawning.
        state.reserve_spawn(false).unwrap();
        stop_sidecar_state(&mut state).unwrap();
        assert_eq!(state.phase_name(), "stopped");

        // AdoptedExternal, browser server (not owned): refused.
        state.adopt_external(adopted_server(1, false)).unwrap();
        assert_eq!(
            stop_sidecar_state(&mut state).unwrap_err(),
            "Daemon is external"
        );
        assert_eq!(state.phase_name(), "adopted_external");

        // AdoptedExternal, owned tauri sidecar: kills the adopted pid.
        #[cfg(not(windows))]
        {
            let mut sleeper = std::process::Command::new("sleep")
                .arg("30")
                .spawn()
                .unwrap();
            let mut state = SidecarState::default();
            state
                .adopt_external(AdoptedServer {
                    pid: sleeper.id(),
                    base_url: "http://127.0.0.1:1".to_string(),
                    health_url: closed_health_url(),
                    owns_child: true,
                })
                .unwrap();

            stop_sidecar_state(&mut state).unwrap();
            assert_eq!(state.phase_name(), "stopped");

            let deadline = Instant::now() + Duration::from_secs(5);
            loop {
                if sleeper.try_wait().unwrap().is_some() {
                    break;
                }
                if Instant::now() > deadline {
                    let _ = sleeper.kill();
                    panic!("adopted pid was not terminated by stop");
                }
                thread::sleep(Duration::from_millis(50));
            }
        }
    }

    #[test]
    fn status_distinguishes_stopped_spawning_and_unhealthy() {
        let state = SidecarState::default();
        assert_eq!(
            sidecar_status_snapshot(&state),
            SidecarStatus {
                ready: false,
                phase: "stopped",
                healthy: false,
                owned: false,
            }
        );

        let mut state = SidecarState::default();
        state.reserve_spawn(false).unwrap();
        assert_eq!(
            sidecar_status_snapshot(&state),
            SidecarStatus {
                ready: false,
                phase: "spawning",
                healthy: false,
                owned: true,
            }
        );

        // Adopted server whose health endpoint is down: phase and health differ.
        let mut state = SidecarState::default();
        state.adopt_external(adopted_server(1, false)).unwrap();
        assert_eq!(
            sidecar_status_snapshot(&state),
            SidecarStatus {
                ready: false,
                phase: "adopted_external",
                healthy: false,
                owned: false,
            }
        );
    }

    #[test]
    fn stale_spawn_abandon_does_not_clear_newer_reservation() {
        let mut state = SidecarState::default();
        let token_a = state.reserve_spawn(false).unwrap();
        stop_sidecar_state(&mut state).unwrap();
        let token_b = state.reserve_spawn(false).unwrap();
        assert_ne!(token_a, token_b);

        // A's late spawn failure must not abandon B's reservation.
        state.abandon_reservation(token_a);
        assert_eq!(state.phase_name(), "spawning");
        assert!(matches!(
            state.phase,
            SidecarPhase::Spawning { token, child: None, orphaned_pid: None }
                if token == token_b
        ));

        state.abandon_reservation(token_b);
        assert_eq!(state.phase_name(), "stopped");
    }

    // A pid that cannot exist on any supported platform, so the kill fails.
    const UNREACHABLE_PID: u32 = 2_000_000_000;

    #[test]
    fn failed_kill_keeps_owned_ready_phase_and_propagates_error() {
        let mut state = SidecarState::default();
        state.phase = SidecarPhase::OwnedReady {
            child: None,
            pid: UNREACHABLE_PID,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: closed_health_url(),
        };

        let err = stop_sidecar_state(&mut state).unwrap_err();
        assert!(!err.is_empty());
        assert_eq!(state.phase_name(), "owned_ready");
        assert_eq!(state.base_url(), Some("http://127.0.0.1:8766"));
        assert!(state.is_owned());
    }

    #[test]
    fn failed_kill_keeps_spawning_phase_and_pid() {
        let mut state = SidecarState::default();
        state.phase = SidecarPhase::Spawning {
            token: 1,
            child: None,
            orphaned_pid: Some(UNREACHABLE_PID),
        };

        let err = stop_sidecar_state(&mut state).unwrap_err();
        assert!(!err.is_empty());
        assert_eq!(state.phase_name(), "spawning");
        assert!(matches!(
            state.phase,
            SidecarPhase::Spawning { token: 1, child: None, orphaned_pid: Some(pid) }
                if pid == UNREACHABLE_PID
        ));
    }

    #[test]
    fn reserve_spawn_propagates_failed_shutdown() {
        let mut state = SidecarState::default();
        state.phase = SidecarPhase::OwnedReady {
            child: None,
            pid: UNREACHABLE_PID,
            base_url: "http://127.0.0.1:8766".to_string(),
            health_url: closed_health_url(),
        };

        let err = state.reserve_spawn(false).unwrap_err();
        assert!(!err.is_empty());
        assert_eq!(state.phase_name(), "owned_ready");
        assert_eq!(state.base_url(), Some("http://127.0.0.1:8766"));
    }

    #[cfg(not(windows))]
    #[test]
    fn retry_stop_kills_owned_pid_without_child_handle() {
        let mut sleeper = std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .unwrap();
        let mut state = SidecarState::default();
        state.phase = SidecarPhase::OwnedReady {
            child: None,
            pid: sleeper.id(),
            base_url: "http://127.0.0.1:1".to_string(),
            health_url: closed_health_url(),
        };

        stop_sidecar_state(&mut state).unwrap();
        assert_eq!(state.phase_name(), "stopped");

        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            if sleeper.try_wait().unwrap().is_some() {
                break;
            }
            if Instant::now() > deadline {
                let _ = sleeper.kill();
                panic!("retry stop did not terminate the owned pid");
            }
            thread::sleep(Duration::from_millis(50));
        }
    }

    #[test]
    fn status_reports_ready_when_health_answers() {
        let (port, handle) = fake_ready_health_server();
        let mut state = SidecarState::default();
        state.adopt_external(adopted_server(port, false)).unwrap();

        assert_eq!(
            sidecar_status_snapshot(&state),
            SidecarStatus {
                ready: true,
                phase: "adopted_external",
                healthy: true,
                owned: false,
            }
        );
        handle.join().unwrap();
    }
}
