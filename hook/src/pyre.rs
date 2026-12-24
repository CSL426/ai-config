//! The part of Python's `re` that hook rules use, matched the same way.
//!
//! A backtracking matcher, because the rules are written for one: they may
//! use lookarounds, lazy repeats and backreferences. Syntax it does not
//! cover, a character whose class it is unsure of, and a match that takes
//! too many steps all come back as [`Unsure`].

use crate::text::{is_digit, is_space, is_word};
use crate::{Sure, Unsure};

const MAX_STEPS: usize = 2_000_000;
const MAX_DEPTH: usize = 600;
const MAX_NESTING: usize = 20;
const MAX_COUNT: usize = 1000;

#[derive(Default, Clone, Copy)]
pub struct Flags {
    pub ignore_case: bool,
    pub multiline: bool,
    pub dot_all: bool,
}

#[derive(Clone, Copy)]
enum Class {
    Digit,
    Space,
    Word,
}

enum Item {
    One(char),
    Range(char, char),
    Class(Class, bool),
}

enum Node {
    Char(char),
    Any,
    Set { negated: bool, items: Vec<Item> },
    Start,
    TextStart,
    End,
    TextEnd,
    Boundary(bool),
    Group(Option<usize>, Vec<Vec<Node>>),
    Look { behind: Option<usize>, negated: bool, alternatives: Vec<Vec<Node>> },
    Repeat { node: Box<Node>, min: usize, max: usize, greedy: bool },
    Back(usize),
}

pub struct Pattern {
    alternatives: Vec<Vec<Node>>,
    groups: usize,
    flags: Flags,
}

pub struct Found {
    pub start: usize,
    pub end: usize,
    groups: Vec<Option<(usize, usize)>>,
}

impl Found {
    /// Where a group matched, in characters.
    pub fn group(&self, number: usize) -> Option<(usize, usize)> {
        self.groups[number]
    }
}

// ─── parsing ───────────────────────────────────────────────────────────

struct Parser {
    text: Vec<char>,
    at: usize,
    flags: Flags,
    groups: usize,
    closed: Vec<bool>,
    names: Vec<String>,
    has_back: bool,
    /// A capture inside a lookaround or a repeat: what it holds afterwards
    /// is subtle, and only matters when something refers back to it.
    subtle_capture: bool,
    guarded: usize,
}

impl Pattern {
    pub fn new(pattern: &str, flags: Flags) -> Sure<Pattern> {
        let mut parser = Parser {
            text: pattern.chars().collect(),
            at: 0,
            flags,
            groups: 0,
            closed: vec![true],
            names: Vec::new(),
            has_back: false,
            subtle_capture: false,
            guarded: 0,
        };
        if pattern.starts_with("(?i)") {
            parser.at = 4;
            parser.flags.ignore_case = true;
        }
        let alternatives = parser.alternatives(0)?;
        if parser.at != parser.text.len() || (parser.has_back && parser.subtle_capture) {
            return Err(Unsure);
        }
        Ok(Pattern { alternatives, groups: parser.groups, flags: parser.flags })
    }
}

fn is_meta(c: char) -> bool {
    matches!(c, '\\' | '.' | '^' | '$' | '*' | '+' | '?' | '{' | '[' | '|' | '(' | ')')
}

impl Parser {
    fn peek(&self) -> Option<char> {
        self.text.get(self.at).copied()
    }

    fn next(&mut self) -> Sure<char> {
        let c = self.peek().ok_or(Unsure)?;
        self.at += 1;
        Ok(c)
    }

    fn eat(&mut self, text: &str) -> bool {
        let wanted: Vec<char> = text.chars().collect();
        let found = self.text[self.at..].starts_with(&wanted);
        if found {
            self.at += wanted.len();
        }
        found
    }

