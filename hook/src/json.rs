//! A strict JSON reader.
//!
//! Python's accepts a little more (NaN, lone surrogates, deeper nesting);
//! those come back as [`Unsure`] so Python reads them itself.

use crate::{Sure, Unsure};

const MAX_DEPTH: usize = 100;

#[derive(Debug, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Number { value: f64, integer: bool },
    Text(String),
    List(Vec<Value>),
    Object(Vec<(String, Value)>),
}

impl Value {
    /// A repeated key keeps its last value, as in Python.
    pub fn get(&self, key: &str) -> Option<&Value> {
        match self {
            Value::Object(entries) => entries.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn text(&self) -> Option<&str> {
        match self {
            Value::Text(text) => Some(text),
            _ => None,
        }
    }

    pub fn list(&self) -> Option<&[Value]> {
        match self {
            Value::List(items) => Some(items),
            _ => None,
        }
    }

    pub fn is_object(&self) -> bool {
        matches!(self, Value::Object(_))
    }

    /// Python's `bool(value)`.
    pub fn truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(value) => *value,
            Value::Number { value, .. } => *value != 0.0,
            Value::Text(text) => !text.is_empty(),
            Value::List(items) => !items.is_empty(),
            Value::Object(entries) => !entries.is_empty(),
        }
    }
}

pub fn parse(text: &str) -> Sure<Value> {
    let mut reader = Reader { bytes: text.as_bytes(), text, at: 0 };
    reader.blank();
    let value = reader.value(0)?;
    reader.blank();
    if reader.at == reader.bytes.len() {
        Ok(value)
    } else {
        Err(Unsure)
    }
}

struct Reader<'a> {
    bytes: &'a [u8],
    text: &'a str,
    at: usize,
}

impl Reader<'_> {
    fn blank(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.at += 1;
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.at).copied()
    }

    fn take(&mut self, byte: u8) -> Sure<()> {
        if self.peek() == Some(byte) {
            self.at += 1;
            Ok(())
        } else {
            Err(Unsure)
        }
    }

    fn word(&mut self, word: &str, value: Value) -> Sure<Value> {
        if self.bytes[self.at..].starts_with(word.as_bytes()) {
            self.at += word.len();
            Ok(value)
        } else {
            Err(Unsure)
        }
    }

    fn value(&mut self, depth: usize) -> Sure<Value> {
        if depth > MAX_DEPTH {
            return Err(Unsure);
        }
        match self.peek() {
            Some(b'n') => self.word("null", Value::Null),
            Some(b't') => self.word("true", Value::Bool(true)),
            Some(b'f') => self.word("false", Value::Bool(false)),
            Some(b'"') => self.string().map(Value::Text),
            Some(b'[') => self.array(depth),
            Some(b'{') => self.object(depth),
            _ => self.number(),
        }
    }

    fn array(&mut self, depth: usize) -> Sure<Value> {
        self.take(b'[')?;
        self.blank();
        let mut items = Vec::new();
        if self.take(b']').is_ok() {
            return Ok(Value::List(items));
        }
        loop {
            self.blank();
            items.push(self.value(depth + 1)?);
            self.blank();
            if self.take(b',').is_err() {
                self.take(b']')?;
                return Ok(Value::List(items));
            }
        }
    }

    fn object(&mut self, depth: usize) -> Sure<Value> {
        self.take(b'{')?;
        self.blank();
        let mut entries = Vec::new();
        if self.take(b'}').is_ok() {
            return Ok(Value::Object(entries));
        }
        loop {
            self.blank();
            let key = self.string()?;
            self.blank();
            self.take(b':')?;
            self.blank();
            entries.push((key, self.value(depth + 1)?));
            self.blank();
            if self.take(b',').is_err() {
                self.take(b'}')?;
                return Ok(Value::Object(entries));
            }
        }
    }

    fn string(&mut self) -> Sure<String> {
        self.take(b'"')?;
        let mut out = String::new();
        loop {
            let start = self.at;
            while !matches!(self.peek(), None | Some(b'"' | b'\\' | 0..=0x1f)) {
                self.at += 1;
            }
            // 停下來的位元組都是 ASCII,一定落在字元邊界上
            out.push_str(&self.text[start..self.at]);
            match self.peek() {
                Some(b'"') => {
                    self.at += 1;
                    return Ok(out);
                }
                Some(b'\\') => {
                    self.at += 1;
                    out.push(self.escape()?);
                }
                _ => return Err(Unsure),
            }
        }
    }

    fn escape(&mut self) -> Sure<char> {
        let byte = self.peek().ok_or(Unsure)?;
        self.at += 1;
        Ok(match byte {
            b'"' | b'\\' | b'/' => char::from(byte),
            b'b' => '\u{8}',
            b'f' => '\u{c}',
            b'n' => '\n',
            b'r' => '\r',
            b't' => '\t',
            b'u' => {
                let first = self.hex()?;
                if !(0xd800..0xe000).contains(&first) {
                    return char::from_u32(first).ok_or(Unsure);
                }
                self.take(b'\\')?;
                self.take(b'u')?;
                let second = self.hex()?;
                if !(0xd800..0xdc00).contains(&first) || !(0xdc00..0xe000).contains(&second) {
                    return Err(Unsure);
                }
                char::from_u32(0x10000 + ((first - 0xd800) << 10) + (second - 0xdc00)).ok_or(Unsure)?
            }
            _ => return Err(Unsure),
        })
    }

    fn hex(&mut self) -> Sure<u32> {
        let digits = self.bytes.get(self.at..self.at + 4).ok_or(Unsure)?;
        if !digits.iter().all(u8::is_ascii_hexdigit) {
            return Err(Unsure);
        }
        let text = std::str::from_utf8(digits).map_err(|_| Unsure)?;
        self.at += 4;
        u32::from_str_radix(text, 16).map_err(|_| Unsure)
    }

    fn digits(&mut self) -> usize {
        let start = self.at;
        while matches!(self.peek(), Some(b'0'..=b'9')) {
            self.at += 1;
        }
        self.at - start
    }

    fn number(&mut self) -> Sure<Value> {
        let start = self.at;
        let _ = self.take(b'-');
        let first = self.peek();
        let whole = self.digits();
        if whole == 0 || (first == Some(b'0') && whole > 1) {
            return Err(Unsure);
        }
        // Python 不把這麼長的整數讀成數字(sys.get_int_max_str_digits)
        if whole > 4300 {
            return Err(Unsure);
        }
        let mut integer = true;
        if self.take(b'.').is_ok() {
            integer = false;
            if self.digits() == 0 {
                return Err(Unsure);
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.at += 1;
            integer = false;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.at += 1;
            }
            if self.digits() == 0 {
                return Err(Unsure);
            }
        }
        let value = self.text[start..self.at].parse().map_err(|_| Unsure)?;
        Ok(Value::Number { value, integer })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_what_a_hook_payload_holds() {
        let value = parse(r#" {"a": [1, -2.5e1, true, null], "b": "\u4e2d\ud83d\ude00\n中", "a": {}} "#).unwrap();
        assert_eq!(value.get("b").unwrap().text(), Some("中😀\n中"));
        assert!(value.get("a").unwrap().is_object());
    }

    #[test]
    fn leaves_everything_odd_to_python() {
        for text in [
            "", "NaN", "01", "1.", "[1,]", "{\"a\"}", "\"\\ud800\"", "\"\n\"", "\"\\x\"", "1 2", "\u{feff}{}",
            &"[".repeat(200),
        ] {
            assert_eq!(parse(text), Err(Unsure), "{text:?}");
        }
    }
}
