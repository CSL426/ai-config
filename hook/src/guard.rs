//! `__command-guard`: does a rule's pattern match any command about to run?
//!
//! Mirrors the reading half of `ai_config/command_guard.py`. A pattern that
//! matches is always handed over, even when `when_file` or `when_running`
//! would let the command through: those look at the disk and at other
//! processes, and Python does that.

use std::ffi::OsString;
use std::fs;
use std::io::ErrorKind;
use std::path::Path;

use crate::json::{self, Value};
use crate::pyre::{Flags, Pattern};
use crate::text::strip;
use crate::{shell, Sure, Unsure};

const SEPARATORS: &str = ";&|()\n";
const ASSIGNMENT: &str = r"^[A-Za-z_][A-Za-z0-9_]*=";
const REDIRECTION: &str = r"^\d*(?:[<>]|&>)";
const BARE_REDIRECTION: &str = r"^\d*(?:[<>]{1,2}|&>{1,2}|>&)$";
const AMPERSAND_REDIRECTION: &str = r"\d*>&(?:\d+|-)|&>>?";
const HEREDOC_START: &str = r#"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1"#;

const KEYWORDS: &[&str] = &["if", "then", "else", "elif", "do", "while", "until", "{"];
const WRAPPERS: &[&str] = &[
    "env", "command", "exec", "time", "nohup", "sudo", "nice", "!", "timeout", "stdbuf", "setsid", "ionice", "flock",
];
const WRAPPER_OPERAND: &[&str] = &["timeout", "flock"];

fn query_options(wrapper: &str) -> &'static [&'static str] {
    match wrapper {
        "command" => &["-v", "-V"],
        "sudo" => &["-l", "-v", "-k", "-K"],
        _ => &[],
    }
}

fn wrapper_values(wrapper: &str) -> &'static [&'static str] {
    match wrapper {
        "sudo" => &["-u", "-g", "-C", "-D", "-h", "-p", "-U"],
        "env" => &["-u", "-C", "-S"],
        "nice" => &["-n"],
        "ionice" => &["-c", "-n", "-p"],
        "timeout" => &["-s", "-k", "--signal", "--kill-after"],
        _ => &[],
    }
}

pub fn nothing_to_do(arguments: &[OsString], input: &str) -> Sure<bool> {
    let [data_dir] = arguments else {
        return Ok(true);
    };
    let payload = json::parse(input)?;
    let tool = payload.get("tool_name").and_then(Value::text);
    let tool_input = payload.get("tool_input").filter(|value| value.is_object());
    match tool {
        Some("Agent" | "Task") => match (tool_input, rules_file(data_dir)?) {
            (Some(launch), Some(document)) => launch_is_allowed(launch, &document),
            _ => Ok(true),
        },
        Some("Bash") => {
            let command = tool_input.and_then(|value| value.get("command")).and_then(Value::text);
            let has_cwd = payload.get("cwd").and_then(Value::text).is_some_and(|cwd| !cwd.is_empty());
            match command.filter(|_| has_cwd) {
                Some(command) => match rules_file(data_dir)? {
                    Some(document) => command_is_allowed(command, &document),
                    None => Ok(true),
                },
                None => Ok(true),
            }
        }
        _ => Ok(true),
    }
}

/// The rules document, or None when this machine has no rules file.
fn rules_file(data_dir: &OsString) -> Sure<Option<Value>> {
    let path = Path::new(data_dir).join("claude").join("command-guard.json");
    match fs::read_to_string(path) {
        Ok(text) => json::parse(text.strip_prefix('\u{feff}').unwrap_or(&text)).map(Some),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
        Err(_) => Err(Unsure),
    }
}

/// A field that must hold a non-empty string; a rule without it is broken,
/// and Python reports broken rules.
fn required<'a>(entry: &'a Value, field: &str) -> Sure<&'a str> {
    entry.get(field).and_then(Value::text).filter(|text| !text.is_empty()).ok_or(Unsure)
}