    fn alternatives(&mut self, depth: usize) -> Sure<Vec<Vec<Node>>> {
        if depth > MAX_NESTING {
            return Err(Unsure);
        }
        let mut all = vec![Vec::new()];
        while let Some(c) = self.peek() {
            match c {
                ')' => break,
                '|' => {
                    self.at += 1;
                    all.push(Vec::new());
                }
                _ => {
                    // 重複裡面的擷取群組要先知道:解析完一個 atom 才看得到後面的量詞
                    let captures = self.groups;
                    let atom = self.atom(depth)?;
                    let node = self.quantified(atom, captures)?;
                    all.last_mut().ok_or(Unsure)?.push(node);
                }
            }
        }
        Ok(all)
    }

    fn atom(&mut self, depth: usize) -> Sure<Node> {
        match self.next()? {
            '.' => Ok(Node::Any),
            '^' => Ok(Node::Start),
            '$' => Ok(Node::End),
            '[' => self.set(),
            '(' => self.group(depth),
            '\\' => self.escape(),
            c if is_meta(c) => Err(Unsure),
            c => self.literal(c),
        }
    }

    /// Case folding is only settled for ASCII, and for characters without case.
    fn literal(&self, c: char) -> Sure<Node> {
        self.foldable(c)?;
        Ok(Node::Char(if self.flags.ignore_case { c.to_ascii_lowercase() } else { c }))
    }

    fn foldable(&self, c: char) -> Sure<()> {
        if self.flags.ignore_case && !caseless_or_ascii(c) {
            return Err(Unsure);
        }
        Ok(())
    }

    fn quantified(&mut self, atom: Node, captures_before: usize) -> Sure<Node> {
        let quantifier = self.peek();
        if !matches!(quantifier, Some('*' | '+' | '?' | '{')) {
            return Ok(atom);
        }
        self.at += 1;
        let (min, max) = match quantifier {
            Some('*') => (0, usize::MAX),
            Some('+') => (1, usize::MAX),
            Some('?') => (0, 1),
            _ => self.counts()?,
        };
        let greedy = !self.eat("?");
        // 連著的量詞在 Python 是錯誤或「不回溯」的寫法
        if matches!(self.peek(), Some('*' | '+' | '?' | '{')) {
            return Err(Unsure);
        }
        // 對位置斷言重複、或內容可能是空的重複,停下來的條件各家不同
        if width(std::slice::from_ref(&atom)).0 == 0 {
            return Err(Unsure);
        }
        if self.groups > captures_before {
            self.subtle_capture = true;
        }
        Ok(Node::Repeat { node: Box::new(atom), min, max, greedy })
    }

    /// `m}`, `m,}`, `,n}` or `m,n}`; a literal `{` is left to Python.
    fn counts(&mut self) -> Sure<(usize, usize)> {
        let low = self.count()?;
        let (min, max) = if self.eat(",") {
            let high = self.count()?;
            if low.is_none() && high.is_none() {
                return Err(Unsure);
            }
            (low.unwrap_or(0), high.unwrap_or(usize::MAX))
        } else {
            let exact = low.ok_or(Unsure)?;
            (exact, exact)
        };
        if !self.eat("}") || min > max {
            return Err(Unsure);
        }
        Ok((min, max))
    }

    fn count(&mut self) -> Sure<Option<usize>> {
        let start = self.at;
        let mut value = 0;
        while let Some(digit) = self.peek().filter(char::is_ascii_digit) {
            value = value * 10 + digit as usize - '0' as usize;
            if value > MAX_COUNT {
                return Err(Unsure);
            }
            self.at += 1;
        }
        Ok((self.at > start).then_some(value))
    }

