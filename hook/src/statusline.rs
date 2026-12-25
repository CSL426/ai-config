//! `__handoff-statusline`: note the context use, then show the user's own line.
//!
//! Unlike the hooks, this one always has work to do, so it does the whole of
//! `run_statusline` in `ai_config/handoff_reminder.py` itself: the reading
//! `handoff.rs` and the 90% rule rely on, the reset time keepalive compares
//! with, the configured command, and the note after its first line.
//!
//! Everything that could be read differently than Python reads it is settled
//! before a reading is written. Until then "not sure" hands the call over with
//! nothing recorded; after it there is nothing left to be unsure about.

use std::ffi::OsString;
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{ErrorKind, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::handoff::{config_path, home, plain, set, MAX_STATE};
use crate::json::{self, Value};
use crate::sha256::sha256_hex;
use crate::text::strip;
use crate::{Sure, Unsure};

const LOCK_WAIT: Duration = Duration::from_millis(200);
const DISPLAY_WAIT: Duration = Duration::from_secs(3);
const MAX_SESSION: usize = 512;
/// Far past any status line; a command that never stops writing must not fill the memory.
const MAX_SHOWN: u64 = 16 * 1024 * 1024;

/// What the status line prints, with the readings written.
pub fn run(arguments: &[OsString], input: &str) -> Sure<Vec<u8>> {
    let [original, threshold] = arguments else {
        return Err(Unsure);
    };
    let original = original_command(original.to_str().ok_or(Unsure)?)?;
    let threshold = percent(threshold.to_str().ok_or(Unsure)?)?;
    // Python 讀標準輸入時會把 \r\n 換成 \n 再轉給原本的指令
    if input.contains('\r') {
        return Err(Unsure);
    }
    let payload = json::parse(input)?;
    let session = payload.get("session_id").and_then(Value::text).ok_or(Unsure)?;
    let cwd = payload.get("cwd").and_then(Value::text).ok_or(Unsure)?;
    let ordinary = |c: char| c.is_ascii_alphanumeric() || c == '-' || c == '_';
    if session.is_empty() || session.len() > MAX_SESSION || !session.chars().all(ordinary) {
        return Err(Unsure);
    }
    if !Path::new(cwd).is_absolute() {
        return Err(Unsure);
    }
    let used = used_percent(&payload)?;
    let home = real_home()?;
    let state = home.join(".claude").join(".acg-handoff-reminder").join(format!("{}.json", sha256_hex(session.as_bytes())));
    assert_plain_file(&state)?;
    let window = window_to_keep(&payload, &home)?;
    let written = written_handoff(session)?;
    let shells = if original.is_some() { shells()? } else { Vec::new() };
    if written.is_none() && used.is_some_and(|used| used >= threshold && used.fract() != 0.0) {
        // 「83.5%」這種寫法照 Python 的格式化規則
        return Err(Unsure);
    }

    let recorded = record(&home, &state, cwd, used, threshold)?;
    if recorded {
        if let Some((path, stamp)) = window {
            // 這個時間只拿來比對排程,寫不進去不影響狀態列
            let _ = replace(&path, &format!("{{\"resets_at\": {stamp}}}\n"));
        }
    }

    let note = match (written, used) {
        (Some(thread), _) => format!("交接已寫好「{thread}」· /clear 後 /acg:pickup"),
        (None, Some(used)) if recorded && used >= threshold => format!("Context {used:.0}% · 建議準備 /acg handoff"),
        _ => String::new(),
    };
    let shown = original.map(|command| display(&shells, &command, input)).unwrap_or_default();
    Ok(finish(&shown, &note).into_bytes())
}

fn finish(shown: &str, note: &str) -> String {
    let line = if note.is_empty() {
        shown.to_owned()
    } else if shown.is_empty() {
        format!("{note}\n")
    } else {
        // 接在第一行最後,不另起一行:狀態列多一行就擠掉對話的空間
        match shown.split_once('\n') {
            Some((first, rest)) => format!("{first} | {note}\n{rest}"),
            None => format!("{shown} | {note}"),
        }
    };
    if cfg!(windows) { line.replace('\n', "\r\n") } else { line }
}

// ─── reading, before anything is written ─────────────────────

fn percent(text: &str) -> Sure<f64> {
    if text.is_empty() || text.len() > 2 || !text.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Unsure);
    }
    let value: f64 = text.parse().map_err(|_| Unsure)?;
    if value >= 1.0 { Ok(value) } else { Err(Unsure) }
}

