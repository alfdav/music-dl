use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime};

use log::info;
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager, State};

use crate::{shutdown_owned_sidecar, spawn_owned_sidecar, Sidecar};


#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum UpdatePhase {
    Idle,
    Checking,
    UpToDate,
    UpdateAvailable,
    Downloading,
    ReadyToInstall,
    Installing,
    Error,
    UnsupportedInstallContext,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct UpdateCheck {
    pub id: String,
    pub ok: bool,
    pub message: String,
    pub hint: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UpdaterState {
    pub phase: UpdatePhase,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub progress_pct: Option<u8>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub release_date: Option<String>,
    #[serde(default)]
    pub downloaded_bytes: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_checked_at: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub checks: Option<Vec<UpdateCheck>>,
}

impl Default for UpdaterState {
    fn default() -> Self {
        Self {
            phase: UpdatePhase::Idle,
            version: None,
            error: None,
            progress_pct: None,
            notes: None,
            release_date: None,
            downloaded_bytes: 0,
            total_bytes: None,
            last_checked_at: None,
            checks: None,
        }
    }
}

/// True when a byte-counter state emit is due: the first chunk, or 250 ms
/// since the last byte emit.
pub fn emit_bytes_due(last_emit: Option<Instant>, now: Instant) -> bool {
    last_emit.map_or(true, |last| {
        now.saturating_duration_since(last) >= Duration::from_millis(250)
    })
}

fn now_unix_secs() -> i64 {
    SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorClue {
    DamagedDownload,
    NoSpace,
    PermissionDenied,
    Network,
}

pub fn error_clue(raw_error: &str) -> Option<ErrorClue> {
    let lower = raw_error.to_lowercase();
    if lower.contains("signature verification failed") {
        Some(ErrorClue::DamagedDownload)
    } else if lower.contains("no space left on device") {
        Some(ErrorClue::NoSpace)
    } else if lower.contains("permission denied") {
        Some(ErrorClue::PermissionDenied)
    } else if lower.contains("dns error")
        || lower.contains("failed to lookup address")
        || lower.contains("error sending request")
    {
        Some(ErrorClue::Network)
    } else {
        None
    }
}

pub struct UpdateCheckContext {
    pub location_ok: Option<bool>,
    pub free_bytes: Option<u64>,
    pub needed_bytes: Option<u64>,
    pub writable_ok: Option<bool>,
    pub raw_error: String,
}

pub fn format_bytes(n: u64) -> String {
    const MIB: u64 = 1024 * 1024;
    const GIB: u64 = 1024 * MIB;
    fn one_decimal(value: f64, unit: &str) -> String {
        let s = format!("{value:.1}");
        let s = s.strip_suffix(".0").unwrap_or(&s);
        format!("{s} {unit}")
    }
    if n == 0 {
        "0 KB".to_string()
    } else if n.div_ceil(1024) < 1024 {
        format!("{} KB", n.div_ceil(1024))
    } else if n < GIB {
        one_decimal(n as f64 / MIB as f64, "MB")
    } else {
        one_decimal(n as f64 / GIB as f64, "GB")
    }
}

pub fn free_disk_space(path: &std::path::Path) -> Option<u64> {
    fs4::available_space(path).ok()
}

pub fn dir_is_writable(path: &std::path::Path) -> bool {
    let probe = path.join(format!(".music-dl-write-test-{}", std::process::id()));
    match std::fs::OpenOptions::new().write(true).create_new(true).open(&probe) {
        Ok(_) => {
            let _ = std::fs::remove_file(&probe);
            true
        }
        // A stale probe from a prior crash already proves the folder accepts new files.
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => true,
        Err(_) => false,
    }
}

/// Folder the update is written to: the folder that holds the `.app` bundle
/// on macOS, the folder that holds the AppImage on Linux, else the exe's folder.
fn install_target_dir_for(
    exe: &std::path::Path,
    appimage: Option<&std::ffi::OsStr>,
    os: &str,
) -> Option<std::path::PathBuf> {
    if os == "macos" {
        if let Some(bundle) = exe
            .ancestors()
            .find(|a| a.extension().is_some_and(|e| e.eq_ignore_ascii_case("app")))
        {
            return bundle.parent().map(|p| p.to_path_buf());
        }
        return exe.parent().map(|p| p.to_path_buf());
    }
    if os == "linux" {
        if let Some(img) = appimage.filter(|p| !p.is_empty()) {
            if let Some(parent) = std::path::Path::new(img).parent() {
                return Some(parent.to_path_buf());
            }
        }
    }
    exe.parent().map(|p| p.to_path_buf())
}

fn install_target_dir(exe: &std::path::Path) -> Option<std::path::PathBuf> {
    let appimage = std::env::var_os("APPIMAGE");
    install_target_dir_for(exe, appimage.as_deref(), std::env::consts::OS)
}

fn disk_space_hint(free: u64, needed: u64) -> String {
    format!(
        "{} free — the update needs about {}. Free up space, then try again.",
        format_bytes(free),
        format_bytes(needed)
    )
}

pub fn location_check(ok: bool) -> UpdateCheck {
    UpdateCheck {
        id: "location".to_string(),
        ok,
        message: if ok {
            "App is in the Applications folder".to_string()
        } else {
            "Move the app to your Applications folder, then try again.".to_string()
        },
        hint: None,
    }
}

pub fn run_update_checks(ctx: &UpdateCheckContext) -> Vec<UpdateCheck> {
    let mut checks = Vec::new();
    if let Some(ok) = ctx.location_ok {
        checks.push(location_check(ok));
    }
    if let (Some(free), Some(needed)) = (ctx.free_bytes, ctx.needed_bytes) {
        let free_s = format_bytes(free);
        let ok = free >= needed;
        checks.push(UpdateCheck {
            id: "disk_space".to_string(),
            ok,
            message: if ok {
                format!("Enough free space ({free_s} free)")
            } else {
                "Not enough free space".to_string()
            },
            hint: if ok { None } else { Some(disk_space_hint(free, needed)) },
        });
    }
    if let Some(ok) = ctx.writable_ok {
        checks.push(UpdateCheck {
            id: "writable".to_string(),
            ok,
            message: if ok {
                "App folder can be updated".to_string()
            } else {
                "The app folder can't be updated".to_string()
            },
            hint: if ok {
                None
            } else {
                Some("Check its permissions or move the app to Applications.".to_string())
            },
        });
    }
    if let Some(clue) = error_clue(&ctx.raw_error) {
        let (message, hint) = match clue {
            ErrorClue::DamagedDownload => (
                "The download looked damaged",
                Some("Download it again to get a fresh copy.".to_string()),
            ),
            ErrorClue::NoSpace => (
                "Not enough free space",
                match (ctx.free_bytes, ctx.needed_bytes) {
                    (Some(free), Some(needed)) => Some(disk_space_hint(free, needed)),
                    _ => None,
                },
            ),
            ErrorClue::PermissionDenied => (
                "The app folder can't be updated",
                Some("Check its permissions or move the app to Applications.".to_string()),
            ),
            ErrorClue::Network => (
                "Couldn't reach the update server",
                Some("Check your connection, then try again.".to_string()),
            ),
        };
        checks.push(UpdateCheck {
            id: "error_clue".to_string(),
            ok: false,
            message: message.to_string(),
            hint,
        });
    }
    checks
}

/// Build the plain-English checks for a failed update. Probes the folder the
/// update will be written to, not the executable's own folder.
fn build_checks(
    raw_error: &str,
    staged_len: Option<usize>,
    expected_bytes: Option<u64>,
) -> Vec<UpdateCheck> {
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| install_target_dir(&p));
    #[cfg(target_os = "macos")]
    let location_ok = Some(check_install_context().is_ok());
    #[cfg(not(target_os = "macos"))]
    let location_ok = None;
    let needed_bytes = staged_len
        .or(expected_bytes.map(|n| n as usize))
        .map(|n| (n as u64) * 2);
    let ctx = UpdateCheckContext {
        location_ok,
        free_bytes: exe_dir.as_deref().and_then(free_disk_space),
        needed_bytes,
        writable_ok: exe_dir.as_deref().map(dir_is_writable),
        raw_error: raw_error.to_string(),
    };
    run_update_checks(&ctx)
}

/// Managed wrapper for shared updater state.
pub struct UpdaterSharedState(pub Mutex<UpdaterState>);

/// Managed wrapper for a staged update ready to install (update handle + downloaded bytes).
pub struct StagedUpdate(pub Mutex<Option<(tauri_plugin_updater::Update, Vec<u8>)>>);


fn set_state(app: &AppHandle, shared: &UpdaterSharedState, new: UpdaterState) {
    info!(
        "updater: {:?} -> {:?}",
        shared.0.lock().unwrap().phase,
        new.phase
    );
    *shared.0.lock().unwrap() = new.clone();
    let _ = app.emit("updater-state-changed", new);
}

/// True when `canonical` sits inside /Applications or $HOME/Applications.
/// Component-wise: a plain substring match would also accept paths like
/// /System/Applications or any directory merely named "Applications".
#[cfg(target_os = "macos")]
fn is_supported_install_path(canonical: &std::path::Path, home: Option<std::ffi::OsString>) -> bool {
    let in_root_applications = canonical.starts_with("/Applications");
    let in_home_applications = home
        .map(|h| canonical.starts_with(std::path::Path::new(&h).join("Applications")))
        .unwrap_or(false);
    in_root_applications || in_home_applications
}

/// On macOS, only allow updates when the app bundle lives in /Applications or
/// ~/Applications.  Reject DMG mounts (/Volumes/) and translocated paths.
/// On non-macOS platforms this always returns Ok(()).
fn check_install_context() -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        let exe = std::env::current_exe().map_err(|e| format!("cannot resolve exe path: {e}"))?;
        let canonical = exe.canonicalize().unwrap_or_else(|_| exe.clone());
        let path_str = canonical.to_string_lossy();

        // Reject DMG mounts
        if path_str.starts_with("/Volumes/") {
            return Err(
                "Running from a DMG mount. Please move the app to /Applications first.".into(),
            );
        }

        // Detect macOS app translocation (random path under /private/var/folders)
        if path_str.contains("/AppTranslocation/") {
            return Err(
                "App is translocated by macOS Gatekeeper. Move it to /Applications and relaunch."
                    .into(),
            );
        }

        if !is_supported_install_path(&canonical, std::env::var_os("HOME")) {
            return Err(format!(
                "App is not in /Applications (path: {}). Move it there to enable updates.",
                path_str
            ));
        }
    }
    Ok(())
}