    fn group(&mut self, depth: usize) -> Sure<Node> {
        let mut capture = None;
        let mut look = None;
        if self.eat("?") {
            if self.eat(":") {
            } else if self.eat("=") {
                look = Some((false, false));
            } else if self.eat("!") {
                look = Some((false, true));
            } else if self.eat("<=") {
                look = Some((true, false));
            } else if self.eat("<!") {
                look = Some((true, true));
            } else if self.eat("P<") {
                let mut name = String::new();
                loop {
                    match self.next()? {
                        '>' => break,
                        c if c.is_ascii_alphabetic() || c == '_' || (c.is_ascii_digit() && !name.is_empty()) => {
                            name.push(c);
                        }
                        _ => return Err(Unsure),
                    }
                }
                if name.is_empty() || self.names.contains(&name) {
                    return Err(Unsure);
                }
                self.names.push(name);
                capture = Some(());
            } else {
                return Err(Unsure);
            }
        } else {
            capture = Some(());
        }
        let number = capture.map(|()| {
            self.groups += 1;
            self.closed.push(false);
            self.subtle_capture |= self.guarded > 0;
            self.groups
        });
        self.guarded += usize::from(look.is_some());
        let alternatives = self.alternatives(depth + 1)?;
        self.guarded -= usize::from(look.is_some());
        if !self.eat(")") {
            return Err(Unsure);
        }
        if let Some(number) = number {
            self.closed[number] = true;
        }
        let Some((behind, negated)) = look else {
            return Ok(Node::Group(number, alternatives));
        };
        let behind = if behind {
            let widths: Vec<_> = alternatives.iter().map(|nodes| width(nodes)).collect();
            let (min, max) = widths[0];
            if min != max || widths.iter().any(|w| *w != (min, max)) {
                return Err(Unsure);
            }
            Some(min)
        } else {
            None
        };
        Ok(Node::Look { behind, negated, alternatives })
    }

    fn escape(&mut self) -> Sure<Node> {
        let c = self.next()?;
        if let Some((class, negated)) = class_of(c) {
            return Ok(Node::Set { negated: false, items: vec![Item::Class(class, negated)] });
        }
        match c {
            'b' => Ok(Node::Boundary(false)),
            'B' => Ok(Node::Boundary(true)),
            'A' => Ok(Node::TextStart),
            'Z' => Ok(Node::TextEnd),
            '1'..='9' => {
                let number = c as usize - '0' as usize;
                // 兩位數可能是八進位;忽略大小寫的回指另有規則
                if self.peek().is_some_and(|next| next.is_ascii_digit())
                    || self.flags.ignore_case
                    || self.closed.get(number) != Some(&true)
                {
                    return Err(Unsure);
                }
                self.has_back = true;
                Ok(Node::Back(number))
            }
            _ => self.literal(escaped_char(c)?),
        }
    }

    fn set(&mut self) -> Sure<Node> {
        let negated = self.eat("^");
        let mut items = Vec::new();
        let mut first = true;
        loop {
            let c = self.next()?;
            if c == ']' && !first {
                return Ok(Node::Set { negated, items });
            }
            first = false;
            // Python 對這些寫法發警告:以後會變成集合運算
            if c == '[' || (matches!(c, '-' | '&' | '~' | '|') && self.peek() == Some(c)) {
                return Err(Unsure);
            }
            let low = if c == '\\' {
                let escaped = self.next()?;
                if let Some((class, negated)) = class_of(escaped) {
                    if self.peek() == Some('-') && self.text.get(self.at + 1) != Some(&']') {
                        return Err(Unsure);
                    }
                    items.push(Item::Class(class, negated));
                    continue;
                }
                escaped_char(escaped)?
            } else {
                c
            };
            self.foldable(low)?;
            if self.peek() == Some('-') && self.text.get(self.at + 1).is_some_and(|next| *next != ']') {
                self.at += 1;
                let high = match self.next()? {
                    '\\' => {
                        let escaped = self.next()?;
                        if class_of(escaped).is_some() {
                            return Err(Unsure);
                        }
                        escaped_char(escaped)?
                    }
                    '[' | '-' => return Err(Unsure),
                    high => high,
                };
                self.foldable(high)?;
                // 跨出 ASCII 的範圍加上忽略大小寫,中間會夾到有大小寫的字
                if high < low || (self.flags.ignore_case && low.is_ascii() != high.is_ascii()) {
                    return Err(Unsure);
                }
                items.push(Item::Range(low, high));
            } else {
                items.push(Item::One(low));
            }
        }
    }
}

fn class_of(c: char) -> Option<(Class, bool)> {
    match c {
        'd' => Some((Class::Digit, false)),
        'D' => Some((Class::Digit, true)),
        's' => Some((Class::Space, false)),
        'S' => Some((Class::Space, true)),
        'w' => Some((Class::Word, false)),
        'W' => Some((Class::Word, true)),
        _ => None,
    }
}