fn original_command(encoded: &str) -> Sure<Option<String>> {
    let decoded = String::from_utf8(base64(encoded)?).map_err(|_| Unsure)?;
    let original = json::parse(&decoded)?;
    if original == Value::Null {
        return Ok(None);
    }
    if original.get("type").and_then(Value::text) != Some("command") {
        return Err(Unsure);
    }
    let command = original.get("command").and_then(Value::text).ok_or(Unsure)?;
    if command.contains('\0') { Err(Unsure) } else { Ok(Some(command.to_owned())) }
}

/// The URL-safe alphabet with its padding, as `_encode` writes it.
fn base64(text: &str) -> Sure<Vec<u8>> {
    let body = text.trim_end_matches('=');
    if !text.len().is_multiple_of(4) || text.len() - body.len() > 2 {
        return Err(Unsure);
    }
    let (mut out, mut bits, mut held) = (Vec::with_capacity(body.len()), 0u32, 0);
    for byte in body.bytes() {
        let six = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'-' => 62,
            b'_' => 63,
            _ => return Err(Unsure),
        };
        bits = (bits << 6) | u32::from(six);
        held += 6;
        if held >= 8 {
            held -= 8;
            out.push((bits >> held) as u8);
            bits &= (1 << held) - 1;
        }
    }
    Ok(out)
}

/// `_percentage`; None where Claude reports no usable reading.
fn used_percent(payload: &Value) -> Sure<Option<f64>> {
    let Some(window) = payload.get("context_window").filter(|window| window.is_object()) else {
        return Ok(None);
    };
    if window.get("current_usage") == Some(&Value::Null) {
        return Ok(None);
    }
    match window.get("used_percentage") {
        // 沒有這個欄位時 Python 改用 remaining_percentage 換算
        None => Err(Unsure),
        Some(&Value::Number { value, .. }) if (0.0..=100.0).contains(&value) => Ok(Some(value + 0.0)),    // -0 是 0
        Some(Value::Null) => Ok(None),
        Some(_) => Err(Unsure),
    }
}

fn real_home() -> Sure<PathBuf> {
    let home = home()?;
    // 另一個 Antigravity 帳號的家目錄全是連結;真的家在哪由 Python 判斷
    let borrowed = home.file_name().is_some_and(|name| name.to_string_lossy().starts_with(".agy-"));
    if borrowed || !home.is_absolute() { Err(Unsure) } else { Ok(home) }
}

fn is_link(details: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const REPARSE_POINT: u32 = 0x400;
        details.file_attributes() & REPARSE_POINT != 0
    }
    #[cfg(not(windows))]
    details.file_type().is_symlink()
}

/// `assert_plain_path`: a regular file or nothing, below plain directories only.
fn assert_plain_file(path: &Path) -> Sure<()> {
    for (depth, place) in path.ancestors().enumerate() {
        match fs::symlink_metadata(place) {
            Ok(details) if is_link(&details) => return Err(Unsure),
            Ok(details) if depth == 0 && !details.is_file() => return Err(Unsure),
            Ok(details) if depth > 0 && !details.is_dir() => return Err(Unsure),
            Ok(_) => {}
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(_) => return Err(Unsure),
        }
    }
    Ok(())
}