#[tauri::command]
pub async fn get_updater_state(
    state: State<'_, UpdaterSharedState>,
) -> Result<UpdaterState, String> {
    Ok(state.0.lock().unwrap().clone())
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct UpdateReportDetails {
    pub platform: String,
    pub error: Option<String>,
    pub logs: Option<String>,
}

fn update_platform() -> String {
    let os = match std::env::consts::OS {
        "macos" => "macOS",
        "windows" => "Windows",
        "linux" => "Linux",
        other => other,
    };
    let arch = match std::env::consts::ARCH {
        "aarch64" => "arm64",
        "x86_64" => "x86_64",
        other => other,
    };
    format!("{os} ({arch})")
}

fn home_dir_string() -> Option<String> {
    #[cfg(windows)]
    let var = "USERPROFILE";
    #[cfg(not(windows))]
    let var = "HOME";
    std::env::var(var).ok().filter(|h| !h.is_empty())
}

/// Last `max_lines` lines of `text`, capped to the last `max_chars` chars.
pub fn tail_lines(text: &str, max_lines: usize, max_chars: usize) -> String {
    let lines: Vec<&str> = text.lines().collect();
    let start = lines.len().saturating_sub(max_lines);
    let joined = lines[start..].join("\n");
    let count = joined.chars().count();
    if count <= max_chars {
        joined
    } else {
        joined.chars().skip(count - max_chars).collect()
    }
}

const REDACTED: &str = "[REDACTED]";
const SENSITIVE_KEYS: [&str; 10] = [
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "api-key",
    "apikey",
    "access_token",
    "refresh_token",
    "authorization",
];

fn is_word_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn starts_with_ignore_ascii_case(s: &str, at: usize, pat: &str) -> bool {
    let b = s.as_bytes();
    b.len() >= at + pat.len() && b[at..at + pat.len()].eq_ignore_ascii_case(pat.as_bytes())
}

/// `(?i)\bBearer\s+[A-Za-z0-9._\-~+/=]+` -> `Bearer [REDACTED]`
fn redact_bearer(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = String::with_capacity(s.len());
    let (mut i, mut last) = (0, 0);
    while i < b.len() {
        if starts_with_ignore_ascii_case(s, i, "bearer")
            && (i == 0 || !is_word_char(b[i - 1]))
            && b.get(i + 6).is_some_and(|c| c.is_ascii_whitespace())
        {
            let mut j = i + 6;
            while j < b.len() && b[j].is_ascii_whitespace() {
                j += 1;
            }
            let tok_start = j;
            while j < b.len() && is_bearer_token_char(b[j]) {
                j += 1;
            }
            if j > tok_start {
                out.push_str(&s[last..i]);
                out.push_str("Bearer [REDACTED]");
                last = j;
                i = j;
                continue;
            }
        }
        i += 1;
    }
    out.push_str(&s[last..]);
    out
}

fn is_bearer_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'~' | b'+' | b'/' | b'=')
}