fn chars(text: &str) -> Vec<char> {
    text.chars().collect()
}

// ─── Bash commands ─────────────────────────────────────────────────────

fn command_is_allowed(command: &str, document: &Value) -> Sure<bool> {
    let entries = document.get("rules").and_then(Value::list).ok_or(Unsure)?;
    let mut patterns = Vec::new();
    for entry in entries {
        required(entry, "reason")?;
        patterns.push(Pattern::new(required(entry, "command")?, Flags::default())?);
        // 條件寫錯的規則也要由 Python 說出來;只有最平常的寫法在這裡放行
        for (field, plain) in [("when_file", plain_name as fn(&str) -> bool), ("when_running", |text| {
            Pattern::new(text, Flags::default()).is_ok()
        })] {
            match entry.get(field) {
                None => {}
                Some(Value::Text(text)) if text.is_empty() || plain(text) => {}
                Some(_) => return Err(Unsure),
            }
        }
    }
    let reader = Reader::new()?;
    for words in reader.simple_commands(command)? {
        let effective = reader.effective(&words)?;
        let Some(head) = effective.first() else {
            continue;
        };
        if head == "cd" && effective.len() <= 2 {
            continue;
        }
        let text = chars(&effective.join(" "));
        for pattern in &patterns {
            if pattern.at_start(&text)?.is_some() {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

/// A file name with no directory in it.
fn plain_name(name: &str) -> bool {
    name != ".." && !name.contains(['/', '\\', ':', '\0'])
}

struct Reader {
    assignment: Pattern,
    redirection: Pattern,
    bare_redirection: Pattern,
    ampersand_redirection: Pattern,
    heredoc_start: Pattern,
}

impl Reader {
    fn new() -> Sure<Reader> {
        let pattern = |text| Pattern::new(text, Flags::default());
        Ok(Reader {
            assignment: pattern(ASSIGNMENT)?,
            redirection: pattern(REDIRECTION)?,
            bare_redirection: pattern(BARE_REDIRECTION)?,
            ampersand_redirection: pattern(AMPERSAND_REDIRECTION)?,
            heredoc_start: pattern(HEREDOC_START)?,
        })
    }

    fn without_heredoc_bodies(&self, command: &str) -> Sure<String> {
        let mut kept = Vec::new();
        let mut waiting: Vec<String> = Vec::new();
        for line in command.split('\n') {
            if let Some(end) = waiting.first() {
                if strip(line) == end {
                    waiting.remove(0);
                }
                continue;
            }
            kept.push(line);
            if !line.contains("<<") {
                continue;
            }
            let text = chars(line);
            let mut at = 0;
            while let Some(found) = self.heredoc_start.search(&text, at)? {
                let (start, end) = found.group(2).ok_or(Unsure)?;
                waiting.push(text[start..end].iter().collect());
                at = found.end;
            }
        }
        Ok(kept.join("\n"))
    }

    fn simple_commands(&self, command: &str) -> Sure<Vec<Vec<String>>> {
        let text = self.without_heredoc_bodies(command)?.replace("\\\n", " ");
        let text = self.without_ampersand_redirections(&text)?;
        // 引號沒收好的指令讀不懂,Python 那邊一樣放行
        let Ok(tokens) = shell::split_commands(&text, SEPARATORS) else {
            return Ok(Vec::new());
        };
        let mut found = Vec::new();
        let mut words = Vec::new();
        for token in tokens {
            if !token.is_empty() && token.chars().all(|c| SEPARATORS.contains(c)) {
                found.push(std::mem::take(&mut words));
            } else {
                words.push(token);
            }
        }
        found.push(words);
        Ok(found)
    }

    fn without_ampersand_redirections(&self, text: &str) -> Sure<String> {
        if !text.contains(">&") && !text.contains("&>") {
            return Ok(text.to_string());
        }
        let text = chars(text);
        let mut out = String::new();
        let mut at = 0;
        while let Some(found) = self.ampersand_redirection.search(&text, at)? {
            out.extend(&text[at..found.start]);
            out.push(' ');
            at = found.end;
        }
        out.extend(&text[at..]);
        Ok(out)
    }

    /// The words from the command actually being run onward.
    fn effective(&self, words: &[String]) -> Sure<Vec<String>> {
        let mut rest = words.iter().map(String::as_str).peekable();
        while let Some(&head) = rest.peek() {
            let text = chars(head);
            if self.assignment.at_start(&text)?.is_some()
                || self.redirection.at_start(&text)?.is_some()
                || KEYWORDS.contains(&head)
            {
                rest.next();
                if self.bare_redirection.at_start(&text)?.is_some() {
                    rest.next();
                }
                continue;
            }
            if !WRAPPERS.contains(&head) {
                break;
            }
            rest.next();
            while let Some(option) = rest.next_if(|word| word.starts_with('-')) {
                if query_options(head).contains(&option) {
                    return Ok(Vec::new());
                }
                if wrapper_values(head).contains(&option) {
                    rest.next();
                }
            }
            if WRAPPER_OPERAND.contains(&head) {
                rest.next();
            }
        }
        let mut rest: Vec<String> = rest.map(str::to_string).collect();
        if let Some(head) = rest.first_mut() {
            let name = head.rsplit(['\\', '/']).next().unwrap_or_default().to_string();
            *head = name;
        }
        Ok(rest)
    }
}

// ─── subagents ─────────────────────────────────────────────────────────

fn launch_is_allowed(launch: &Value, document: &Value) -> Sure<bool> {
    let flags = Flags { ignore_case: true, ..Flags::default() };
    if !document.is_object() {
        return Err(Unsure);
    }
    let entries = match document.get("agent_rules") {
        None => return Ok(true),
        Some(value) => value.list().ok_or(Unsure)?,
    };
    let field = |name| launch.get(name).and_then(Value::text);
    let matches = |pattern: &str, value: Option<&str>| -> Sure<bool> {
        let pattern = Pattern::new(pattern, flags)?;
        match value {
            Some(value) => Ok(pattern.search(&chars(value), 0)?.is_some()),
            None => Ok(false),
        }
    };
    let mut allowed = true;
    for entry in entries {
        required(entry, "reason")?;
        if entry.get("subagent_type").is_some() {
            let kind = required(entry, "subagent_type")?;
            if ["description", "require_model", "allow_subagent_types"].iter().any(|f| entry.get(f).is_some()) {
                return Err(Unsure);
            }
            let applies = match entry.get("when_env") {
                None => true,
                Some(_) => {
                    let name = required(entry, "when_env")?;
                    if name.starts_with(|c: char| c.is_ascii_digit())
                        || !name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
                    {
                        return Err(Unsure);
                    }
                    std::env::var_os(name).is_some_and(|value| !value.is_empty())
                }
            };
            allowed &= !(matches(kind, field("subagent_type"))? && applies);
        } else {
            if entry.get("when_env").is_some() {
                return Err(Unsure);
            }
            let models = names(entry.get("require_model"))?;
            let types = match entry.get("allow_subagent_types") {
                None => vec!["fork"],
                types => names(types)?,
            };
            let excused = field("subagent_type").is_some_and(|kind| types.contains(&kind))
                || field("model").is_some_and(|model| models.contains(&model));
            allowed &= !matches(required(entry, "description")?, field("description"))? || excused;
        }
    }
    Ok(allowed)
}

fn names(value: Option<&Value>) -> Sure<Vec<&str>> {
    let items = value.and_then(Value::list).ok_or(Unsure)?;
    items.iter().map(|item| item.text().filter(|text| !text.is_empty()).ok_or(Unsure)).collect()
}
