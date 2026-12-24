//! Python's `shlex`, in the two ways the hooks call it.

/// An unclosed quote or a trailing backslash, where Python raises ValueError.
#[derive(Debug, PartialEq)]
pub struct Unreadable;

/// `shlex.split(text)`.
pub fn split(text: &str) -> Result<Vec<String>, Unreadable> {
    Lexer { whitespace: " \t\r\n", punctuation: "", comments: false }.tokens(text)
}

/// `command_guard`'s lexer: separators come out as tokens of their own, a
/// newline is one of them, and `#` starts a comment.
pub fn split_commands(text: &str, separators: &'static str) -> Result<Vec<String>, Unreadable> {
    Lexer { whitespace: " \t\r", punctuation: separators, comments: true }.tokens(text)
}

struct Lexer {
    whitespace: &'static str,
    punctuation: &'static str,
    comments: bool,
}

/// The states of `shlex.read_token` in posix mode, by its own names.
#[derive(Clone, Copy, PartialEq)]
enum State {
    /// `' '`: between tokens.
    Blank,
    /// `'a'`: inside a word.
    Word,
    /// `'c'`: inside a run of separators.
    Punctuation,
    Quote(char),
    /// After a backslash, and the state to go back to.
    Escape(Option<char>),
}

impl Lexer {
    fn tokens(&self, text: &str) -> Result<Vec<String>, Unreadable> {
        let chars: Vec<char> = text.chars().collect();
        let mut tokens = Vec::new();
        let mut token = String::new();
        let mut quoted = false;
        let mut state = State::Blank;
        let mut at = 0;
        // Python 每讀完一個 token 就重設 token 與 quoted;沒有引號的空 token 不算數
        let emit = |tokens: &mut Vec<String>, token: &mut String, quoted: &mut bool| {
            if !token.is_empty() || *quoted {
                tokens.push(std::mem::take(token));
            }
            *quoted = false;
        };
        while let Some(&c) = chars.get(at) {
            at += 1;
            match state {
                State::Blank | State::Word | State::Punctuation => {
                    if self.whitespace.contains(c) {
                        emit(&mut tokens, &mut token, &mut quoted);
                        state = State::Blank;
                    } else if self.comments && c == '#' {
                        while chars.get(at).is_some_and(|c| *c != '\n') {
                            at += 1;
                        }
                        // readline() 連換行一起吃掉
                        at += 1;
                        if state != State::Blank {
                            emit(&mut tokens, &mut token, &mut quoted);
                            state = State::Blank;
                        }
                    } else if self.punctuation.contains(c) {
                        if state == State::Word {
                            emit(&mut tokens, &mut token, &mut quoted);
                        }
                        token.push(c);
                        state = State::Punctuation;
                    } else {
                        if state == State::Punctuation {
                            emit(&mut tokens, &mut token, &mut quoted);
                        }
                        state = match c {
                            '\'' | '"' => State::Quote(c),
                            '\\' => State::Escape(None),
                            _ => {
                                token.push(c);
                                State::Word
                            }
                        };
                    }
                }
                State::Quote(quote) => {
                    quoted = true;
                    if c == quote {
                        state = State::Word;
                    } else if c == '\\' && quote == '"' {
                        state = State::Escape(Some(quote));
                    } else {
                        token.push(c);
                    }
                }
                State::Escape(back) => {
                    // 雙引號裡只有引號和反斜線能被跳脫,其他的反斜線照留
                    if back.is_some_and(|quote| c != '\\' && c != quote) {
                        token.push('\\');
                    }
                    token.push(c);
                    state = back.map_or(State::Word, State::Quote);
                }
            }
        }
        match state {
            State::Quote(_) | State::Escape(_) => Err(Unreadable),
            _ => {
                emit(&mut tokens, &mut token, &mut quoted);
                Ok(tokens)
            }
        }
    }
}