fn is_url_terminator(b: u8) -> bool {
    b.is_ascii_whitespace() || b == b'"' || b == b'\''
}

/// URL redaction: userinfo `scheme://user:pass@` -> `scheme://[REDACTED]@`,
/// query `?…` -> `?[REDACTED]`, fragment `#…` -> `#[REDACTED]`.
fn redact_url_queries(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = String::with_capacity(s.len());
    let (mut i, mut last) = (0, 0);
    while i < b.len() {
        let scheme_len = if b[i..].starts_with(b"https://") {
            8
        } else if b[i..].starts_with(b"http://") {
            7
        } else {
            i += 1;
            continue;
        };
        let start = i + scheme_len;
        let mut end = start;
        while end < b.len() && !is_url_terminator(b[end]) {
            end += 1;
        }
        // Authority runs from after the scheme to the first '/', '?' or '#'.
        let mut auth_end = start;
        while auth_end < end && !matches!(b[auth_end], b'/' | b'?' | b'#') {
            auth_end += 1;
        }
        let userinfo = (start..auth_end).rev().find(|&k| b[k] == b'@');
        let rest_start = match userinfo {
            Some(at) => {
                out.push_str(&s[last..start]);
                out.push_str(REDACTED);
                last = at;
                at
            }
            None => start,
        };
        // The first '?' or '#' masks everything after it in the URL.
        if let Some(pos) = (rest_start..end).find(|&k| b[k] == b'?' || b[k] == b'#') {
            out.push_str(&s[last..=pos]);
            out.push_str(REDACTED);
            last = end;
            i = end;
            continue;
        }
        i = if userinfo.is_some() { end } else { i + 1 };
    }
    out.push_str(&s[last..]);
    out
}

/// `(?i)\b(token|secret|password|passwd|api[_-]?key|access_token|refresh_token|authorization)\s*[:=]\s*\S+`
/// -> `$1=[REDACTED]`. The `authorization` key masks its whole value (rest of line); other keys
/// mask one token, and a `Bearer` value is left alone since `redact_bearer` owns it.
fn redact_key_values(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = String::with_capacity(s.len());
    let (mut i, mut last) = (0, 0);
    while i < b.len() {
        if i == 0 || !is_word_char(b[i - 1]) {
            if let Some(key) = SENSITIVE_KEYS
                .iter()
                .find(|k| starts_with_ignore_ascii_case(s, i, k))
            {
                let mut j = i + key.len();
                // Only spaces/tabs between the key and its separator; the one newline
                // crossed after the separator is handled below.
                while j < b.len() && (b[j] == b' ' || b[j] == b'\t') {
                    j += 1;
                }
                if j < b.len() && (b[j] == b':' || b[j] == b'=') {
                    j += 1;
                    while j < b.len() && (b[j] == b' ' || b[j] == b'\t') {
                        j += 1;
                    }
                    // A value on the next line still belongs to the key: cross one line break
                    // (CRLF counts as one) plus spaces/tabs. Form feed is not crossed.
                    if j < b.len() && (b[j] == b'\r' || b[j] == b'\n') {
                        if b[j] == b'\r' && b.get(j + 1) == Some(&b'\n') {
                            j += 2;
                        } else {
                            j += 1;
                        }
                        while j < b.len() && (b[j] == b' ' || b[j] == b'\t') {
                            j += 1;
                        }
                    }
                    let val_start = j;
                    if key.eq_ignore_ascii_case("authorization") {
                        // Authorization carries a scheme plus credential: mask the rest of the
                        // line. An already-redacted `Bearer [REDACTED]` from `redact_bearer` is
                        // kept, but anything after it on the line is dropped.
                        let bearer_redacted = "Bearer [REDACTED]";
                        if starts_with_ignore_ascii_case(s, val_start, bearer_redacted) {
                            let keep_end = val_start + bearer_redacted.len();
                            j = keep_end;
                            // Drop trailing tokens on the line until one rules 3-5 own (URL,
                            // long run, sensitive key=value), which are then redacted in place.
                            loop {
                                while j < b.len() && (b[j] == b' ' || b[j] == b'\t') {
                                    j += 1;
                                }
                                // Any whitespace ends the line for this loop (CR, form feed);
                                // the token scan below also stops on whitespace, so without
                                // this the loop could spin on an empty token.
                                if j >= b.len() || b[j].is_ascii_whitespace() {
                                    break;
                                }
                                let tok_start = j;
                                while j < b.len() && !b[j].is_ascii_whitespace() {
                                    j += 1;
                                }
                                if is_owned_by_later_rules(&s[tok_start..j]) {
                                    j = tok_start;
                                    break;
                                }
                            }
                            if j > keep_end {
                                out.push_str(&s[last..keep_end]);
                                last = j;
                                i = j;
                                continue;
                            }
                        } else {
                            while j < b.len() && b[j] != b'\n' {
                                j += 1;
                            }
                            if j > val_start {
                                out.push_str(&s[last..i]);
                                out.push_str(&s[i..i + key.len()]);
                                out.push_str("=[REDACTED]");
                                last = j;
                                i = j;
                                continue;
                            }
                        }
                    } else {
                        while j < b.len() && !b[j].is_ascii_whitespace() {
                            j += 1;
                        }
                        // A `Bearer` value is left alone: `redact_bearer` owns it.
                        if j > val_start && !s[val_start..j].eq_ignore_ascii_case("bearer") {
                            out.push_str(&s[last..i]);
                            out.push_str(&s[i..i + key.len()]);
                            out.push_str("=[REDACTED]");
                            last = j;
                            i = j;
                            continue;
                        }
                    }
                }
            }
        }
        i += 1;
    }
    out.push_str(&s[last..]);
    out
}

/// True when a whitespace-delimited token is redacted by URL-query, key=value, or long-run rules.
fn is_owned_by_later_rules(tok: &str) -> bool {
    if tok.starts_with("http://") || tok.starts_with("https://") {
        return true;
    }
    if tok.len() >= 32 && tok.bytes().all(is_long_run_char) {
        return true;
    }
    match tok.find(['=', ':']) {
        Some(pos) => SENSITIVE_KEYS
            .iter()
            .any(|k| k.eq_ignore_ascii_case(&tok[..pos])),
        None => false,
    }
}

