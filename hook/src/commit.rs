//! `__commit-style`: is this a `git commit` whose subject is not fine?
//!
//! Mirrors `ai_config/commit_style.py`.

use std::ffi::OsString;

use crate::json::{self, Value};
use crate::pyre::{Flags, Pattern};
use crate::text::{first_line, strip};
use crate::{shell, Sure, Unsure};

const MAX_SUBJECT: usize = 72;
const SUBJECT: &str =
    r"^(?:feat|fix|refactor|docs|test|chore|perf|ci)(?:\([a-z0-9._-]+(?:,[a-z0-9._-]+)*\))?: .+";
const HEREDOC: &str = r#"<<-?\s*(['\"]?)(\w+)\1\s*\n(.*?)\n\s*\2\s*$"#;

pub fn nothing_to_do(arguments: &[OsString], input: &str) -> Sure<bool> {
    if !arguments.is_empty() {
        return Ok(true);
    }
    let payload = json::parse(input)?;
    if payload.get("tool_name").and_then(Value::text) != Some("Bash") {
        return Ok(true);
    }
    let command = match payload.get("tool_input") {
        Some(tool_input) if tool_input.is_object() => tool_input.get("command").and_then(Value::text),
        Some(tool_input) if tool_input.truthy() => return Err(Unsure),
        _ => None,
    };
    let Some(command) = command else {
        return Ok(true);
    };
    match subject(command)? {
        Some(subject) => is_fine(&subject),
        None => Ok(true),
    }
}

fn is_fine(subject: &str) -> Sure<bool> {
    let text: Vec<char> = subject.chars().collect();
    let shaped = Pattern::new(SUBJECT, Flags::default())?.at_start(&text)?.is_some();
    Ok(shaped && text.len() <= MAX_SUBJECT && !subject.ends_with('.'))
}

/// The subject of a `git commit`, or None when this is not one to judge.
fn subject(command: &str) -> Sure<Option<String>> {
    let Ok(words) = shell::split(command) else {
        return Ok(None);
    };
    let mut rest = words.iter().map(String::as_str).skip_while(|word| *word != "git").skip(1).peekable();
    while let Some(option) = rest.next_if(|word| word.starts_with('-')) {
        if matches!(option, "-C" | "-c") {
            rest.next();
        }
    }
    if rest.next() != Some("commit") {
        return Ok(None);
    }
    let flags: Vec<&str> = rest.collect();
    if flags.iter().any(|f| matches!(*f, "-F" | "--file" | "-t" | "--template" | "--squash" | "--fixup")) {
        return Ok(None);
    }
    if flags.contains(&"--amend") && !flags.iter().any(|f| f.starts_with("-m") || f.starts_with("--message")) {
        return Ok(None);
    }
    for (index, flag) in flags.iter().enumerate() {
        let message = if matches!(*flag, "-m" | "--message") {
            flags.get(index + 1).copied()
        } else if let Some(value) = flag.strip_prefix("--message=") {
            Some(value)
        } else {
            flag.strip_prefix("-m")
        };
        if let Some(message) = message {
            return literal(message, command);
        }
    }
    Ok(None)
}

/// The message's real first line, or None when it cannot be read.
fn literal(message: &str, command: &str) -> Sure<Option<String>> {
    if message.contains("$(") || message.contains('`') {
        let text: Vec<char> = command.chars().collect();
        let flags = Flags { multiline: true, dot_all: true, ..Flags::default() };
        let Some(found) = Pattern::new(HEREDOC, flags)?.search(&text, 0)? else {
            return Ok(None);
        };
        let (start, end) = found.group(3).ok_or(Unsure)?;
        let body: String = text[start..end].iter().collect();
        return first_line(strip(&body)).map(|line| Some(strip(line).to_string())).ok_or(Unsure);
    }
    if message.contains('$') {
        return Ok(None);
    }
    first_line(message).map(|line| Some(strip(line).to_string())).ok_or(Unsure)
}
