"""Repair a Signature JSON that was edited by hand.

``repair(text)`` returns the data a person meant and every correction it took, each with
its line: commas, brackets and quotes that are missing or too many, a second file pasted
inside the first, a CAN ID or a field written twice.

It knows the shape of the file - CAN IDs, each with a list of signals, each with fields -
and that is what tells a missing bracket from a wrong one: ``"000005B0": [`` inside a
signal can only be the next CAN ID. What it **never** does is make up a value or leave a
signal out: ``"size": ,`` or text it cannot place raises ``CannotRepair`` with the line,
for a person to settle. A file with nothing wrong comes back as it was, with no fixes.
"""

from __future__ import annotations

import bisect
import json
import re
from typing import NamedTuple

from . import jsondecode

_NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?")
_LOOSE = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")
_RUN = re.compile(r"[\w.+\-]+")
_HALF = re.compile(r'([\w.+\-]+(?: +[\w.+\-]+)*)"')         # `belt two"`: no opening quote
_KEY_START = re.compile(r"\s*([\w ]*\w)\s*(?=:)")
_QUOTES = {'"': '"', "'": "'", "“": "”", "”": "”", "„": "”", "‘": "’", "’": "’", "`": "`"}
_WORDS = {"true": True, "false": False, "null": None}
_NUMERIC = ("reverse", "startingBit", "size", "evData", "multiplier", "offset", "signed")


def is_number(s: str) -> bool:
    return bool(_LOOSE.fullmatch(s.strip()))


class CannotRepair(ValueError):
    def __init__(self, line: int, text: str):
        super().__init__(f"Line {line}: {text}")
        self.line, self.text = line, text


class Token(NamedTuple):
    kind: str           # one of {}[]:,  or  text, number, word
    value: object
    line: int


class Fix(NamedTuple):
    line: int
    text: str           # what is wrong
    done: str           # what was done about it

    def __str__(self):
        return f"Line {self.line}: {self.text} {self.done}."

    @property
    def plan(self) -> str:
        """``done`` before it is: "Remove" for "Removed"."""
        if self.done.endswith("kept, as every reader does"):
            return "Keep " + self.done.split(" kept, ")[0]
        for was, will in (("Added", "Add"), ("Removed", "Remove"), ("Corrected", "Correct"), ("Joined", "Join"),
                          ("Moved", "Move"), ("One kept", "Keep one"), ("Kept", "Keep"), ("Now ", "")):
            if self.done.startswith(was):
                return will + self.done[len(was):]
        return self.done


def repair(text: str) -> tuple[dict, list[Fix]]:
    """``(data, fixes)``; raises ``CannotRepair`` where only a person can decide."""
    reader = _Reader(text.lstrip("\ufeff"))
    entries = reader.file()
    data = _join(entries, reader.fixes)
    if not data:
        raise CannotRepair(1, "no CAN ID with signals was found.")
    return data, sorted(reader.fixes, key=lambda f: f.line)