/// `record_window`: where and what to write, when the reset time is a new one.
fn window_to_keep(payload: &Value, home: &Path) -> Sure<Option<(PathBuf, i64)>> {
    let limits = payload.get("rate_limits").filter(|limits| limits.is_object());
    let five = limits.and_then(|limits| limits.get("five_hour")).filter(|five| five.is_object());
    let stamp = match five.and_then(|five| five.get("resets_at")) {
        None | Some(Value::Null) => return Ok(None),
        // 其他寫法(ISO 時間、小數)交給 Python 換算;範圍是它的 datetime 收得下的
        Some(&Value::Number { value, integer: true }) if (0.0..=250_000_000_000.0).contains(&value) => value as i64,
        Some(_) => return Err(Unsure),
    };
    let base = match set("XDG_STATE_HOME") {
        Some(base) => PathBuf::from(base),
        None => home.join(".local").join("state"),
    };
    let path = base.join("acg").join("window-claude.json");
    let kept = match fs::symlink_metadata(&path) {
        Ok(details) if is_link(&details) || !details.is_file() => return Err(Unsure),
        Ok(_) => json::parse(&fs::read_to_string(&path).map_err(|_| Unsure)?)?,
        Err(error) if error.kind() == ErrorKind::NotFound => Value::Null,
        Err(_) => return Err(Unsure),
    };
    let same = matches!(kept.get("resets_at"), Some(&Value::Number { value, .. }) if value == stamp as f64);
    Ok((!same).then_some((path, stamp)))
}

fn data_repo() -> Sure<PathBuf> {
    let repo = match set("AI_CONFIG_REPO") {
        Some(repo) => plain(repo)?,
        None => {
            let config = json::parse(&fs::read_to_string(config_path()?).map_err(|_| Unsure)?)?;
            plain(config.get("data_repo").and_then(Value::text).ok_or(Unsure)?.into())?
        }
    };
    if repo.is_absolute() { Ok(repo) } else { Err(Unsure) }
}

/// `_written_handoff`: the open thread this conversation wrote.
fn written_handoff(session: &str) -> Sure<Option<String>> {
    let folder = data_repo()?.join("memory").join("handoff");
    let entries = match fs::read_dir(&folder) {
        Ok(entries) => entries,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(Unsure),
    };
    let mut found = None;
    for entry in entries {
        let path = entry.map_err(|_| Unsure)?.path();
        let name = path.file_name().and_then(|name| name.to_str()).ok_or(Unsure)?;
        if !name.to_ascii_lowercase().ends_with(".md") {
            continue;
        }
        let details = fs::symlink_metadata(&path).map_err(|_| Unsure)?;
        if is_link(&details) || !details.is_file() {
            continue;
        }
        let bytes = fs::read(&path).map_err(|_| Unsure)?;
        // 別的對話寫的不必看懂:檔案裡沒有這個 session 就不會是它
        if !bytes.windows(session.len()).any(|part| part == session.as_bytes()) {
            continue;
        }
        if name.contains(".conflict-") || !name.ends_with(".md") {
            return Err(Unsure);
        }
        let text = String::from_utf8(bytes).map_err(|_| Unsure)?;
        if let Some(thread) = open_thread_of(&text, session)? {
            // 有好幾條時要照更新時間挑,由 Python 決定
            if found.replace(thread).is_some() {
                return Err(Unsure);
            }
        }
    }
    Ok(found)
}

fn open_thread_of(text: &str, session: &str) -> Sure<Option<String>> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text).replace("\r\n", "\n");
    let Some((front, _)) = text.strip_prefix("---\n").and_then(|rest| rest.split_once("---\n")) else {
        return Ok(None);
    };
    let field = |wanted: &str| {
        front.split('\n').rev().find_map(|line| {
            let (key, value) = line.split_once(':')?;
            (key == wanted).then(|| strip(value))
        })
    };
    if field("author") != Some(session) || field("state") == Some("done") {
        return Ok(None);
    }
    match field("thread") {
        Some(thread) if !thread.is_empty() => Ok(Some(thread.to_owned())),
        _ => Err(Unsure),
    }
}

// ─── writing ──────────────────────────────────────────────────