/// `[A-Za-z0-9+/=_-]{32,}` -> `[REDACTED]`
fn redact_long_runs(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < b.len() {
        if is_long_run_char(b[i]) {
            let start = i;
            while i < b.len() && is_long_run_char(b[i]) {
                i += 1;
            }
            if i - start >= 32 {
                out.push_str(REDACTED);
            } else {
                out.push_str(&s[start..i]);
            }
        } else {
            let ch = s[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

fn is_long_run_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'+' | b'/' | b'=' | b'_' | b'-')
}

pub fn redact_update_text(text: &str, home: Option<&str>) -> String {
    let s = match home {
        Some(h) if !h.is_empty() => text.replace(h, "~"),
        _ => text.to_string(),
    };
    let s = redact_bearer(&s);
    let s = redact_url_queries(&s);
    let s = redact_key_values(&s);
    redact_long_runs(&s)
}

/// Redact before capping so a cut mid-line cannot leave part of a path or secret.
fn redacted_log_tail(contents: &str, home: Option<&str>) -> String {
    tail_lines(&redact_update_text(contents, home), 20, 4000)
}

#[tauri::command]
pub async fn get_update_report_details(
    _app: AppHandle,
    shared: State<'_, UpdaterSharedState>,
) -> Result<UpdateReportDetails, String> {
    let error = shared.0.lock().unwrap().error.clone();
    let home = home_dir_string();
    let error = error.map(|e| redact_update_text(&e, home.as_deref()));
    let logs = crate::desktop_log_file()
        .ok()
        .and_then(|path| std::fs::read_to_string(path).ok())
        .map(|contents| redacted_log_tail(&contents, home.as_deref()));
    Ok(UpdateReportDetails {
        platform: update_platform(),
        error,
        logs,
    })
}

#[tauri::command]
pub async fn check_for_updates(
    app: AppHandle,
    shared: State<'_, UpdaterSharedState>,
    staged: State<'_, StagedUpdate>,
) -> Result<UpdaterState, String> {
    do_check(app, &shared, &staged).await;
    Ok(shared.0.lock().unwrap().clone())
}

#[tauri::command]
pub async fn install_update(
    app: AppHandle,
    shared: State<'_, UpdaterSharedState>,
    staged: State<'_, StagedUpdate>,
    sidecar: State<'_, Sidecar>,
) -> Result<(), String> {
    // Must have a staged update
    let (update, bytes) = match staged.0.lock().unwrap().take() {
        Some(staged_update) => staged_update,
        None => {
            info!("updater: install requested without a staged update");
            return Err("No staged update available".to_string());
        }
    };

    // Kill sidecar first
    info!("updater: shutting down sidecar before install");
    {
        let mut guard = sidecar.0.lock().unwrap();
        let _ = shutdown_owned_sidecar(&mut guard);
    }
    // Give sidecar time to die (brief blocking sleep is acceptable here)
    std::thread::sleep(Duration::from_secs(2));

    let version = update.version.clone();
    set_state(
        &app,
        &shared,
        UpdaterState {
            phase: UpdatePhase::Installing,
            version: Some(version.clone()),
            ..Default::default()
        },
    );

    // Install and restart
    let staged_len = bytes.len();
    if let Err(e) = update.install(&bytes) {
        info!("updater: install failed");
        // Keep the staged update so the user can retry, and bring the server
        // back so the app keeps working.
        let mut failed = handle_install_failure(
            version,
            e.to_string(),
            &staged.0,
            (update, bytes),
            || spawn_owned_sidecar(&app, &sidecar.0, false),
        );
        let message = failed.error.clone().unwrap_or_default();
        failed.checks = Some(build_checks(&message, Some(staged_len), None));
        set_state(&app, &shared, failed);
        return Err(message);
    }

    // Restart the app via the process plugin
    info!("updater: install complete, restarting app");
    app.restart();
}

/// Undo a failed install: keep the staged update for retry, restart the
/// server, and return the state to show. `restart_server` is a callback so
/// the failure path can be tested without a Tauri runtime.
fn handle_install_failure<T>(
    version: String,
    install_error: String,
    staged: &Mutex<Option<T>>,
    restage: T,
    restart_server: impl FnOnce() -> Result<(), String>,
) -> UpdaterState {
    *staged.lock().unwrap() = Some(restage);
    let restart_error = restart_server().err();
    install_failure_state(Some(version), &install_error, restart_error)
}

/// State shown after a failed install. The staged version stays in the state
/// so the message offers a retry. A failed server restart is included so the
/// user knows the server is not back yet.
fn install_failure_state(
    version: Option<String>,
    install_error: &str,
    restart_error: Option<String>,
) -> UpdaterState {
    let mut error = format!("Install failed: {install_error}");
    if let Some(restart_error) = restart_error {
        error.push_str(&format!(" Server restart failed: {restart_error}"));
    }
    UpdaterState {
        phase: UpdatePhase::Error,
        version,
        error: Some(error),
        ..Default::default()
    }
}


async fn do_check(app: AppHandle, shared: &UpdaterSharedState, staged: &StagedUpdate) {
    use tauri_plugin_updater::UpdaterExt;

    // Install context gate
    if let Err(msg) = check_install_context() {
        info!("updater: unsupported install context");
        set_state(
            &app,
            shared,
            UpdaterState {
                phase: UpdatePhase::UnsupportedInstallContext,
                error: Some(msg),
                checks: Some(vec![location_check(false)]),
                ..Default::default()
            },
        );
        return;
    }

    set_state(
        &app,
        shared,
        UpdaterState {
            phase: UpdatePhase::Checking,
            ..Default::default()
        },
    );

    let updater = match app.updater() {
        Ok(u) => u,
        Err(e) => {
            info!("updater: init error");
            let raw_error = format!("Updater init error: {e}");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::Error,
                    error: Some(raw_error.clone()),
                    last_checked_at: Some(now_unix_secs()),
                    checks: Some(build_checks(&raw_error, None, None)),
                    ..Default::default()
                },
            );
            return;
        }
    };

    match updater.check().await {
        Ok(Some(update)) => {
            let version = update.version.clone();
            let notes = update.body.clone();
            // Update::date is Option<OffsetDateTime>; send RFC3339 for the UI.
            let release_date = update.date.and_then(|d| {
                d.format(&time::format_description::well_known::Rfc3339)
                    .ok()
            });
            let last_checked_at = Some(now_unix_secs());
            info!("updater: update available — v{version}");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::UpdateAvailable,
                    version: Some(version.clone()),
                    notes: notes.clone(),
                    release_date: release_date.clone(),
                    last_checked_at,
                    ..Default::default()
                },
            );

            // Immediately download so it's staged
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::Downloading,
                    version: Some(version.clone()),
                    progress_pct: Some(0),
                    notes: notes.clone(),
                    release_date: release_date.clone(),
                    last_checked_at,
                    ..Default::default()
                },
            );

            let mut bytes_so_far: usize = 0;
            let mut last_progress_pct: Option<u8> = Some(0);
            let mut total_bytes: Option<u64> = None;
            let mut last_emit: Option<Instant> = None;
            match update
                .download(
                    |chunk_len, content_len| {
                        bytes_so_far += chunk_len;
                        if bytes_so_far % (512 * 1024) < chunk_len {
                            info!("updater: downloaded {} KB", bytes_so_far / 1024);
                        }
                        let total = content_len.filter(|&t| t > 0);
                        total_bytes = total;
                        let pct = total.map(|t| ((bytes_so_far as u64 * 100) / t).min(100) as u8);
                        let pct_changed = pct.is_some() && pct != last_progress_pct;
                        let now = Instant::now();
                        if pct_changed || emit_bytes_due(last_emit, now) {
                            if pct_changed {
                                last_progress_pct = pct;
                            }
                            last_emit = Some(now);
                            set_state(
                                &app,
                                shared,
                                UpdaterState {
                                    phase: UpdatePhase::Downloading,
                                    version: Some(version.clone()),
                                    progress_pct: last_progress_pct,
                                    notes: notes.clone(),
                                    release_date: release_date.clone(),
                                    downloaded_bytes: bytes_so_far as u64,
                                    total_bytes: total,
                                    last_checked_at,
                                    ..Default::default()
                                },
                            );
                        }
                    },
                    || {
                        info!("updater: download finished");
                    },
                )
                .await
            {
                Ok(bytes) => {
                    info!("updater: download complete, staged for install");
                    let downloaded_bytes = bytes.len() as u64;
                    *staged.0.lock().unwrap() = Some((update, bytes));
                    set_state(
                        &app,
                        shared,
                        UpdaterState {
                            phase: UpdatePhase::ReadyToInstall,
                            version: Some(version),
                            progress_pct: Some(100),
                            notes,
                            release_date,
                            downloaded_bytes,
                            total_bytes,
                            last_checked_at,
                            ..Default::default()
                        },
                    );
                }
                Err(e) => {
                    info!("updater: download failed");
                    let raw_error = format!("Download failed: {e}");
                    set_state(
                        &app,
                        shared,
                        UpdaterState {
                            phase: UpdatePhase::Error,
                            version: Some(version),
                            error: Some(raw_error.clone()),
                            last_checked_at: Some(now_unix_secs()),
                            checks: Some(build_checks(&raw_error, None, total_bytes)),
                            ..Default::default()
                        },
                    );
                }
            }
        }
        Ok(None) => {
            info!("updater: app is up to date");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::UpToDate,
                    last_checked_at: Some(now_unix_secs()),
                    ..Default::default()
                },
            );
        }
        Err(e) => {
            info!("updater: check failed");
            let raw_error = format!("Check failed: {e}");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::Error,
                    error: Some(raw_error.clone()),
                    last_checked_at: Some(now_unix_secs()),
                    checks: Some(build_checks(&raw_error, None, None)),
                    ..Default::default()
                },
            );
        }
    }
}