fn escaped_char(c: char) -> Sure<char> {
    match c {
        'n' => Ok('\n'),
        't' => Ok('\t'),
        'r' => Ok('\r'),
        'f' => Ok('\u{c}'),
        'v' => Ok('\u{b}'),
        c if c.is_ascii() && !c.is_ascii_alphanumeric() => Ok(c),
        _ => Err(Unsure),
    }
}

fn caseless_or_ascii(c: char) -> bool {
    c.is_ascii() || (c.to_lowercase().eq([c]) && c.to_uppercase().eq([c]))
}

/// The fewest and most characters these nodes can match.
fn width(nodes: &[Node]) -> (usize, usize) {
    let mut total = (0usize, 0usize);
    for node in nodes {
        let (min, max) = match node {
            Node::Char(_) | Node::Any | Node::Set { .. } => (1, 1),
            Node::Group(_, alternatives) => {
                let widths = alternatives.iter().map(|nodes| width(nodes));
                widths.fold((usize::MAX, 0), |all, one| (all.0.min(one.0), all.1.max(one.1)))
            }
            Node::Repeat { node, min, max, .. } => {
                let one = width(std::slice::from_ref(node));
                (one.0.saturating_mul(*min), one.1.saturating_mul(*max))
            }
            Node::Back(_) => (0, usize::MAX),
            _ => (0, 0),
        };
        total = (total.0.saturating_add(min), total.1.saturating_add(max));
    }
    total
}

// ─── matching ──────────────────────────────────────────────────────────

struct Matcher<'a> {
    text: &'a [char],
    flags: Flags,
    steps: usize,
    depth: usize,
    groups: Vec<Option<(usize, usize)>>,
}

type Then<'k, 'a> = &'k mut dyn FnMut(&mut Matcher<'a>, usize) -> Sure<bool>;

impl Pattern {
    fn run<'a>(&self, matcher: &mut Matcher<'a>, at: usize) -> Sure<Option<Found>> {
        let mut end = None;
        matcher.groups = vec![None; self.groups + 1];
        for nodes in &self.alternatives {
            if matcher.nodes(nodes, at, &mut |_, stop| {
                end = Some(stop);
                Ok(true)
            })? {
                break;
            }
        }
        Ok(end.map(|end| Found { start: at, end, groups: std::mem::take(&mut matcher.groups) }))
    }

    fn matcher<'a>(&self, text: &'a [char]) -> Sure<Matcher<'a>> {
        // 這四個字的大小寫會折回 ASCII 的 i、s、k
        let odd = |c: &char| matches!(c, '\u{130}' | '\u{131}' | '\u{17f}' | '\u{212a}');
        if self.flags.ignore_case && text.iter().any(odd) {
            return Err(Unsure);
        }
        Ok(Matcher { text, flags: self.flags, steps: 0, depth: 0, groups: Vec::new() })
    }

    /// `pattern.match(text)`: anchored at the start only.
    pub fn at_start(&self, text: &[char]) -> Sure<Option<Found>> {
        self.run(&mut self.matcher(text)?, 0)
    }

    /// `pattern.search(text, from)`.
    pub fn search(&self, text: &[char], from: usize) -> Sure<Option<Found>> {
        let mut matcher = self.matcher(text)?;
        for at in from..=text.len() {
            if let Some(found) = self.run(&mut matcher, at)? {
                return Ok(Some(found));
            }
        }
        Ok(None)
    }
}

impl<'a> Matcher<'a> {
    /// Whether one character satisfies a single-character node.
    fn one(&self, node: &Node, at: usize) -> Sure<bool> {
        let Some(&c) = self.text.get(at) else {
            return Ok(false);
        };
        match node {
            Node::Char(wanted) if self.flags.ignore_case => Ok(c.to_ascii_lowercase() == *wanted),
            Node::Char(wanted) => Ok(c == *wanted),
            Node::Any => Ok(self.flags.dot_all || c != '\n'),
            Node::Set { negated, items } => {
                if self.flags.ignore_case && !caseless_or_ascii(c) {
                    return Err(Unsure);
                }
                for item in items {
                    if self.in_item(item, c)? {
                        return Ok(!negated);
                    }
                }
                Ok(*negated)
            }
            _ => Err(Unsure),
        }
    }