/// `record`: this conversation's reading, under the lock Python takes.
///
/// False when the lock stayed taken; Python then writes nothing either.
fn record(home: &Path, path: &Path, cwd: &str, used: Option<f64>, threshold: f64) -> Sure<bool> {
    let Some(_lock) = lock(home)? else {
        return Ok(false);
    };
    // 等鎖的時候可能有人換掉了資料夾:寫之前在鎖裡再看一次
    assert_plain_file(path)?;
    let previous = match fs::symlink_metadata(path) {
        Ok(details) if details.len() > MAX_STATE => Value::Null,
        Ok(_) => json::parse(&fs::read_to_string(path).map_err(|_| Unsure)?)?,
        Err(error) if error.kind() == ErrorKind::NotFound => Value::Null,
        Err(_) => return Err(Unsure),
    };
    let same_threshold = match previous.get("threshold") {
        Some(&Value::Number { value, .. }) => value == threshold,
        Some(Value::Bool(_)) => return Err(Unsure),
        _ => false,
    };
    let notified = same_threshold && previous.get("notified").is_some_and(Value::truthy);
    let now = SystemTime::now().duration_since(UNIX_EPOCH).map_err(|_| Unsure)?.as_secs_f64();
    let used = used.map_or("null".to_owned(), |used| format!("{used:?}"));
    let mut state = format!(
        "{{\"cwd\": {}, \"used\": {used}, \"time\": {now:?}, \"threshold\": {threshold:.0}, \"notified\": {notified}",
        quoted(cwd),
    );
    for key in ["told", "asks"] {
        match previous.get(key) {
            None => {}
            Some(Value::Bool(value)) => state += &format!(", \"{key}\": {value}"),
            Some(&Value::Number { value, integer: true }) if value.abs() < 1e9 => {
                state += &format!(", \"{key}\": {value:.0}");
            }
            Some(_) => return Err(Unsure),
        }
    }
    replace(path, &(state + "}")).map_err(|_| Unsure)?;
    Ok(true)
}

fn quoted(text: &str) -> String {
    let mut out = String::from("\"");
    for c in text.chars() {
        match c {
            '"' | '\\' => out.extend(['\\', c]),
            '\0'..='\u{1f}' => out += &format!("\\u{:04x}", u32::from(c)),
            _ => out.push(c),
        }
    }
    out + "\""
}

/// `apply_lock`, held until the file is dropped; None when it stayed taken.
fn lock(home: &Path) -> Sure<Option<File>> {
    let folder = home.join(".ai-config-backup");
    let path = folder.join(".ai-config-backup.lock");
    fs::create_dir_all(&folder).map_err(|_| Unsure)?;
    for place in [&folder, &path] {
        match fs::symlink_metadata(place) {
            Ok(details) if is_link(&details) => return Err(Unsure),
            Ok(_) => {}
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(_) => return Err(Unsure),
        }
    }
    let mut file = OpenOptions::new().read(true).append(true).create(true).open(&path).map_err(|_| Unsure)?;
    if cfg!(windows) && file.metadata().map_err(|_| Unsure)?.len() == 0 {
        // Python 在 Windows 鎖的是第一個位元組,檔案不能是空的
        file.write_all(b"\0").map_err(|_| Unsure)?;
    }
    let deadline = Instant::now() + LOCK_WAIT;
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(Some(file)),
            Err(TryLockError::WouldBlock) if Instant::now() < deadline => thread::sleep(Duration::from_millis(20)),
            Err(TryLockError::WouldBlock) => return Ok(None),
            Err(TryLockError::Error(_)) => return Err(Unsure),
        }
    }
}

/// Swap the whole file in, so a reader never sees half of it.
fn replace(path: &Path, content: &str) -> std::io::Result<()> {
    let folder = path.parent().ok_or(ErrorKind::InvalidInput)?;
    fs::create_dir_all(folder)?;
    let stamp = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |now| now.as_nanos());
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let staged = folder.join(format!(".{name}.{}-{stamp}", std::process::id()));
    let swap = || {
        let mut file = OpenOptions::new().write(true).create_new(true).open(&staged)?;
        file.write_all(content.as_bytes())?;
        drop(file);
        if let Ok(details) = fs::metadata(path) {
            fs::set_permissions(&staged, details.permissions())?;
        }
        fs::rename(&staged, path)
    };
    let done = swap();
    if done.is_err() {
        let _ = fs::remove_file(&staged);
    }
    done
}

// ─── the user's own status line ──────────────────────────────