/// Delay after startup before the first automatic check.
pub const STARTUP_DELAY: Duration = Duration::from_secs(3);
/// Normal interval between automatic checks.
pub const CHECK_INTERVAL: Duration = Duration::from_secs(6 * 60 * 60);
/// Delays after the first and second consecutive failed checks.
pub const FAILURE_RETRY_DELAYS: [Duration; 2] =
    [Duration::from_secs(5 * 60), Duration::from_secs(30 * 60)];
/// Longest the scheduler sleeps before re-reading the wall clock.
/// Bounds the delay after the computer wakes from sleep.
pub const WAKE_POLL_INTERVAL: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CheckOutcome {
    Success,
    Failed,
}

impl CheckOutcome {
    /// Classify a finished check from the updater phase it left behind.
    pub fn from_phase(phase: &UpdatePhase) -> Self {
        match phase {
            UpdatePhase::Error => CheckOutcome::Failed,
            _ => CheckOutcome::Success,
        }
    }
}

/// Delay until the next automatic check.
///
/// `consecutive_failures` counts failures including the check that just ran:
/// 1st failure waits 5 minutes, 2nd waits 30 minutes, then 6 hours.
/// A successful check resets to the 6 hour interval.
pub fn next_check_delay(outcome: CheckOutcome, consecutive_failures: u32) -> Duration {
    match outcome {
        CheckOutcome::Success => CHECK_INTERVAL,
        CheckOutcome::Failed => match consecutive_failures {
            0 | 1 => FAILURE_RETRY_DELAYS[0],
            2 => FAILURE_RETRY_DELAYS[1],
            _ => CHECK_INTERVAL,
        },
    }
}

/// Wall-clock time of the next automatic check.
pub fn next_check_at(
    now: SystemTime,
    outcome: CheckOutcome,
    consecutive_failures: u32,
) -> SystemTime {
    now + next_check_delay(outcome, consecutive_failures)
}

/// Whether an automatic check is due at `now`. Uses wall-clock time so a
/// laptop that slept past `next_due` sees the check as due right after wake.
pub fn is_check_due(now: SystemTime, next_due: SystemTime) -> bool {
    now >= next_due
}

/// How long the scheduler sleeps before it re-reads the wall clock.
/// Never sleeps longer than `max`, so a due check runs within one poll
/// interval after the computer wakes from sleep.
pub fn poll_wait(now: SystemTime, next_due: SystemTime, max: Duration) -> Duration {
    if is_check_due(now, next_due) {
        Duration::ZERO
    } else {
        next_due
            .duration_since(now)
            .unwrap_or(Duration::ZERO)
            .min(max)
    }
}

/// Automatic checks must not run while an update is downloading, staged or installing.
pub fn should_skip_auto_check(phase: &UpdatePhase) -> bool {
    matches!(
        phase,
        UpdatePhase::Downloading | UpdatePhase::ReadyToInstall | UpdatePhase::Installing
    )
}

/// One automatic-check step. Skips while an update is in flight; otherwise
/// runs only `run_check`, which checks and stages an update but never installs
/// it or restarts the app. Returns `None` when skipped.
fn run_auto_check_step(
    shared: &UpdaterSharedState,
    consecutive_failures: u32,
    run_check: impl FnOnce(),
) -> Option<(CheckOutcome, u32)> {
    let phase = shared.0.lock().unwrap().phase.clone();
    if should_skip_auto_check(&phase) {
        info!("updater: automatic check skipped while phase is {phase:?}");
        return None;
    }
    run_check();
    let phase = shared.0.lock().unwrap().phase.clone();
    let outcome = CheckOutcome::from_phase(&phase);
    let failures = match outcome {
        CheckOutcome::Failed => consecutive_failures + 1,
        CheckOutcome::Success => 0,
    };
    Some((outcome, failures))
}

