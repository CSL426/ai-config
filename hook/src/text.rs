//! Python's idea of whitespace, word characters and digits.

use crate::{Sure, Unsure};

/// `str.isspace`, which also counts the four ASCII separators Rust leaves out.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// `\d` for a str pattern: every Unicode decimal digit.
pub fn is_digit(c: char) -> Sure<bool> {
    if c.is_ascii() {
        Ok(c.is_ascii_digit())
    } else if c.is_numeric() {
        Err(Unsure)
    } else {
        Ok(false)
    }
}

/// `\w` for a str pattern: `str.isalnum` or an underscore.
///
/// Rust's test is wider (it takes combining marks), so only ranges where
/// the two are known to agree get an answer.
pub fn is_word(c: char) -> Sure<bool> {
    if c.is_ascii() {
        return Ok(c.is_ascii_alphanumeric() || c == '_');
    }
    if !c.is_alphanumeric() {
        return Ok(false);
    }
    match c {
        '\u{3400}'..='\u{4dbf}' | '\u{4e00}'..='\u{9fff}' => Ok(true),
        '\u{3041}'..='\u{3096}' | '\u{30a1}'..='\u{30fa}' | '\u{ac00}'..='\u{d7a3}' => Ok(true),
        '\u{c0}'..='\u{ff}' => Ok(true),
        _ => Err(Unsure),
    }
}

/// `str.splitlines()[0]`; None for an empty string, where Python raises.
pub fn first_line(text: &str) -> Option<&str> {
    let ends = |c: char| {
        matches!(c, '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}')
    };
    if text.is_empty() {
        None
    } else {
        text.split(ends).next()
    }
}