/// `_shell_argv`: Git Bash on Windows, bash or sh elsewhere.
fn shells() -> Sure<Vec<OsString>> {
    if let Some(bash) = set("CLAUDE_CODE_GIT_BASH_PATH") {
        return Ok(vec![bash]);
    }
    if cfg!(windows) {
        let programs = std::env::var_os("ProgramFiles").unwrap_or_else(|| "C:/Program Files".into());
        return git_bash(Path::new(&programs)).map(|bash| vec![bash]);
    }
    Ok(vec!["bash".into(), "sh".into()])
}

/// Git in another place, or a machine with only PowerShell: Python looks for a shell there.
fn git_bash(programs: &Path) -> Sure<OsString> {
    let bash = programs.join("Git").join("bin").join("bash.exe");
    if bash.is_file() { Ok(bash.into()) } else { Err(Unsure) }
}

/// Its output; empty when it cannot run or takes over three seconds.
fn display(shells: &[OsString], command: &str, input: &str) -> String {
    for shell in shells {
        let started = Command::new(shell)
            .args(["-c", command])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn();
        let mut child = match started {
            Ok(child) => child,
            Err(error) if error.kind() == ErrorKind::NotFound => continue,
            Err(_) => return String::new(),
        };
        let deadline = Instant::now() + DISPLAY_WAIT;
        if let Some(mut stdin) = child.stdin.take() {
            let input = input.to_owned();
            thread::spawn(move || stdin.write_all(input.as_bytes()));
        }
        let (send, receive) = mpsc::channel();
        if let Some(stdout) = child.stdout.take() {
            thread::spawn(move || {
                let mut out = Vec::new();
                let _ = stdout.take(MAX_SHOWN).read_to_end(&mut out);
                let _ = send.send(out);
            });
        }
        let out = receive.recv_timeout(DISPLAY_WAIT).ok();
        while let Ok(None) = child.try_wait() {
            if out.is_none() || Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                return String::new();
            }
            thread::sleep(Duration::from_millis(1));
        }
        let out = String::from_utf8_lossy(&out.unwrap_or_default()).into_owned();
        return out.replace("\r\n", "\n").replace('\r', "\n");
    }
    String::new()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decodes_what_python_encodes() {
        assert_eq!(base64("bnVsbA==").unwrap(), b"null");
        assert_eq!(base64("5Lit5paH").unwrap(), "中文".as_bytes());
        assert_eq!(base64("_-8=").unwrap(), [0xff, 0xef]);
        for odd in ["a", "ab=c", "a+b/", "====", "bnVsbA"] {
            assert_eq!(base64(odd), Err(Unsure), "{odd}");
        }
    }

    #[test]
    fn the_note_joins_the_first_line() {
        let line = |shown, note| finish(shown, note).replace("\r\n", "\n");
        assert_eq!(line("a\nb\n", "n"), "a | n\nb\n");
        assert_eq!(line("a", "n"), "a | n");
        assert_eq!(line("", "n"), "n\n");
        assert_eq!(line("a\n", ""), "a\n");
    }

    #[test]
    fn finds_the_open_thread_a_session_wrote() {
        let note = |state: &str| format!("---\nthread: 一條: 線 \nstate: {state}\nauthor: s-1\n---\nbody\n");
        assert_eq!(open_thread_of(&note("open"), "s-1").unwrap().as_deref(), Some("一條: 線"));
        assert_eq!(open_thread_of(&note("done"), "s-1"), Ok(None));
        assert_eq!(open_thread_of(&note("open"), "s-2"), Ok(None));
        assert_eq!(open_thread_of("author: s-1\n", "s-1"), Ok(None));
    }

    #[test]
    fn git_bash_is_only_used_where_it_is() {
        let programs = std::env::temp_dir().join(format!("acg-hook-{}", std::process::id()));
        assert_eq!(git_bash(&programs), Err(Unsure));
        let bash = programs.join("Git").join("bin").join("bash.exe");
        fs::create_dir_all(bash.parent().unwrap()).unwrap();
        fs::write(&bash, b"").unwrap();
        assert_eq!(git_bash(&programs), Ok(bash.into()));
        fs::remove_dir_all(&programs).unwrap();
    }

    #[test]
    fn quotes_paths_for_json() {
        let path = "C:\\a \"b\"\n中";
        assert_eq!(json::parse(&quoted(path)).unwrap().text(), Some(path));
    }
}