/// Spawn the automatic update check loop (called from setup). Only runs in release builds.
pub fn spawn_update_check(app: &AppHandle) {
    if cfg!(debug_assertions) {
        info!("updater: skipping update check in debug build");
        return;
    }

    let handle = app.clone();
    let spawned = std::thread::Builder::new()
        .name("update-checker".into())
        .spawn(move || {
            let mut next_due = SystemTime::now() + STARTUP_DELAY;
            let mut consecutive_failures: u32 = 0;

            loop {
                let wait = poll_wait(SystemTime::now(), next_due, WAKE_POLL_INTERVAL);
                if !wait.is_zero() {
                    std::thread::sleep(wait);
                    continue;
                }

                let shared = handle.state::<UpdaterSharedState>();
                let staged = handle.state::<StagedUpdate>();

                match run_auto_check_step(&shared, consecutive_failures, || {
                    tauri::async_runtime::block_on(do_check(handle.clone(), &shared, &staged));
                }) {
                    None => {
                        next_due = next_check_at(SystemTime::now(), CheckOutcome::Success, 0);
                        continue;
                    }
                    Some((outcome, failures)) => {
                        consecutive_failures = failures;
                        next_due =
                            next_check_at(SystemTime::now(), outcome, consecutive_failures);
                        info!(
                            "updater: next automatic check in {:?}",
                            next_check_delay(outcome, consecutive_failures)
                        );
                    }
                }
            }
        });

    if let Err(e) = spawned {
        log::error!("updater: failed to spawn automatic check loop: {e}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn successful_check_waits_six_hours() {
        assert_eq!(
            next_check_delay(CheckOutcome::Success, 0),
            Duration::from_secs(6 * 60 * 60)
        );
        let t0 = SystemTime::UNIX_EPOCH;
        assert_eq!(
            next_check_at(t0, CheckOutcome::Success, 0),
            t0 + Duration::from_secs(6 * 60 * 60)
        );
    }

    #[test]
    fn failed_checks_retry_five_minutes_then_thirty_minutes_then_six_hours() {
        assert_eq!(
            next_check_delay(CheckOutcome::Failed, 1),
            Duration::from_secs(5 * 60)
        );
        assert_eq!(
            next_check_delay(CheckOutcome::Failed, 2),
            Duration::from_secs(30 * 60)
        );
        assert_eq!(
            next_check_delay(CheckOutcome::Failed, 3),
            Duration::from_secs(6 * 60 * 60)
        );
        assert_eq!(
            next_check_delay(CheckOutcome::Failed, 4),
            Duration::from_secs(6 * 60 * 60)
        );
    }

    #[test]
    fn failure_sequence_matches_issue_timeline() {
        let t0 = SystemTime::UNIX_EPOCH;
        // Start check at t0, then three failures in a row.
        let first_retry = next_check_at(t0, CheckOutcome::Failed, 1);
        let second_retry = next_check_at(first_retry, CheckOutcome::Failed, 2);
        let third_retry = next_check_at(second_retry, CheckOutcome::Failed, 3);
        assert_eq!(first_retry, t0 + Duration::from_secs(300));
        assert_eq!(second_retry, first_retry + Duration::from_secs(1800));
        assert_eq!(third_retry, second_retry + Duration::from_secs(6 * 3600));
    }

    #[test]
    fn check_due_after_sleep_uses_wall_clock_not_sleep_duration() {
        let t0 = SystemTime::UNIX_EPOCH;
        let next_due = t0 + Duration::from_secs(6 * 60 * 60);
        // Laptop slept 20 hours; a monotonic timer would not know time passed.
        let wake = t0 + Duration::from_secs(20 * 60 * 60);
        assert!(is_check_due(wake, next_due));
        assert_eq!(
            poll_wait(wake, next_due, WAKE_POLL_INTERVAL),
            Duration::ZERO
        );
    }

    #[test]
    fn scheduler_poll_wait_is_capped_so_due_check_runs_soon_after_wake() {
        let t0 = SystemTime::UNIX_EPOCH;
        let next_due = t0 + Duration::from_secs(6 * 60 * 60);
        let before_due = next_due - Duration::from_secs(30);
        assert_eq!(
            poll_wait(before_due, next_due, WAKE_POLL_INTERVAL),
            Duration::from_secs(30)
        );
        let far_from_due = t0 + Duration::from_secs(60 * 60);
        assert_eq!(
            poll_wait(far_from_due, next_due, WAKE_POLL_INTERVAL),
            WAKE_POLL_INTERVAL
        );
    }

    #[test]
    fn auto_check_is_skipped_while_update_is_downloading_ready_or_installing() {
        assert!(should_skip_auto_check(&UpdatePhase::Downloading));
        assert!(should_skip_auto_check(&UpdatePhase::ReadyToInstall));
        assert!(should_skip_auto_check(&UpdatePhase::Installing));
        assert!(!should_skip_auto_check(&UpdatePhase::Idle));
        assert!(!should_skip_auto_check(&UpdatePhase::Checking));
        assert!(!should_skip_auto_check(&UpdatePhase::UpToDate));
        assert!(!should_skip_auto_check(&UpdatePhase::UpdateAvailable));
        assert!(!should_skip_auto_check(&UpdatePhase::Error));
        assert!(!should_skip_auto_check(
            &UpdatePhase::UnsupportedInstallContext
        ));
    }

    #[test]
    fn install_failure_state_reports_error_and_keeps_version_for_retry() {
        let state = install_failure_state(Some("2.1.0".into()), "permission denied", None);
        assert_eq!(state.phase, UpdatePhase::Error);
        assert_eq!(state.version.as_deref(), Some("2.1.0"));
        assert_eq!(
            state.error.as_deref(),
            Some("Install failed: permission denied")
        );
    }

    #[test]
    fn install_failure_state_mentions_failed_server_restart() {
        let state = install_failure_state(
            Some("2.1.0".into()),
            "disk full",
            Some("port busy".into()),
        );
        assert_eq!(
            state.error.as_deref(),
            Some("Install failed: disk full Server restart failed: port busy")
        );
    }

    #[test]
    fn failed_install_restages_update_and_restarts_server() {
        let staged: Mutex<Option<&str>> = Mutex::new(None);
        let mut restarted = false;
        let state = handle_install_failure(
            "2.1.0".to_string(),
            "permission denied".to_string(),
            &staged,
            "downloaded-update",
            || {
                restarted = true;
                Ok(())
            },
        );
        assert_eq!(state.phase, UpdatePhase::Error);
        assert_eq!(state.version.as_deref(), Some("2.1.0"));
        assert_eq!(
            state.error.as_deref(),
            Some("Install failed: permission denied")
        );
        assert_eq!(*staged.lock().unwrap(), Some("downloaded-update"));
        assert!(restarted);
    }

    #[test]
    fn failed_install_reports_server_restart_error() {
        let staged: Mutex<Option<&str>> = Mutex::new(Some("downloaded-update"));
        let state = handle_install_failure(
            "2.1.0".to_string(),
            "disk full".to_string(),
            &staged,
            "downloaded-update",
            || Err("port busy".to_string()),
        );
        assert_eq!(
            state.error.as_deref(),
            Some("Install failed: disk full Server restart failed: port busy")
        );
        assert_eq!(*staged.lock().unwrap(), Some("downloaded-update"));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn install_path_check_accepts_root_and_home_applications_only() {
        let home = std::ffi::OsString::from("/Users/tester");
        assert!(is_supported_install_path(
            std::path::Path::new("/Applications/Music DL.app/Contents/MacOS/music-dl"),
            Some(home.clone()),
        ));
        assert!(is_supported_install_path(
            std::path::Path::new("/Users/tester/Applications/Music DL.app/Contents/MacOS/music-dl"),
            Some(home.clone()),
        ));
        // A directory merely named "Applications" elsewhere on disk must not pass.
        assert!(!is_supported_install_path(
            std::path::Path::new("/System/Applications/Music DL.app/Contents/MacOS/music-dl"),
            Some(home.clone()),
        ));
        assert!(!is_supported_install_path(
            std::path::Path::new("/tmp/Applications/Music DL.app/Contents/MacOS/music-dl"),
            Some(home.clone()),
        ));
        // A sibling like /Users/tester/ApplicationsBackup must not pass either.
        assert!(!is_supported_install_path(
            std::path::Path::new("/Users/tester/ApplicationsBackup/Music DL.app/Contents/MacOS/music-dl"),
            Some(home),
        ));
        // No HOME set: only /Applications qualifies.
        assert!(!is_supported_install_path(
            std::path::Path::new("/Users/tester/Applications/Music DL.app/Contents/MacOS/music-dl"),
            None,
        ));
    }

    #[test]
    fn automatic_check_runs_check_only_and_never_installs() {
        let shared = UpdaterSharedState(Mutex::new(UpdaterState {
            phase: UpdatePhase::UpdateAvailable,
            version: Some("2.1.0".into()),
            ..Default::default()
        }));
        let mut checks = 0;
        let step = run_auto_check_step(&shared, 0, || {
            checks += 1;
            // A check that finds an update downloads and stages it.
            *shared.0.lock().unwrap() = UpdaterState {
                phase: UpdatePhase::ReadyToInstall,
                version: Some("2.1.0".into()),
                progress_pct: Some(100),
                ..Default::default()
            };
        });
        assert_eq!(checks, 1);
        assert_eq!(step, Some((CheckOutcome::Success, 0)));
        // The step never moves past staged: install only runs on user request.
        assert_eq!(shared.0.lock().unwrap().phase, UpdatePhase::ReadyToInstall);
    }

    #[test]
    fn automatic_check_step_skips_while_update_is_staged() {
        let shared = UpdaterSharedState(Mutex::new(UpdaterState {
            phase: UpdatePhase::ReadyToInstall,
            version: Some("2.1.0".into()),
            ..Default::default()
        }));
        let mut checks = 0;
        let step = run_auto_check_step(&shared, 2, || checks += 1);
        assert_eq!(checks, 0);
        assert_eq!(step, None);
    }

    #[test]
    fn byte_emits_are_throttled_to_250ms() {
        let t0 = std::time::Instant::now();
        assert!(emit_bytes_due(None, t0));
        assert!(!emit_bytes_due(Some(t0), t0 + Duration::from_millis(100)));
        assert!(emit_bytes_due(Some(t0), t0 + Duration::from_millis(250)));
    }

    #[test]
    fn updater_state_serializes_new_fields_and_omits_none() {
        let state = UpdaterState {
            notes: Some("- Fixed thing".to_string()),
            downloaded_bytes: 12,
            total_bytes: Some(38),
            last_checked_at: Some(100),
            ..Default::default()
        };
        let json = serde_json::to_string(&state).unwrap();
        assert!(json.contains("\"notes\":\"- Fixed thing\""));
        assert!(json.contains("\"downloaded_bytes\":12"));
        assert!(json.contains("\"total_bytes\":38"));
        assert!(!json.contains("release_date"));
        assert!(!json.contains("checks"));
    }

    #[test]
    fn error_clue_maps_known_failures() {
        assert_eq!(error_clue("signature verification failed"), Some(ErrorClue::DamagedDownload));
        assert_eq!(error_clue("No space left on device (os error 28)"), Some(ErrorClue::NoSpace));
        assert_eq!(error_clue("Permission denied (os error 13)"), Some(ErrorClue::PermissionDenied));
        assert_eq!(error_clue("dns error: failed to lookup address"), Some(ErrorClue::Network));
        assert_eq!(error_clue("something else"), None);
    }

    #[test]
    fn checks_report_disk_space_failure_with_plain_hint() {
        let checks = run_update_checks(&UpdateCheckContext {
            location_ok: Some(true),
            free_bytes: Some(120 * 1024 * 1024),
            needed_bytes: Some(160 * 1024 * 1024),
            writable_ok: Some(true),
            raw_error: "Install failed: No space left on device".to_string(),
        });
        let disk = checks.iter().find(|c| c.id == "disk_space").unwrap();
        assert!(!disk.ok);
        assert_eq!(disk.message, "Not enough free space");
        assert_eq!(disk.hint.as_deref(), Some("120 MB free — the update needs about 160 MB. Free up space, then try again."));
        assert_eq!(checks.iter().filter(|c| c.id == "error_clue").count(), 1);
    }

    #[test]
    fn disk_check_passes_at_exact_threshold_and_is_skipped_when_unknown() {
        let ok = run_update_checks(&UpdateCheckContext {
            location_ok: None,
            free_bytes: Some(100),
            needed_bytes: Some(100),
            writable_ok: None,
            raw_error: String::new(),
        });
        assert!(ok.iter().find(|c| c.id == "disk_space").unwrap().ok);
        let skipped = run_update_checks(&UpdateCheckContext {
            location_ok: None,
            free_bytes: None,
            needed_bytes: None,
            writable_ok: None,
            raw_error: String::new(),
        });
        assert!(skipped.iter().all(|c| c.id != "disk_space"));
    }

    #[test]
    fn format_bytes_uses_plain_units() {
        assert_eq!(format_bytes(0), "0 KB");
        assert_eq!(format_bytes(100), "1 KB");
        assert_eq!(format_bytes(512 * 1024), "512 KB");
        assert_eq!(format_bytes(1024 * 1024 - 1), "1 MB");
        assert_eq!(format_bytes(120 * 1024 * 1024), "120 MB");
        assert_eq!(format_bytes(1536 * 1024 * 1024), "1.5 GB");
        assert_eq!(format_bytes(2 * 1024 * 1024 * 1024), "2 GB");
    }

    #[test]
    fn install_target_dir_picks_the_folder_the_update_replaces() {
        use std::ffi::OsStr;
        use std::path::Path;
        assert_eq!(
            install_target_dir_for(
                Path::new("/Applications/Music DL.app/Contents/MacOS/music-dl"),
                None,
                "macos",
            ),
            Some(Path::new("/Applications").to_path_buf()),
        );
        assert_eq!(
            install_target_dir_for(
                Path::new("/Users/example/Applications/Music DL.app/Contents/MacOS/music-dl"),
                Some(OsStr::new("/tmp/.mount_abc/music-dl.AppImage")),
                "macos",
            ),
            Some(Path::new("/Users/example/Applications").to_path_buf()),
        );
        assert_eq!(
            install_target_dir_for(Path::new("/usr/bin/music-dl"), None, "macos"),
            Some(Path::new("/usr/bin").to_path_buf()),
        );
        assert_eq!(
            install_target_dir_for(
                Path::new("/tmp/.mount_abc/music-dl"),
                Some(OsStr::new("/home/example/Apps/music-dl.AppImage")),
                "linux",
            ),
            Some(Path::new("/home/example/Apps").to_path_buf()),
        );
        assert_eq!(
            install_target_dir_for(Path::new("/usr/bin/music-dl"), Some(OsStr::new("")), "linux"),
            Some(Path::new("/usr/bin").to_path_buf()),
        );
        assert_eq!(
            install_target_dir_for(
                Path::new("C:/Program Files/Music DL/music-dl.exe"),
                Some(OsStr::new("/tmp/x.AppImage")),
                "windows",
            ),
            Some(Path::new("C:/Program Files/Music DL").to_path_buf()),
        );
    }

    #[test]
    fn dir_is_writable_treats_existing_probe_as_writable_without_touching_it() {
        let dir = std::env::temp_dir().join(format!("music-dl-write-test-dir-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let probe = dir.join(format!(".music-dl-write-test-{}", std::process::id()));
        std::fs::write(&probe, "keep me").unwrap();
        assert!(dir_is_writable(&dir));
        assert_eq!(std::fs::read_to_string(&probe).unwrap(), "keep me");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn report_log_tail_redacts_before_capping_so_cut_lines_do_not_leak() {
        let secret = format!("password={}", "hunter2".repeat(600));
        let tail = redacted_log_tail(&secret, None);
        assert!(tail.contains("password=[REDACTED]"));
        assert!(!tail.contains("hunter2"));

        let deep = format!("/Users/example/{}/file", "dir/".repeat(1000));
        let tail = redacted_log_tail(&deep, Some("/Users/example"));
        assert!(!tail.contains("Users"));
        assert!(!tail.contains("example/"));
    }

    #[test]
    fn redact_update_text_scrubs_home_secrets_queries_and_blobs() {
        let raw = "/Users/example/Library/Logs failed: Authorization: Bearer abc.def-123 https://x.test/dl?token=zzz password=hunter2 deadbeefdeadbeefdeadbeefdeadbeef00";
        let out = redact_update_text(raw, Some("/Users/example"));
        assert!(out.starts_with("~/Library/Logs"));
        assert!(out.contains("Bearer [REDACTED]"));
        assert!(out.contains("https://x.test/dl?[REDACTED]"));
        assert!(out.contains("password=[REDACTED]"));
        assert!(out.contains("[REDACTED]"));
        assert!(!out.contains("hunter2"));
        assert!(!out.contains("zzz"));
        assert!(!out.contains("deadbeefdeadbeef"));
    }

    #[test]
    fn redact_update_text_masks_whole_authorization_value() {
        let out = redact_update_text("Authorization: Basic dXNlcjpwYXNz", None);
        assert!(out.contains("Authorization=[REDACTED]"));
        assert!(!out.contains("dXNlcjpwYXNz"));
        assert!(!out.contains("Basic"));
    }

    #[test]
    fn redact_update_text_drops_trailing_text_after_redacted_bearer() {
        let out = redact_update_text("Authorization: Bearer tok extra", None);
        assert!(out.contains("Bearer [REDACTED]"));
        assert!(!out.contains("extra"));
    }

    #[test]
    fn redact_update_text_terminates_on_crlf_after_redacted_bearer() {
        let out = redact_update_text("Authorization: Bearer [REDACTED]\r\nnext", None);
        assert!(out.contains("Bearer [REDACTED]"));
        assert!(out.contains("next"));
        let out = redact_update_text("Authorization: Bearer [REDACTED]\x0cnext", None);
        assert!(out.contains("Bearer [REDACTED]"));
        assert!(out.contains("next"));
    }

    #[test]
    fn redact_update_text_masks_value_on_next_line() {
        let out = redact_update_text("password:\nhunter2", None);
        assert_eq!(out, "password=[REDACTED]");
        let out = redact_update_text("Authorization:\r\n Basic x", None);
        assert!(out.contains("Authorization=[REDACTED]"));
        assert!(!out.contains("Basic"));
        assert!(!out.contains(" x"));
    }

    #[test]
    fn redact_update_text_masks_url_userinfo_and_fragment() {
        let out = redact_update_text("https://user:pass@host/path", None);
        assert_eq!(out, "https://[REDACTED]@host/path");
        assert!(!out.contains("pass"));
        let out = redact_update_text("https://host/path#token", None);
        assert_eq!(out, "https://host/path#[REDACTED]");
        assert!(!out.contains("token"));
        let out = redact_update_text("see https://user:pass@host/p?a=1#frag now", None);
        assert_eq!(out, "see https://[REDACTED]@host/p?[REDACTED] now");
    }

    #[test]
    fn tail_lines_keeps_last_lines_and_caps_chars() {
        let text = "one\ntwo\nthree\nfour\n";
        assert_eq!(tail_lines(text, 2, 100), "three\nfour");
        assert!(tail_lines(&"x".repeat(500), 5, 100).len() <= 100);
    }

    #[test]
    fn error_phase_counts_as_failed_check() {
        assert_eq!(
            CheckOutcome::from_phase(&UpdatePhase::Error),
            CheckOutcome::Failed
        );
        assert_eq!(
            CheckOutcome::from_phase(&UpdatePhase::UpToDate),
            CheckOutcome::Success
        );
        assert_eq!(
            CheckOutcome::from_phase(&UpdatePhase::UpdateAvailable),
            CheckOutcome::Success
        );
        assert_eq!(
            CheckOutcome::from_phase(&UpdatePhase::ReadyToInstall),
            CheckOutcome::Success
        );
    }
}
