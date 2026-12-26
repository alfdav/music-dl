use std::sync::Mutex;
use std::time::{Duration, SystemTime};

use log::info;
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager, State};

use crate::{shutdown_owned_sidecar, spawn_owned_sidecar, Sidecar};

// ---------------------------------------------------------------------------
// State machine
// ---------------------------------------------------------------------------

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

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UpdaterState {
    pub phase: UpdatePhase,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub progress_pct: Option<u8>,
}

impl Default for UpdaterState {
    fn default() -> Self {
        Self {
            phase: UpdatePhase::Idle,
            version: None,
            error: None,
            progress_pct: None,
        }
    }
}

/// Managed wrapper for shared updater state.
pub struct UpdaterSharedState(pub Mutex<UpdaterState>);

/// Managed wrapper for a staged update ready to install (update handle + downloaded bytes).
pub struct StagedUpdate(pub Mutex<Option<(tauri_plugin_updater::Update, Vec<u8>)>>);

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

fn set_state(app: &AppHandle, shared: &UpdaterSharedState, new: UpdaterState) {
    info!(
        "updater: {:?} -> {:?}",
        shared.0.lock().unwrap().phase,
        new.phase
    );
    *shared.0.lock().unwrap() = new.clone();
    let _ = app.emit("updater-state-changed", new);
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

        // Must be under /Applications or ~/Applications
        let in_applications =
            path_str.starts_with("/Applications/") || path_str.contains("/Applications/");

        if !in_applications {
            return Err(format!(
                "App is not in /Applications (path: {}). Move it there to enable updates.",
                path_str
            ));
        }
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Tauri commands
// ---------------------------------------------------------------------------

#[tauri::command]
pub async fn get_updater_state(
    state: State<'_, UpdaterSharedState>,
) -> Result<UpdaterState, String> {
    Ok(state.0.lock().unwrap().clone())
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

    set_state(
        &app,
        &shared,
        UpdaterState {
            phase: UpdatePhase::Installing,
            version: None,
            error: None,
            progress_pct: None,
        },
    );

    // Install and restart
    let version = update.version.clone();
    if let Err(e) = update.install(&bytes) {
        info!("updater: install failed");
        // Keep the staged update so the user can retry, and bring the server
        // back so the app keeps working.
        *staged.0.lock().unwrap() = Some((update, bytes));
        let restart_error = spawn_owned_sidecar(&app, &sidecar.0, false).err();
        let failed = install_failure_state(Some(version), &e.to_string(), restart_error);
        let message = failed.error.clone().unwrap_or_default();
        set_state(&app, &shared, failed);
        return Err(message);
    }

    // Restart the app via the process plugin
    info!("updater: install complete, restarting app");
    app.restart();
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
        progress_pct: None,
    }
}

// ---------------------------------------------------------------------------
// Core check + download logic (used by command and by setup)
// ---------------------------------------------------------------------------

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
                version: None,
                error: Some(msg),
                progress_pct: None,
            },
        );
        return;
    }

    set_state(
        &app,
        shared,
        UpdaterState {
            phase: UpdatePhase::Checking,
            version: None,
            error: None,
            progress_pct: None,
        },
    );

    let updater = match app.updater() {
        Ok(u) => u,
        Err(e) => {
            info!("updater: init error");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::Error,
                    version: None,
                    error: Some(format!("Updater init error: {e}")),
                    progress_pct: None,
                },
            );
            return;
        }
    };

    match updater.check().await {
        Ok(Some(update)) => {
            let version = update.version.clone();
            info!("updater: update available — v{version}");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::UpdateAvailable,
                    version: Some(version.clone()),
                    error: None,
                    progress_pct: None,
                },
            );

            // Immediately download so it's staged
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::Downloading,
                    version: Some(version.clone()),
                    error: None,
                    progress_pct: Some(0),
                },
            );

            let mut bytes_so_far: usize = 0;
            let mut last_progress_pct: Option<u8> = Some(0);
            match update
                .download(
                    |chunk_len, content_len| {
                        bytes_so_far += chunk_len;
                        if bytes_so_far % (512 * 1024) < chunk_len {
                            info!("updater: downloaded {} KB", bytes_so_far / 1024);
                        }
                        if let Some(total) = content_len {
                            if total > 0 {
                                let pct = ((bytes_so_far as u64 * 100) / total).min(100) as u8;
                                if Some(pct) != last_progress_pct {
                                    last_progress_pct = Some(pct);
                                    set_state(
                                        &app,
                                        shared,
                                        UpdaterState {
                                            phase: UpdatePhase::Downloading,
                                            version: Some(version.clone()),
                                            error: None,
                                            progress_pct: Some(pct),
                                        },
                                    );
                                }
                            }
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
                    *staged.0.lock().unwrap() = Some((update, bytes));
                    set_state(
                        &app,
                        shared,
                        UpdaterState {
                            phase: UpdatePhase::ReadyToInstall,
                            version: Some(version),
                            error: None,
                            progress_pct: Some(100),
                        },
                    );
                }
                Err(e) => {
                    info!("updater: download failed");
                    set_state(
                        &app,
                        shared,
                        UpdaterState {
                            phase: UpdatePhase::Error,
                            version: Some(version),
                            error: Some(format!("Download failed: {e}")),
                            progress_pct: None,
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
                    version: None,
                    error: None,
                    progress_pct: None,
                },
            );
        }
        Err(e) => {
            info!("updater: check failed");
            set_state(
                &app,
                shared,
                UpdaterState {
                    phase: UpdatePhase::Error,
                    version: None,
                    error: Some(format!("Check failed: {e}")),
                    progress_pct: None,
                },
            );
        }
    }
}

// ---------------------------------------------------------------------------
// Automatic check schedule (pure decisions, tested without a network)
// ---------------------------------------------------------------------------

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

                let phase = shared.0.lock().unwrap().phase.clone();
                if should_skip_auto_check(&phase) {
                    info!("updater: automatic check skipped while phase is {phase:?}");
                    next_due = next_check_at(SystemTime::now(), CheckOutcome::Success, 0);
                    continue;
                }

                tauri::async_runtime::block_on(do_check(handle.clone(), &shared, &staged));

                let phase = shared.0.lock().unwrap().phase.clone();
                let outcome = CheckOutcome::from_phase(&phase);
                consecutive_failures = match outcome {
                    CheckOutcome::Failed => consecutive_failures + 1,
                    CheckOutcome::Success => 0,
                };
                next_due = next_check_at(SystemTime::now(), outcome, consecutive_failures);
                info!(
                    "updater: next automatic check in {:?}",
                    next_check_delay(outcome, consecutive_failures)
                );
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
        let source = include_str!("updater.rs")
            .split("#[cfg(test)]")
            .next()
            .unwrap();
        assert!(source.contains("update.install(&bytes)"));
        assert!(source.contains("*staged.0.lock().unwrap() = Some((update, bytes));"));
        assert!(source.contains("spawn_owned_sidecar(&app, &sidecar.0, false)"));
    }

    #[test]
    fn automatic_check_never_installs_or_restarts() {
        let source = include_str!("updater.rs")
            .split("#[cfg(test)]")
            .next()
            .unwrap();
        let scheduler = source
            .split("pub fn spawn_update_check")
            .nth(1)
            .expect("scheduler source");
        assert!(!scheduler.contains("install("));
        assert!(!scheduler.contains("restart()"));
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