# --------------------------------------------------------------------------- #
# text -> tokens
# --------------------------------------------------------------------------- #
class _Reader:
    def __init__(self, text: str):
        self.fixes: list[Fix] = []
        self._starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.tokens = self._read(text)
        self.i = 0
        self.comma = None               # a comma already read for whoever is outside

    def fix(self, line, text, done):
        self.fixes.append(Fix(line, text, done))

    def _read(self, t: str) -> list[Token]:
        out, i, n = [], 0, len(t)

        def line(at):
            return bisect.bisect_right(self._starts, at)

        while i < n:
            c = t[i]
            if c.isspace() or c == "\ufeff":
                i += 1
            elif c in "{}[]:,":
                out.append(Token(c, c, line(i)))
                i += 1
            elif c == ";":
                self.fix(line(i), "a ; stands where a comma goes.", "Corrected")
                out.append(Token(",", ",", line(i)))
                i += 1
            elif c == "=":
                self.fix(line(i), "a = stands where a : goes.", "Corrected")
                out.append(Token(":", ":", line(i)))
                i += 1
            elif t.startswith("//", i) or c == "#":
                end = t.find("\n", i)
                self.fix(line(i), "a comment; JSON has none.", "Removed")
                i = n if end < 0 else end
            elif t.startswith("/*", i):
                end = t.find("*/", i)
                if end < 0:
                    raise CannotRepair(line(i), "a comment is opened and never closed.")
                self.fix(line(i), "a comment; JSON has none.", "Removed")
                i = end + 2
            elif c in _QUOTES:
                i = self._quoted(t, i, line(i), out)
            else:
                m = _RUN.match(t, i)
                if not m:
                    raise CannotRepair(line(i), f"“{c}” does not belong here.")
                i = self._bare(t, m, line(i), out)
        return out

    def _quoted(self, t, i, ln, out) -> int:
        close = _QUOTES[t[i]]
        stop = t.find("\n", i)
        stop = len(t) if stop < 0 else stop
        j = i + 1
        while j < stop and t[j] != close and not (close == "”" and t[j] == '"'):
            j += 2 if t[j] == "\\" else 1
        body = t[i + 1:min(j, stop)]
        if not body and t[j + 1:j + 2].isalnum():       # `""size": 8`
            self.fix(ln, "a quote too many.", "Removed")
            return self._quoted(t, j, ln, out)
        key = _KEY_START.match(t, i + 1, stop)
        # `"size: 8,` runs to the end of the line and `"fieldName: "` up to the next quote:
        # both are a field whose own closing quote is missing.
        if key and (j >= stop or key.end() < j and not body[key.end() - i:].strip()):
            self.fix(ln, f"the closing quote of “{key[1]}” is missing.", "Added")
            out.append(Token("text", key[1], ln))
            return key.end()
        if j >= stop:
            body = re.sub(r"[\s,\]}]+$", "", body)
            self.fix(ln, f"the closing quote of “{body}” is missing.", "Added")
            out.append(Token("text", body, ln))
            return i + 1 + len(body)
        if t[i] != '"':
            self.fix(ln, f"“{body}” is not in plain double quotes.", "Corrected")
        try:
            value = json.loads(f'"{body}"') if t[i] == '"' else body
        except json.JSONDecodeError:            # a bad escape such as "\d"
            self.fix(ln, f"“{body}” has a \\ in it.", "Kept as a letter")
            value = body
        out.append(Token("text", value, ln))
        if body and t[j + 1:j + 2] == t[i]:             # `"size"": 8`
            self.fix(ln, "a quote too many.", "Removed")
            return j + 2
        return j + 1

    def _bare(self, t, m, ln, out) -> int:
        word, end = m[0], m.end()
        half = _HALF.match(t, m.start())
        if half:
            self.fix(ln, f"the opening quote of “{half[1]}” is missing.", "Added")
            out.append(Token("text", half[1], ln))
            return half.end()
        if _NUMBER.fullmatch(word):
            out.append(Token("number", json.loads(word), ln))
        elif word in _WORDS:
            out.append(Token("word", _WORDS[word], ln))
        elif word.lower() in ("true", "false", "none"):
            self.fix(ln, f"{word} is not how JSON writes it.", "Corrected")
            out.append(Token("word", _WORDS.get(word.lower()), ln))
        elif _LOOSE.fullmatch(word) and not re.match(r"[+-]?0\d", word):      # 000000E1 is an ID
            value = float(word)
            value = int(value) if value == int(value) and "." not in word else value
            self.fix(ln, f"the number {word} is not how JSON writes it.", f"Now {value}")
            out.append(Token("number", value, ln))
        else:
            self.fix(ln, f"the quotes around “{word}” are missing.", "Added")
            out.append(Token("text", word, ln))
        return end

    # ----------------------------------------------------------------------- #
    # tokens -> entries
    # ----------------------------------------------------------------------- #
    def peek(self, k=0) -> str:
        return self.tokens[self.i + k].kind if self.i + k < len(self.tokens) else ""

    def take(self) -> Token:
        self.i += 1
        return self.tokens[self.i - 1]

    @property
    def line(self) -> int:
        return self.tokens[self.i].line if self.i < len(self.tokens) else self.last

    @property
    def last(self) -> int:
        return self.tokens[self.i - 1].line if self.i else 1

    def is_key(self) -> bool:
        return self.peek() in ("text", "number") and self.peek(1) == ":"

    def is_id(self) -> bool:
        """The next CAN ID: the only key that has a list after it."""
        return self.is_key() and self.peek(2) in ("[", "{")

    def a_comma(self, comma, some: bool):
        """Read one comma; one too many is dropped."""
        tok = self.take()
        if comma or not some:
            self.fix(tok.line, "a comma too many.", "Removed")
            return comma
        return tok

    def no_comma_before(self, comma, what):
        if comma:
            self.fix(comma.line, f"a comma after the last {what}.", "Removed")

    def need_comma(self, comma, some: bool):
        if some and not comma:
            self.fix(self.last, "the comma at the end is missing.", "Added")

    def file(self) -> list:
        """``[(key, line, [signal])]``"""
        if not self.tokens:
            raise CannotRepair(1, "the file is empty.")
        if self.peek() == "{":
            self.take()
        elif self.is_id():
            self.fix(1, "the { at the start is missing.", "Added")
        else:
            raise CannotRepair(self.line, "the file does not start with a CAN ID.")
        out, comma, inner, early, closed = [], None, 0, False, False
        while self.i < len(self.tokens):
            kind = self.peek()
            if kind == "}":
                tok = self.take()
                self.no_comma_before(comma, "CAN ID")
                comma = None
                if inner:                           # the end of a file pasted inside this one
                    inner -= 1
                    closed = early and not inner and self.i == len(self.tokens)
                elif all(k.kind in "}]" for k in self.tokens[self.i:]):
                    for extra in self.tokens[self.i:]:
                        self.fix(extra.line, f"a {extra.kind} too many at the end.", "Removed")
                    self.i, closed = len(self.tokens), True
                else:
                    self.fix(tok.line, "the file goes on after its closing }.", "Moved to the end")
                    early = True
            elif kind == ",":
                comma = self.a_comma(comma, bool(out))
            elif kind == "{":
                tok = self.take()
                self.fix(tok.line, "a second { starts here, as when one file is pasted into another.", "Joined")
                # closed by the } of the pasted file - or, when that follows the end, by its own
                inner += 1
                comma = comma or tok
            elif kind == "]":
                self.fix(self.take().line, "a ] too many.", "Removed")
            elif self.peek() in ("text", "number"):
                self.need_comma(comma, bool(out))
                comma = None
                tok = self.take()
                if tok.kind == "number":
                    self.fix(tok.line, f"the quotes around “{tok.value}” are missing.", "Added")
                self.colon(tok)
                if self.peek() == "[":
                    self.take()
                    sigs = self.signals()
                elif self.peek() == "{":
                    sigs = self.signals(opened=False)
                else:
                    raise CannotRepair(self.line, f"“{tok.value}” has no list of signals.")
                out.append((str(tok.value), tok.line, sigs))
                comma, self.comma = self.comma, None
            else:
                raise CannotRepair(self.line, f"“{self.tokens[self.i].value}” does not belong here.")
        if not closed:
            self.no_comma_before(comma, "CAN ID")
            self.fix(self.last, "the } at the end is missing.", "Added")
        return out

    def colon(self, tok):
        if self.peek() == ":":
            self.take()
            while self.peek() == ":":
                self.take()
                self.fix(tok.line, "a : too many.", "Removed")
        else:
            self.fix(tok.line, f"the : after “{tok.value}” is missing.", "Added")

    def signals(self, opened=True) -> list:
        out, comma, start = [], None, self.line
        while True:
            kind = self.peek()
            if kind == "]":
                self.take()
                self.no_comma_before(comma, "signal")
                if not opened:
                    self.fix(start, "the [ before the signals is missing.", "Added")
                return out
            if kind == "{":
                self.need_comma(comma, bool(out))
                self.take()
                out.append(self.signal())
                comma, self.comma = self.comma, None
                if not opened and len(out) == 1 and not self._more():
                    return out                      # one signal without a list is allowed
            elif kind == ",":
                comma = self.a_comma(comma, bool(out))
            elif kind == "" or self.is_id() or (kind == "}" and not self._stray()):
                self.fix(self.last, "the ] after the last signal is missing.", "Added")
                self.comma = comma if kind not in ("", "}") else None
                if kind in ("", "}"):
                    self.no_comma_before(comma, "signal")
                return out
            elif kind == "}":
                self.fix(self.take().line, "a } too many.", "Removed")
            elif kind == "[" and not out:
                self.fix(self.take().line, "a [ too many.", "Removed")
            elif self.is_key():
                self.need_comma(comma, bool(out))
                self.fix(self.line, "the { before this signal is missing.", "Added")
                out.append(self.signal())
                comma, self.comma = self.comma, None
            else:
                raise CannotRepair(self.line, f"“{self.tokens[self.i].value}” does not belong here.")

    def _more(self) -> bool:
        """Another signal, or the end of a list, follows."""
        return self.peek(1 if self.peek() == "," else 0) in ("{", "]")

    def _stray(self) -> bool:
        """A ``}`` between two signals, or before the list's own ``]``."""
        k = 1
        while self.peek(k) == ",":
            k += 1
        return self.peek(k) in ("{", "]")

    def signal(self) -> dict:
        out, comma = {}, None
        while True:
            kind = self.peek()
            if kind == "}":
                self.take()
                self.no_comma_before(comma, "field")
                return out
            if kind == ",":
                comma = self.a_comma(comma, bool(out))
            elif kind == "{" and not out:
                self.fix(self.take().line, "a { too many.", "Removed")
            elif kind in ("", "]", "{") or self.is_id():
                self.fix(self.last, "the } after this signal is missing.", "Added")
                if kind in ("", "]"):
                    self.no_comma_before(comma, "field")
                else:
                    self.comma = comma
                return out
            elif kind == "text":
                self.need_comma(comma, bool(out))
                comma = None
                tok = self.take()
                self.colon(tok)
                if self.peek() not in ("text", "number", "word") or self.is_key() and self.line > tok.line:
                    raise CannotRepair(tok.line, f"“{tok.value}” has no value.")
                value = self.take().value
                key = str(tok.value)
                if isinstance(value, str) and key in _NUMERIC:
                    value = self._number(key, value, tok.line)
                if key in out:
                    same = out[key] == value
                    self.fix(tok.line, f"“{key}” is written twice in this signal"
                             + (", with the same value." if same else f": {json.dumps(out[key])} and {json.dumps(value)}."),
                             "One kept" if same else f"{json.dumps(value)} kept, as every reader does")
                out[key] = value
            else:
                raise CannotRepair(self.line, f"“{self.tokens[self.i].value}” does not belong here.")

    def _number(self, key, value, line):
        try:
            num = float(value)
        except ValueError:
            raise CannotRepair(line, f"“{key}” is “{value}”, not a number.") from None
        num = int(num) if num == int(num) else num
        self.fix(line, f"the number of “{key}” is in quotes.", f"Now {num}")
        return num


# --------------------------------------------------------------------------- #
# entries -> data
# --------------------------------------------------------------------------- #
def _join(entries: list, fixes: list) -> dict:
    """A CAN ID written twice is one ID: a reader keeps only the last, so join the two."""
    base = jsondecode.detect_id_base([k for k, _, _ in entries])
    out, where = {}, {}
    for key, line, sigs in entries:
        try:
            fid = jsondecode.parse_frame_id(key, base)
        except ValueError:
            raise CannotRepair(line, f"“{key}” is not a CAN ID.") from None
        if fid not in where:
            where[fid] = key
            out[key] = sigs
            continue
        new = [s for s in sigs if s not in out[where[fid]]]
        fixes.append(Fix(line, f"the CAN ID {key} is in the file twice.",
                         f"Joined, {len(new)} signal{'' if len(new) == 1 else 's'} added to the first"
                         if new else "One kept, both are the same"))
        out[where[fid]] += new
    return out
