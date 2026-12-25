//! `__handoff-reminder`: is this conversation full enough to say something?
//!
//! Mirrors the checks of `ai_config/handoff_reminder.py` that need only the
//! session's own state file. It never takes acg's lock: the state file is
//! replaced whole, so a read sees one version or the other.

use std::env;
use std::ffi::{OsStr, OsString};
use std::fs;
use std::io::ErrorKind;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::json::{self, Value};
use crate::sha256::sha256_hex;
use crate::{Sure, Unsure};

const DEFAULT_FORCE: f64 = 90.0;
/// Python stops at 300 seconds; the margin covers the time until it looks.
const MAX_AGE: f64 = 310.0;
pub const MAX_STATE: u64 = 8192;

pub fn nothing_to_do(arguments: &[OsString], input: &str) -> Sure<bool> {
    if !arguments.is_empty() {
        return Ok(true);
    }
    let payload = json::parse(input)?;
    if !payload.is_object() {
        return Ok(true);
    }
    let event = payload.get("hook_event_name").and_then(Value::text).unwrap_or_default();
    let known = matches!(event, "UserPromptSubmit" | "PostToolUse" | "Stop" | "PreCompact" | "SessionEnd");
    if !known || payload.get("agent_id").is_some_and(Value::truthy) {
        return Ok(true);
    }
    let Some(session) = payload.get("session_id").and_then(Value::text).filter(|id| !id.is_empty()) else {
        return Ok(true);
    };
    let name = format!("{}.json", sha256_hex(session.as_bytes()));
    let path = home()?.join(".claude").join(".acg-handoff-reminder").join(name);
    let details = match fs::symlink_metadata(&path) {
        Ok(details) => details,
        // 狀態列還沒寫過這個 session 的用量:沒有東西可以提醒,也沒有檔案要清
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(true),
        Err(_) => return Err(Unsure),
    };
    if matches!(event, "PreCompact" | "SessionEnd") || !details.is_file() || details.len() > MAX_STATE {
        return Err(Unsure);
    }
    let state = json::parse(&fs::read_to_string(&path).map_err(|_| Unsure)?)?;
    state_is_quiet(&state, &payload, event)
}

fn state_is_quiet(state: &Value, payload: &Value, event: &str) -> Sure<bool> {
    let Some(&Value::Number { value: used, .. }) = state.get("used") else {
        return Ok(true);
    };
    let flag = |name: &str| state.get(name).is_some_and(Value::truthy);

    let limit = force_percent()?;
    if limit > 0.0 && used >= limit && (event == "Stop" || !flag("told")) {
        return Ok(false);
    }
    let Some(&Value::Number { value: threshold, .. }) = state.get("threshold") else {
        return Err(Unsure);
    };
    let fresh = match state.get("time") {
        Some(&Value::Number { value: written, .. }) => {
            let now = SystemTime::now().duration_since(UNIX_EPOCH).map_err(|_| Unsure)?;
            now.as_secs_f64() - written <= MAX_AGE
        }
        _ => false,
    };
    let due = event != "Stop"
        && used >= threshold
        && fresh
        && !flag("notified")
        && state.get("cwd") == payload.get("cwd");
    Ok(!due)
}

pub fn set(name: &str) -> Option<OsString> {
    env::var_os(name).filter(|value| !value.is_empty())
}

/// `paths.HOME`: `$HOME`, else where the system says the user's home is.
pub fn home() -> Sure<PathBuf> {
    let home = match env::var_os("HOME") {
        Some(home) => home,
        None if cfg!(windows) => set("USERPROFILE").ok_or(Unsure)?,
        None => return Err(Unsure),
    };
    plain(home)
}

/// Python expands `~` in some of these; none of them normally holds one.
pub fn plain(path: OsString) -> Sure<PathBuf> {
    if path.is_empty() || path.to_string_lossy().starts_with('~') {
        return Err(Unsure);
    }
    Ok(PathBuf::from(path))
}

/// `config.config_path`.
pub fn config_path() -> Sure<PathBuf> {
    if let Some(path) = set("AI_CONFIG_CONFIG") {
        return plain(path);
    }
    let file = |base: PathBuf| base.join("ai-config").join("config.json");
    let windows = cfg!(windows) || env::var_os("AI_CONFIG_PLATFORM").as_deref() == Some(OsStr::new("windows"));
    if let Some(base) = set("APPDATA").filter(|_| windows) {
        return Ok(file(PathBuf::from(base)));
    }
    if cfg!(target_os = "macos") {
        return Ok(file(home()?.join("Library").join("Application Support")));
    }
    if let Some(base) = set("XDG_CONFIG_HOME") {
        return Ok(file(PathBuf::from(base)));
    }
    Ok(file(home()?.join(".config")))
}

/// Context use at which a handoff must be written; 0 when switched off.
fn force_percent() -> Sure<f64> {
    let text = match fs::read_to_string(config_path()?) {
        Ok(text) => text,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(DEFAULT_FORCE),
        Err(_) => return Err(Unsure),
    };
    let config = json::parse(&text)?;
    if !config.is_object() {
        return Err(Unsure);
    }
    match config.get("memory_handoff_force_percent") {
        None | Some(Value::Null) => Ok(DEFAULT_FORCE),
        Some(&Value::Number { value, integer: true }) if value >= 0.0 => Ok(value),
        Some(_) => Err(Unsure),
    }
}