    fn in_item(&self, item: &Item, c: char) -> Sure<bool> {
        let fold = self.flags.ignore_case;
        Ok(match item {
            Item::One(one) => *one == c || (fold && one.eq_ignore_ascii_case(&c)),
            Item::Range(low, high) => {
                let within = |c: char| (*low..=*high).contains(&c);
                within(c) || (fold && (within(c.to_ascii_lowercase()) || within(c.to_ascii_uppercase())))
            }
            Item::Class(class, negated) => {
                let member = match class {
                    Class::Digit => is_digit(c)?,
                    Class::Space => is_space(c),
                    Class::Word => is_word(c)?,
                };
                member != *negated
            }
        })
    }

    fn boundary(&self, at: usize) -> Sure<bool> {
        let word = |index: Option<usize>| match index.and_then(|i| self.text.get(i)) {
            Some(&c) => is_word(c),
            None => Ok(false),
        };
        Ok(word(at.checked_sub(1))? != word(Some(at))?)
    }

    fn nodes(&mut self, nodes: &[Node], at: usize, then: Then<'_, 'a>) -> Sure<bool> {
        self.depth += 1;
        let result = if self.depth > MAX_DEPTH { Err(Unsure) } else { self.sequence(nodes, at, then) };
        self.depth -= 1;
        result
    }

    fn sequence(&mut self, mut nodes: &[Node], mut at: usize, then: Then<'_, 'a>) -> Sure<bool> {
        loop {
            self.steps += 1;
            if self.steps > MAX_STEPS {
                return Err(Unsure);
            }
            let Some((node, rest)) = nodes.split_first() else {
                return then(self, at);
            };
            let length = self.text.len();
            let holds = match node {
                Node::Char(_) | Node::Any | Node::Set { .. } => {
                    let matched = self.one(node, at)?;
                    at += 1;
                    matched
                }
                Node::TextStart => at == 0,
                Node::Start => at == 0 || (self.flags.multiline && self.text[at - 1] == '\n'),
                Node::TextEnd => at == length,
                Node::End => {
                    at == length
                        || (self.text[at] == '\n' && (self.flags.multiline || at + 1 == length))
                }
                // \B 在空字串上成不成立,各版 Python 不一樣
                Node::Boundary(true) if length == 0 => return Err(Unsure),
                Node::Boundary(negated) => self.boundary(at)? != *negated,
                Node::Back(number) => {
                    let Some((start, end)) = self.groups[*number] else {
                        return Ok(false);
                    };
                    let text = self.text;
                    let same = text[at..].starts_with(&text[start..end]);
                    at += end - start;
                    same
                }
                Node::Look { behind, negated, alternatives } => {
                    self.look(*behind, alternatives, at)? != *negated
                }
                Node::Group(number, alternatives) => {
                    return self.group(*number, alternatives, rest, at, then);
                }
                Node::Repeat { node, min, max, greedy } => {
                    return if matches!(**node, Node::Char(_) | Node::Any | Node::Set { .. }) {
                        self.run_of_one(node, (*min, *max), *greedy, rest, at, then)
                    } else {
                        self.repeat(node, (*min, *max), *greedy, 0, rest, at, then)
                    };
                }
            };
            if !holds {
                return Ok(false);
            }
            nodes = rest;
        }
    }

    fn look(&mut self, behind: Option<usize>, alternatives: &[Vec<Node>], at: usize) -> Sure<bool> {
        let Some(from) = at.checked_sub(behind.unwrap_or(0)) else {
            return Ok(false);
        };
        let kept = self.groups.clone();
        let mut matched = false;
        for nodes in alternatives {
            if self.nodes(nodes, from, &mut |_, _| Ok(true))? {
                matched = true;
                break;
            }
        }
        self.groups = kept;
        Ok(matched)
    }

