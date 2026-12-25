//! Answers the hooks that fire on every prompt and tool call without
//! starting Python, when there is nothing for them to do.
//!
//! Almost every call ends in silence: the command breaks no rule, the
//! commit subject is fine, the context is not full. Starting the packaged
//! Python to find that out costs far more than finding it out. This
//! program works the answer out itself, and:
//!
//! - when the Python hook would certainly print nothing, change nothing
//!   and exit 0, it does the same and ends;
//! - in every other case, including anything it is not sure it reads the
//!   way Python does, it runs the `ai-config` beside it with the same
//!   arguments and input, and passes its output and exit code through.
//!
//! The status line (`statusline.rs`) is the exception: it always has work, so
//! that work is done here, and only what it cannot read for sure goes on.
//!
//! For the hooks `ai_config/` stays the one place that blocks, words a
//! message or writes state. A mistake towards "not sure" costs time; a mistake
//! towards "nothing to do" would let a ruled-out command run, which is
//! what `tests/test_hook_gate.py` checks against the Python functions.

mod commit;
mod guard;
mod handoff;
mod json;
mod pyre;
mod sha256;
mod shell;
mod statusline;
mod text;

use std::ffi::OsString;
use std::io::{Read, Write};
use std::panic;
use std::path::PathBuf;
use std::process::{self, Command, Stdio};

#[cfg(windows)]
const EXECUTABLE: &str = "ai-config.exe";
#[cfg(not(windows))]
const EXECUTABLE: &str = "ai-config";

/// The Python side stops at this many characters; past it, let it decide.
const MAX_INPUT: usize = 4 * 1024 * 1024;

/// Raised where this program cannot tell what Python would do.
#[derive(Debug, PartialEq, Clone, Copy)]
pub struct Unsure;

pub type Sure<T> = Result<T, Unsure>;

/// What to print instead of starting Python; nothing at all for a hook that has nothing to do.
fn answer(arguments: &[OsString], input: &[u8]) -> Sure<Vec<u8>> {
    let Some((hook, rest)) = arguments.split_first() else {
        return Err(Unsure);
    };
    if input.len() > MAX_INPUT {
        return Err(Unsure);
    }
    let input = std::str::from_utf8(input).map_err(|_| Unsure)?;
    let nothing_to_do = match hook.to_str() {
        Some("__handoff-statusline") => return statusline::run(rest, input),
        Some("__command-guard") => guard::nothing_to_do(rest, input)?,
        Some("__commit-style") => commit::nothing_to_do(rest, input)?,
        Some("__handoff-reminder") => handoff::nothing_to_do(rest, input)?,
        _ => false,
    };
    if nothing_to_do { Ok(Vec::new()) } else { Err(Unsure) }
}

fn main() {
    let arguments: Vec<OsString> = std::env::args_os().skip(1).collect();
    let mut input = Vec::new();
    let read = std::io::stdin().read_to_end(&mut input).is_ok();
    // 判斷途中 panic 也算「不確定」,交給 Python;訊息不印,免得變成 hook 的輸出
    panic::set_hook(Box::new(|_| {}));
    if read {
        if let Ok(Ok(shown)) = panic::catch_unwind(|| answer(&arguments, &input)) {
            let _ = std::io::stdout().write_all(&shown);
            return;
        }
    }
    process::exit(hand_over(&arguments, &input));
}

/// The `ai-config` of the same version: both live in `versions/<v>/app/`.
fn python_side() -> Option<PathBuf> {
    let here = std::env::current_exe().ok()?;
    // macOS 回報的是連結本身,要解開才找得到同一版的主程式
    let beside = std::fs::canonicalize(&here).unwrap_or(here).with_file_name(EXECUTABLE);
    beside.is_file().then_some(beside)
}

fn hand_over(arguments: &[OsString], input: &[u8]) -> i32 {
    let Some(executable) = python_side() else {
        eprintln!("acg-hook: 旁邊沒有 {EXECUTABLE},這次的檢查沒有執行");
        return 1;
    };
    let started = Command::new(&executable).args(arguments).stdin(Stdio::piped()).spawn();
    let mut child = match started {
        Ok(child) => child,
        Err(error) => {
            eprintln!("acg-hook: 無法執行 {}:{error}", executable.display());
            return 1;
        }
    };
    if let Some(mut stdin) = child.stdin.take() {
        // 對方不讀就結束時管線會斷;它的結束碼才是答案
        let _ = stdin.write_all(input);
    }
    match child.wait() {
        // 被訊號結束沒有結束碼;1 是「hook 出錯」,不會擋住指令
        Ok(status) => status.code().unwrap_or(1),
        Err(_) => 1,
    }
}