    fn group(
        &mut self, number: Option<usize>, alternatives: &[Vec<Node>], rest: &[Node], at: usize,
        then: Then<'_, 'a>,
    ) -> Sure<bool> {
        for nodes in alternatives {
            let matched = self.nodes(nodes, at, &mut |matcher, end| {
                let Some(number) = number else {
                    return matcher.nodes(rest, end, &mut *then);
                };
                let before = matcher.groups[number].replace((at, end));
                let matched = matcher.nodes(rest, end, &mut *then)?;
                if !matched {
                    matcher.groups[number] = before;
                }
                Ok(matched)
            })?;
            if matched {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// A repeat of a single-character node, without recursing per character.
    fn run_of_one(
        &mut self, node: &Node, (min, max): (usize, usize), greedy: bool, rest: &[Node], at: usize,
        then: Then<'_, 'a>,
    ) -> Sure<bool> {
        let mut count = 0;
        let target = if greedy { max } else { min };
        while count < target && self.one(node, at + count)? {
            count += 1;
        }
        self.steps += count;
        if count < min {
            return Ok(false);
        }
        loop {
            if self.nodes(rest, at + count, &mut *then)? {
                return Ok(true);
            }
            if greedy {
                if count == min {
                    return Ok(false);
                }
                count -= 1;
            } else {
                if count == max || !self.one(node, at + count)? {
                    return Ok(false);
                }
                count += 1;
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn repeat(
        &mut self, node: &Node, (min, max): (usize, usize), greedy: bool, count: usize, rest: &[Node],
        at: usize, then: Then<'_, 'a>,
    ) -> Sure<bool> {
        if !greedy && count >= min && self.nodes(rest, at, &mut *then)? {
            return Ok(true);
        }
        if count < max {
            let once = std::slice::from_ref(node);
            let matched = self.nodes(once, at, &mut |matcher, end| {
                matcher.repeat(node, (min, max), greedy, count + 1, rest, end, &mut *then)
            })?;
            if matched {
                return Ok(true);
            }
        }
        if greedy && count >= min {
            return self.nodes(rest, at, &mut *then);
        }
        Ok(false)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn found(pattern: &str, text: &str) -> Sure<bool> {
        let text: Vec<char> = text.chars().collect();
        Ok(Pattern::new(pattern, Flags::default())?.search(&text, 0)?.is_some())
    }

    #[test]
    fn matches_the_way_python_does() {
        for (pattern, text, expected) in [
            (r"^gh\s+auth\s+switch\b", "gh  auth switch", true),
            (r"^gh\s+auth\s+switch\b", "gh auth switcher", false),
            (r"git\s+push(?=.*\s(?:-f|--force)(?:\s|$))", "git push origin -f", true),
            (r"npm(?!\s+view)", "npm view x", false),
            (r"(['\x22]?)a\1", "'a", true),
            (r"a$", "a\n", true),
            (r"a\Z", "a\n", false),
            (r"(?<!<)<<(?!<)", "a <<< b", false),
            (r"^(?:ab?){2,3}?c", "aabac", true),
            (r"[^\s-]{3}", "a-b cde", true),
            (r"中\b", "中文", false),
        ] {
            if pattern.contains(r"\x22") {
                assert_eq!(found(pattern, text), Err(Unsure));
                continue;
            }
            assert_eq!(found(pattern, text), Ok(expected), "{pattern} on {text}");
        }
    }

    #[test]
    fn leaves_syntax_it_does_not_cover_to_python() {
        for pattern in [
            "(", ")", "a**", "a*+", "a{", "a{2", "a{3,2}", "*a", r"\q", r"\1", "[a", "[b-a]", "[[a]", "(?>a)",
            "(?P=x)", "(?m)a", "a(?i)", r"\07", "(a*)*", r"\b+", "(?<=a+)b", "[a--b]", "(?P<x>a)(?P<x>b)",
        ] {
            assert!(Pattern::new(pattern, Flags::default()).is_err(), "{pattern}");
        }
    }

    #[test]
    fn gives_up_on_a_match_that_explodes() {
        assert_eq!(found("^(?:a|a)+$", &format!("{}b", "a".repeat(60))), Err(Unsure));
    }
}
