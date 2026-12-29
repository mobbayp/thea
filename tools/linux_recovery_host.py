#!/usr/bin/env python3
"""Interpret the compiler once to produce stage 1 LLVM IR for a native bootstrap.

Set THEA_BOOTSTRAP_TRACE=1 to trace compiler phases and module loads.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

if __package__:
    from .library_layout import FACADES, SHIPPED_STEMS, moved_stem
else:
    # Embedders may load the recovery script directly via importlib.
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from library_layout import FACADES, SHIPPED_STEMS, moved_stem

sys.setrecursionlimit(1000000)
_CALL_DEPTH = 0
_TRACE = os.environ.get("THEA_BOOTSTRAP_TRACE") == "1"
_CALL_TRAIL: list[str] = []

INT_MASK = (1 << 64) - 1
INT_SIGN = 1 << 63

# Native and C Float parsing use libc strtod. Keep its spelling/rounding rules
# and validate the full byte span in bi_parse_float, including embedded NUL.
def _load_host_strtod() -> Any:
    if os.name == "nt":
        for dll_name in ("ucrtbase", "msvcrt"):
            try:
                fn = ctypes.CDLL(dll_name).strtod
                fn.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
                fn.restype = ctypes.c_double
                return fn
            except OSError:
                continue
        raise RuntimeError("cannot load Windows C runtime strtod (ucrtbase/msvcrt)")
    fn = ctypes.CDLL(None).strtod
    fn.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    fn.restype = ctypes.c_double
    return fn


_HOST_STRTOD = _load_host_strtod()


def wrap64(value: int) -> int:
    value &= INT_MASK
    if value & INT_SIGN:
        value -= 1 << 64
    return value


def checked_int(value: int) -> int:
    if value < -INT_SIGN or value >= INT_SIGN:
        raise TheaAbort("Int overflow")
    return value


def thea_div(a: int, b: int) -> int:
    if b == 0:
        raise TheaAbort("division by zero")
    if a == -INT_SIGN and b == -1:
        raise TheaAbort("Int division overflow")
    # Float division loses low bits in the compiler's signed-64-bit carriers.
    quotient = abs(a) // abs(b)
    return wrap64(-quotient if (a < 0) != (b < 0) else quotient)


def thea_mod(a: int, b: int) -> int:
    if b == 0:
        raise TheaAbort("remainder by zero")
    if b == -1:
        return 0
    return a - thea_div(a, b) * b


class TheaAbort(Exception):
    pass


class TheaParseError(Exception):
    pass


class ReturnSignal(Exception):
    def __init__(self, value: Any):
        self.value = value


class BreakSignal(Exception):
    pass


class ContinueSignal(Exception):
    pass


# --- lexer -----------------------------------------------------------------

KEYWORDS = {
    "if": "IF",
    "then": "THEN",
    "else": "ELSE",
    "type": "TYPE",
    "class": "CLASS",
    "match": "MATCH",
    "import": "IMPORT",
    "from": "FROM",
    "as": "AS",
    "export": "EXPORT",
    "true": "TRUE",
    "false": "FALSE",
    "and": "AND",
    "or": "OR",
    "not": "NOT",
    "return": "RETURN",
    "break": "BREAK",
    "continue": "CONTINUE",
}


@dataclass
class Tok:
    kind: str
    text: str
    number: int = 0
    line: int = 1
    col: int = 1


def lex(source: str, path: str) -> list[Tok]:
    tokens: list[Tok] = []
    i = 0
    n = len(source)
    line = 1
    col = 1
    indents = [0]
    at_line_start = True
    paren_depth = 0

    def emit(kind: str, text: str, number: int = 0, c: Optional[int] = None, ln: Optional[int] = None) -> None:
        tokens.append(Tok(kind, text, number, ln or line, c or col))

    while i < n:
        ch = source[i]
        if at_line_start:
            start_col = col
            width = 0
            while i < n and source[i] in (" ", "\r"):
                if source[i] == " ":
                    width += 1
                    col += 1
                i += 1
            if i < n and source[i] == "\t":
                raise TheaParseError(f"{path}:{line}:{col}: tabs are not allowed")
            if i >= n:
                break
            if source[i] == "\n":
                i += 1
                line += 1
                col = 1
                continue
            if source[i : i + 2] == "//":
                while i < n and source[i] != "\n":
                    i += 1
                continue
            if width > indents[-1]:
                indents.append(width)
                emit("INDENT", "", 0, start_col, line)
            else:
                while width < indents[-1]:
                    indents.pop()
                    emit("DEDENT", "", 0, start_col, line)
                if width != indents[-1]:
                    raise TheaParseError(f"{path}:{line}:{col}: inconsistent indent")
            at_line_start = False
            continue
        if ch == " " or ch == "\r":
            i += 1
            col += 1
            continue
        if ch == "\n":
            if paren_depth == 0:
                emit("NEWLINE", "\n")
                at_line_start = True
            i += 1
            line += 1
            col = 1
            continue
        if source[i : i + 2] == "//":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == '"':
            start_col = col
            i += 1
            col += 1
            out = []
            while i < n and source[i] != '"':
                if source[i] == "\\":
                    i += 1
                    col += 1
                    if i >= n:
                        raise TheaParseError(f"{path}:{line}:{col}: unterminated string")
                    esc = source[i]
                    mapping = {'"': '"', "'": "'", "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}
                    if esc not in mapping:
                        raise TheaParseError(f"{path}:{line}:{col}: bad string escape")
                    out.append(mapping[esc])
                    i += 1
                    col += 1
                else:
                    if source[i] == "\n":
                        raise TheaParseError(f"{path}:{line}:{col}: newline in string")
                    out.append(source[i])
                    i += 1
                    col += 1
            if i >= n:
                raise TheaParseError(f"{path}:{line}:{start_col}: unterminated string")
            i += 1
            col += 1
            emit("STRING", "".join(out), 0, start_col)
            continue
        if ch.isdigit() or (ch == "0" and i + 1 < n and source[i + 1] in "xXoObB"):
            start = i
            start_col = col
            if ch == "0" and i + 1 < n and source[i + 1] in "xXoObB":
                base_ch = source[i + 1].lower()
                i += 2
                col += 2
                digits = []
                while i < n and (source[i].isalnum() or source[i] == "_"):
                    if source[i] != "_":
                        digits.append(source[i])
                    i += 1
                    col += 1
                bases = {"x": 16, "o": 8, "b": 2}
                emit("NUMBER", source[start:i], wrap64(int("".join(digits) or "0", bases[base_ch])), start_col)
                continue
            i += 1
            col += 1
            is_float = False
            while i < n and (source[i].isdigit() or source[i] == "_"):
                i += 1
                col += 1
            if i < n and source[i] == "." and i + 1 < n and source[i + 1].isdigit():
                is_float = True
                i += 1
                col += 1
                while i < n and (source[i].isdigit() or source[i] == "_"):
                    i += 1
                    col += 1
            if i < n and source[i] in "eE":
                is_float = True
                i += 1
                col += 1
                if i < n and source[i] in "+-":
                    i += 1
                    col += 1
                while i < n and (source[i].isdigit() or source[i] == "_"):
                    i += 1
                    col += 1
            text = source[start:i]
            clean = text.replace("_", "")
            if is_float:
                emit("FLOAT", clean, 0, start_col)
            else:
                emit("NUMBER", text, wrap64(int(clean)), start_col)
            continue
        if ch.isalpha() or ch == "_":
            start = i
            start_col = col
            i += 1
            col += 1
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
                col += 1
            text = source[start:i]
            kind = KEYWORDS.get(text, "NAME")
            emit(kind, text, 0, start_col)
            continue
        three = source[i : i + 3]
        triples = {
            "..=": "DOTDOTEQ",
            "<<=": "SHLEQ",
            ">>=": "SHREQ",
        }
        if three in triples:
            emit(triples[three], three)
            i += 3
            col += 3
            continue
        two = source[i : i + 2]
        pairs = {
            "==": "EQEQ",
            "!=": "NE",
            "<=": "LE",
            ">=": "GE",
            "**": "POW",
            "<<": "SHL",
            ">>": "SHR",
            "->": "ARROW",
            "..": "DOTDOT",
            "+=": "PLUSEQ",
            "-=": "MINUSEQ",
            "*=": "STAREQ",
            "/=": "SLASHEQ",
            "%=": "PERCENTEQ",
            "&=": "AMPEQ",
            "|=": "PIPEEQ",
            "^=": "CARETEQ",
        }
        if two in pairs:
            emit(pairs[two], two)
            i += 2
            col += 2
            continue
        singles = {
            "+": "PLUS",
            "-": "MINUS",
            "*": "STAR",
            "/": "SLASH",
            "%": "PERCENT",
            "=": "EQUAL",
            "<": "LT",
            ">": "GT",
            ",": "COMMA",
            ":": "COLON",
            "(": "LPAREN",
            ")": "RPAREN",
            "[": "LBRACKET",
            "]": "RBRACKET",
            ".": "DOT",
            ";": "SEMI",
            "~": "TILDE",
            "&": "AMP",
            "|": "PIPE",
            "^": "CARET",
        }
        if ch in singles:
            if ch in "([":
                paren_depth += 1
            elif ch in ")]" and paren_depth > 0:
                paren_depth -= 1
            emit(singles[ch], ch)
            i += 1
            col += 1
            continue
        raise TheaParseError(f"{path}:{line}:{col}: unexpected {ch!r}")

    if tokens and tokens[-1].kind != "NEWLINE":
        emit("NEWLINE", "\n")
    while len(indents) > 1:
        indents.pop()
        emit("DEDENT", "")
    emit("END", "")
    return tokens


# --- parser ----------------------------------------------------------------

@dataclass
class NumberE:
    value: int


@dataclass
class FloatE:
    value: float
    text: str


@dataclass
class BoolE:
    value: bool


@dataclass
class StringE:
    value: str


@dataclass
class ListE:
    elements: list[Any]


@dataclass
class NameE:
    name: str


@dataclass
class UnaryE:
    op: str
    right: Any


@dataclass
class BinaryE:
    op: str
    left: Any
    right: Any


@dataclass
class ConditionalE:
    condition: Any
    consequent: Any
    alternative: Any


@dataclass
class CallE:
    callee: Any
    args: list[Any]
    named: list[tuple[str, Any]]


@dataclass
class MemberE:
    target: Any
    name: str


@dataclass
class IndexE:
    target: Any
    index: Any


@dataclass
class RangeE:
    start: Any
    end: Any
    inclusive: bool


@dataclass
class TupleE:
    elements: list[Any]


@dataclass
class TupleIndexE:
    target: Any
    index: int


@dataclass
class SliceE:
    target: Any
    start: Any
    end: Any


@dataclass
class ReturnS:
    value: Any


@dataclass
class BreakS:
    pass


@dataclass
class ContinueS:
    pass


@dataclass
class TupleBindS:
    names: list[str]
    value: Any


@dataclass
class BindS:
    name: str
    value: Any


@dataclass
class MutS:
    name: str
    value: Any


@dataclass
class ForS:
    name: str
    sequence: Any
    body: list[Any]


@dataclass
class WhileS:
    condition: Any
    body: list[Any]


@dataclass
class FnS:
    name: str
    params: list[str]
    body: list[Any]
    defaults: tuple[bool, ...] = ()


@dataclass
class ExprS:
    value: Any


@dataclass
class IfS:
    condition: Any
    body: list[Any]
    alternative: list[Any]


@dataclass
class TypeS:
    name: str
    variants: list[tuple[str, list[str]]]


@dataclass
class ClassS:
    name: str
    fields: list[str]
    methods: list[FnS]


@dataclass
class WildPat:
    pass


@dataclass
class VarPat:
    name: str


@dataclass
class CtorPat:
    name: str
    args: list[Any]


@dataclass
class TuplePat:
    args: list[Any]


@dataclass
class LitPat:
    value: Any


@dataclass
class MatchS:
    target: Any
    arms: list[tuple[Any, list[Any]]]


@dataclass
class ImportNS:
    module: str
    alias: str


@dataclass
class ImportSel:
    module: str
    names: list[tuple[str, str]]
    star: bool


@dataclass
class ModuleAST:
    imports: list[Any]
    statements: list[Any]


class Parser:
    def __init__(self, tokens: list[Tok], path: str):
        self.tokens = tokens
        self.i = 0
        self.path = path

    def cur(self) -> Tok:
        return self.tokens[self.i]

    def at(self, *kinds: str) -> bool:
        return self.cur().kind in kinds

    def eat(self, kind: Optional[str] = None) -> Tok:
        tok = self.cur()
        if kind and tok.kind != kind:
            raise TheaParseError(f"{self.path}:{tok.line}:{tok.col}: expected {kind}, got {tok.text!r}")
        self.i += 1
        return tok

    def skip_newlines(self) -> None:
        while self.at("NEWLINE"):
            self.eat()

    def peek_tok(self, offset: int = 1) -> Tok:
        idx = self.i + offset
        return self.tokens[idx] if idx < len(self.tokens) else self.tokens[-1]

    def parse_module(self) -> ModuleAST:
        self.skip_newlines()
        imports: list[Any] = []
        while self.at("IMPORT", "FROM") or (self.at("NAME") and self.cur().text == "public" and self.peek_tok(1).kind in ("IMPORT", "FROM")):
            if self.at("NAME") and self.cur().text == "public":
                self.eat()
            imports.append(self.parse_import())
            self.skip_newlines()
        while self.at("EXPORT"):
            self.parse_export()
            self.skip_newlines()
        statements = []
        while not self.at("END"):
            self.skip_newlines()
            if self.at("END"):
                break
            if self.at("NAME") and self.cur().text in ("public", "private") and self.peek_tok(1).kind in ("NEWLINE", "END"):
                self.eat()
                self.skip_newlines()
                continue
            if self.at("NAME") and self.cur().text == "public" and self.peek_tok(1).kind == "NAME" and self.peek_tok(1).text == "opaque":
                self.eat()
                self.eat()
            elif self.at("NAME") and self.cur().text == "opaque" and self.peek_tok(1).kind in ("CLASS", "TYPE"):
                self.eat()
            statements.append(self.parse_statement(False))
            self.skip_newlines()
        return ModuleAST(imports, statements)

    def parse_export(self) -> None:
        self.eat("EXPORT")
        if self.at("NAME") and self.cur().text == "opaque":
            self.eat()
        while True:
            self.eat("NAME")
            if self.at("COMMA"):
                self.eat()
                continue
            break
        if self.at("SEMI"):
            self.eat()
        if self.at("NEWLINE"):
            self.eat()

    def parse_dotted(self) -> str:
        name = self.eat("NAME").text
        while self.at("DOT"):
            self.eat()
            name += "." + self.eat("NAME").text
        return name

    def parse_import(self) -> Any:
        if self.at("FROM"):
            self.eat("FROM")
            module = self.parse_dotted()
            if self.at("EXPORT"):
                self.eat("EXPORT")
            else:
                self.eat("IMPORT")
            if self.at("STAR"):
                self.eat()
                self.finish_simple()
                return ImportSel(module, [], True)
            names = []
            while True:
                src = self.eat("NAME").text
                local = src
                if self.at("AS"):
                    self.eat()
                    local = self.eat("NAME").text
                names.append((src, local))
                if self.at("COMMA"):
                    self.eat()
                    continue
                break
            self.finish_simple()
            return ImportSel(module, names, False)
        self.eat("IMPORT")
        module = self.parse_dotted()
        alias = module.split(".")[-1]
        if self.at("AS"):
            self.eat()
            alias = self.eat("NAME").text
        self.finish_simple()
        return ImportNS(module, alias)

    def finish_simple(self) -> None:
        if self.at("SEMI"):
            self.eat()
        if not self.at("NEWLINE", "END", "DEDENT"):
            tok = self.cur()
            raise TheaParseError(f"{self.path}:{tok.line}:{tok.col}: expected newline")
        if self.at("NEWLINE"):
            self.eat()

    def looks_like_function(self) -> bool:
        if not self.at("NAME"):
            return False
        j = self.i + 1
        if j < len(self.tokens) and self.tokens[j].kind == "LBRACKET":
            j += 1
            while j < len(self.tokens) and self.tokens[j].kind in ("NAME", "COMMA"):
                j += 1
            if j >= len(self.tokens) or self.tokens[j].kind != "RBRACKET":
                return False
            j += 1
        if j >= len(self.tokens) or self.tokens[j].kind != "LPAREN":
            return False
        j += 1
        depth = 1
        while j < len(self.tokens) and depth:
            if self.tokens[j].kind == "LPAREN":
                depth += 1
            elif self.tokens[j].kind == "RPAREN":
                depth -= 1
            j += 1
        if j >= len(self.tokens):
            return False
        kind = self.tokens[j].kind
        if kind in ("EQUAL", "ARROW"):
            return True
        if kind == "NEWLINE" and j + 1 < len(self.tokens) and self.tokens[j + 1].kind == "INDENT":
            return True
        return False

    def parse_statement(self, in_function: bool) -> Any:
        if self.at("RETURN"):
            self.eat()
            if self.at("NEWLINE", "END", "DEDENT", "SEMI"):
                self.finish_simple()
                return ReturnS(None)
            value = self.parse_expr()
            if not isinstance(value, (IfS, MatchS)):
                self.finish_simple()
            return ReturnS(value)
        if self.at("BREAK"):
            self.eat()
            self.finish_simple()
            return BreakS()
        if self.at("CONTINUE"):
            self.eat()
            self.finish_simple()
            return ContinueS()
        if self.at("NAME") and self.cur().text == "mut":
            self.eat()
            name = self.eat("NAME").text
            if self.at("COLON"):
                self.eat()
                self.parse_type_ref()
            self.eat("EQUAL")
            value = self.parse_expr()
            if not isinstance(value, (IfS, MatchS)):
                self.finish_simple()
            return MutS(name, value)
        if self.at("NAME") and self.cur().text == "for":
            self.eat()
            name = self.eat("NAME").text
            word = self.eat("NAME")
            if word.text != "in":
                raise TheaParseError(f"{self.path}:{word.line}:{word.col}: expected in")
            sequence = self.parse_expr()
            self.eat("NEWLINE")
            return ForS(name, sequence, self.parse_block())
        if self.at("NAME") and self.cur().text == "while":
            self.eat()
            condition = self.parse_expr()
            self.eat("NEWLINE")
            return WhileS(condition, self.parse_block())
        if self.looks_like_function():
            return self.parse_function()
        if self.at("NAME") and self.i + 1 < len(self.tokens) and self.tokens[self.i + 1].kind == "COMMA":
            names = [self.eat("NAME").text]
            while self.at("COMMA"):
                self.eat()
                names.append(self.eat("NAME").text)
            self.eat("EQUAL")
            value = self.parse_expr()
            if not isinstance(value, (IfS, MatchS)):
                self.finish_simple()
            return TupleBindS(names, value)
        compound_ops = {
            "PLUSEQ": "+",
            "MINUSEQ": "-",
            "STAREQ": "*",
            "SLASHEQ": "/",
            "PERCENTEQ": "%",
            "AMPEQ": "&",
            "PIPEEQ": "|",
            "CARETEQ": "^",
            "SHLEQ": "<<",
            "SHREQ": ">>",
        }
        if self.at("NAME") and self.i + 1 < len(self.tokens) and self.tokens[self.i + 1].kind in compound_ops:
            name = self.eat("NAME").text
            op = compound_ops[self.eat().kind]
            value = self.parse_expr()
            if not isinstance(value, (IfS, MatchS)):
                self.finish_simple()
            return BindS(name, BinaryE(op, NameE(name), value))
        if self.at("NAME") and self.i + 1 < len(self.tokens) and self.tokens[self.i + 1].kind in ("EQUAL", "COLON"):
            name = self.eat("NAME").text
            if self.at("COLON"):
                self.eat()
                self.parse_type_ref()
            self.eat("EQUAL")
            value = self.parse_expr()
            if not isinstance(value, (IfS, MatchS)):
                self.finish_simple()
            return BindS(name, value)
        if self.at("IF"):
            res = self.parse_if_expr()
            if isinstance(res, ConditionalE):
                self.finish_simple()
                return ExprS(res)
            return res
        if self.at("TYPE"):
            return self.parse_type()
        if self.at("CLASS"):
            return self.parse_class()
        if self.at("MATCH"):
            return self.parse_match(in_function)
        value = self.parse_expr()
        if not isinstance(value, (IfS, MatchS)):
            self.finish_simple()
        return ExprS(value)

    def parse_params(self) -> tuple[list[str], tuple[bool, ...]]:
        # The checked-in compiler uses trailing literal Boolean defaults.
        # Reject other defaults here rather than silently dropping an expression.
        defaults = []
        self.eat("LPAREN")
        params = []
        if not self.at("RPAREN"):
            while True:
                params.append(self.eat("NAME").text)
                if self.at("COLON"):
                    self.eat()
                    self.parse_type_ref()
                if self.at("EQUAL"):
                    self.eat()
                    if not self.at("TRUE") and not self.at("FALSE"):
                        raise TheaAbort("recovery expects a literal Boolean default")
                    defaults.append(self.eat().kind == "TRUE")
                elif defaults:
                    raise TheaAbort("required parameter after a default")
                if self.at("COMMA"):
                    self.eat()
                    continue
                break
        self.eat("RPAREN")
        return params, tuple(defaults)

    def parse_type_ref(self) -> None:
        if self.at("LPAREN"):
            self.eat()
            if not self.at("RPAREN"):
                self.parse_type_ref()
                while self.at("COMMA"):
                    self.eat()
                    self.parse_type_ref()
            self.eat("RPAREN")
            if self.at("ARROW"):
                self.eat()
                self.parse_type_ref()
            return
        self.eat("NAME")
        while self.at("DOT"):
            self.eat()
            self.eat("NAME")
        if self.at("LBRACKET"):
            self.eat()
            if not self.at("RBRACKET"):
                self.parse_type_ref()
                while self.at("COMMA"):
                    self.eat()
                    self.parse_type_ref()
            self.eat("RBRACKET")

    def parse_type_params(self) -> None:
        # Recovery executes the checked-in compiler; its type parameters are
        # erased here. The Thea checker still validates the program it compiles.
        if self.at("LBRACKET"):
            self.eat()
            self.eat("NAME")
            while self.at("COMMA"):
                self.eat()
                self.eat("NAME")
            self.eat("RBRACKET")

    def parse_function(self) -> FnS:
        name = self.eat("NAME").text
        self.parse_type_params()
        params, defaults = self.parse_params()
        if self.at("ARROW"):
            self.eat()
            self.parse_type_ref()
        if self.at("EQUAL"):
            self.eat()
            value = self.parse_expr()
            self.finish_simple()
            return FnS(name, params, [ExprS(value)], defaults)
        self.eat("NEWLINE")
        body = self.parse_block()
        return FnS(name, params, body, defaults)

    def parse_block(self) -> list[Any]:
        self.eat("INDENT")
        body = []
        while not self.at("DEDENT"):
            self.skip_newlines()
            if self.at("DEDENT"):
                break
            body.append(self.parse_statement(True))
            self.skip_newlines()
        self.eat("DEDENT")
        return body

    def parse_if_expr(self, chained: bool = False) -> Any:
        # elif remains a contextual NAME, matching the language parser. Only
        # recognize it while parsing the continuation of an if.
        self.eat("NAME" if chained else "IF")
        cond = self.parse_expr()
        if self.at("THEN"):
            self.eat()
            consequent = self.parse_expr()
            if self.at("NAME") and self.cur().text == "elif":
                alternative = self.parse_if_expr(chained=True)
            else:
                self.eat("ELSE")
                alternative = self.parse_expr()
            return ConditionalE(cond, consequent, alternative)
        self.eat("NEWLINE")
        body = self.parse_block()
        alt: list[Any] = []
        if self.at("NAME") and self.cur().text == "elif":
            alt = [self.parse_if_expr(chained=True)]
        elif self.at("ELSE"):
            self.eat()
            self.eat("NEWLINE")
            alt = self.parse_block()
        return IfS(cond, body, alt)

    def parse_type(self) -> TypeS:
        self.eat("TYPE")
        name = self.eat("NAME").text
        self.parse_type_params()
        self.eat("NEWLINE")
        self.eat("INDENT")
        variants = []
        while not self.at("DEDENT"):
            self.skip_newlines()
            if self.at("DEDENT"):
                break
            vname = self.eat("NAME").text
            fields = []
            if self.at("LPAREN"):
                self.eat()
                if not self.at("RPAREN"):
                    while True:
                        fields.append(self.eat("NAME").text)
                        if self.at("COLON"):
                            self.eat()
                            self.parse_type_ref()
                        if self.at("COMMA"):
                            self.eat()
                            continue
                        break
                self.eat("RPAREN")
            self.finish_simple()
            variants.append((vname, fields))
            self.skip_newlines()
        self.eat("DEDENT")
        return TypeS(name, variants)

    def parse_class(self) -> ClassS:
        self.eat("CLASS")
        name = self.eat("NAME").text
        self.parse_type_params()
        self.eat("NEWLINE")
        self.eat("INDENT")
        fields: list[str] = []
        methods: list[FnS] = []
        while not self.at("DEDENT"):
            self.skip_newlines()
            if self.at("DEDENT"):
                break
            if self.looks_like_function():
                methods.append(self.parse_function())
            else:
                fields.append(self.eat("NAME").text)
                self.eat("COLON")
                self.parse_type_ref()
                self.finish_simple()
            self.skip_newlines()
        self.eat("DEDENT")
        return ClassS(name, fields, methods)

    def parse_pattern(self) -> Any:
        if self.at("LPAREN"):
            start = self.eat()
            subpats = []
            while not self.at("RPAREN"):
                subpats.append(self.parse_pattern())
                if not self.at("COMMA"):
                    break
                self.eat()
            self.eat("RPAREN")
            where = f"{self.path}:{start.line}:{start.col}"
            if not subpats:
                raise TheaParseError(f"{where}: empty tuple pattern is not allowed; use _")
            if len(subpats) == 1:
                return subpats[0]
            if len(subpats) > 16:
                raise TheaParseError(f"{where}: tuple pattern supports at most 16 elements")
            return TuplePat(subpats)
        if self.at("NUMBER"):
            return LitPat(self.eat().number)
        if self.at("MINUS") and self.i + 1 < len(self.tokens) and self.tokens[self.i + 1].kind == "NUMBER":
            self.eat()
            return LitPat(checked_int(-self.eat().number))
        if self.at("STRING"):
            return LitPat(self.eat().text)
        if self.at("TRUE"):
            self.eat()
            return LitPat(True)
        if self.at("FALSE"):
            self.eat()
            return LitPat(False)
        vname = self.eat("NAME").text
        if self.at("LPAREN"):
            self.eat()
            subpats = []
            if not self.at("RPAREN"):
                while True:
                    subpats.append(self.parse_pattern())
                    if self.at("COMMA"):
                        self.eat()
                        continue
                    break
            self.eat("RPAREN")
            return CtorPat(vname, subpats)
        if vname == "_":
            return WildPat()
        return VarPat(vname)

    def parse_match(self, in_function: bool) -> MatchS:
        self.eat("MATCH")
        target = self.parse_expr()
        self.eat("NEWLINE")
        self.eat("INDENT")
        arms = []
        while not self.at("DEDENT"):
            self.skip_newlines()
            if self.at("DEDENT"):
                break
            pat = self.parse_pattern()
            self.eat("NEWLINE")
            body = self.parse_block()
            arms.append((pat, body))
            self.skip_newlines()
        self.eat("DEDENT")
        return MatchS(target, arms)

    def parse_expr(self) -> Any:
        if self.at("IF"):
            return self.parse_if_expr()
        if self.at("MATCH"):
            return self.parse_match(True)
        return self.parse_or()

    def parse_or(self) -> Any:
        left = self.parse_and()
        while self.at("OR"):
            self.eat()
            left = BinaryE("or", left, self.parse_and())
        return left

    def parse_and(self) -> Any:
        left = self.parse_not()
        while self.at("AND"):
            self.eat()
            left = BinaryE("and", left, self.parse_not())
        return left

    def parse_not(self) -> Any:
        if self.at("NOT"):
            self.eat()
            return UnaryE("not", self.parse_not())
        return self.parse_eq()

    def parse_eq(self) -> Any:
        left = self.parse_cmp()
        while self.at("EQEQ", "NE"):
            op = "==" if self.eat().kind == "EQEQ" else "!="
            left = BinaryE(op, left, self.parse_cmp())
        return left

    def parse_cmp(self) -> Any:
        left = self.parse_range()
        while self.at("LT", "GT", "LE", "GE"):
            kind = self.eat().kind
            op = {"LT": "<", "GT": ">", "LE": "<=", "GE": ">="}[kind]
            left = BinaryE(op, left, self.parse_range())
        return left

    def parse_range(self) -> Any:
        left = self.parse_bitor()
        if self.at("DOTDOT", "DOTDOTEQ"):
            inclusive = self.eat().kind == "DOTDOTEQ"
            return RangeE(left, self.parse_bitor(), inclusive)
        return left

    def parse_bitor(self) -> Any:
        left = self.parse_xor()
        while self.at("PIPE"):
            self.eat()
            left = BinaryE("|", left, self.parse_xor())
        return left

    def parse_xor(self) -> Any:
        left = self.parse_bitand()
        while self.at("CARET"):
            self.eat()
            left = BinaryE("^", left, self.parse_bitand())
        return left

    def parse_bitand(self) -> Any:
        left = self.parse_shift()
        while self.at("AMP"):
            self.eat()
            left = BinaryE("&", left, self.parse_shift())
        return left

    def parse_shift(self) -> Any:
        left = self.parse_add()
        while self.at("SHL", "SHR"):
            op = "<<" if self.eat().kind == "SHL" else ">>"
            left = BinaryE(op, left, self.parse_add())
        return left

    def parse_add(self) -> Any:
        left = self.parse_mul()
        while self.at("PLUS", "MINUS"):
            op = self.eat().text
            left = BinaryE(op, left, self.parse_mul())
        return left

    def parse_mul(self) -> Any:
        left = self.parse_unary()
        while self.at("STAR", "SLASH", "PERCENT"):
            op = self.eat().text
            left = BinaryE(op, left, self.parse_unary())
        return left

    def parse_unary(self) -> Any:
        if self.at("MINUS", "TILDE"):
            op = self.eat().text
            operand_token = self.cur()
            right = self.parse_unary()
            # Match the Thea parser's bare decimal minimum. Parentheses,
            # based literals and power operands retain checked negation.
            if (op == "-" and operand_token.kind == "NUMBER"
                    and operand_token.text.replace("_", "").lstrip("0") == "9223372036854775808"
                    and isinstance(right, NumberE)):
                return right
            return UnaryE(op, right)
        return self.parse_pow()

    def parse_pow(self) -> Any:
        left = self.parse_postfix()
        if self.at("POW"):
            self.eat()
            return BinaryE("**", left, self.parse_pow())
        return left

    def parse_postfix(self) -> Any:
        expr = self.parse_primary()
        while True:
            if self.at("LPAREN"):
                args, named = self.parse_call_args()
                expr = CallE(expr, args, named)
            elif self.at("DOT"):
                self.eat()
                if self.at("NUMBER"):
                    expr = TupleIndexE(expr, self.eat("NUMBER").number)
                else:
                    expr = MemberE(expr, self.eat("NAME").text)
            elif self.at("LBRACKET"):
                self.eat()
                start = None
                end = None
                if self.at("COLON"):
                    self.eat()
                    if not self.at("RBRACKET"):
                        end = self.parse_expr()
                    self.eat("RBRACKET")
                    expr = SliceE(expr, None, end)
                else:
                    first = self.parse_expr()
                    if self.at("COLON"):
                        self.eat()
                        if not self.at("RBRACKET"):
                            end = self.parse_expr()
                        self.eat("RBRACKET")
                        expr = SliceE(expr, first, end)
                    else:
                        self.eat("RBRACKET")
                        expr = IndexE(expr, first)
            else:
                break
        return expr

    def parse_call_args(self) -> tuple[list[Any], list[tuple[str, Any]]]:
        self.eat("LPAREN")
        args: list[Any] = []
        named: list[tuple[str, Any]] = []
        if self.at("RPAREN"):
            self.eat()
            return args, named
        while True:
            if self.at("NAME") and self.i + 1 < len(self.tokens) and self.tokens[self.i + 1].kind == "EQUAL":
                name = self.eat("NAME").text
                self.eat("EQUAL")
                named.append((name, self.parse_expr()))
            else:
                if named:
                    raise TheaParseError(f"{self.path}:{self.cur().line}: positional after named")
                args.append(self.parse_expr())
            if self.at("COMMA"):
                self.eat()
                continue
            break
        self.eat("RPAREN")
        return args, named

    def parse_primary(self) -> Any:
        if self.at("NUMBER"):
            return NumberE(self.eat().number)
        if self.at("FLOAT"):
            tok = self.eat()
            return FloatE(float(tok.text), tok.text)
        if self.at("TRUE"):
            self.eat()
            return BoolE(True)
        if self.at("FALSE"):
            self.eat()
            return BoolE(False)
        if self.at("STRING"):
            return StringE(self.eat().text)
        if self.at("NAME"):
            return NameE(self.eat().text)
        if self.at("LBRACKET"):
            self.eat()
            elements = []
            self.skip_newlines()
            if not self.at("RBRACKET"):
                while True:
                    self.skip_newlines()
                    elements.append(self.parse_expr())
                    self.skip_newlines()
                    if self.at("COMMA"):
                        self.eat()
                        self.skip_newlines()
                        if self.at("RBRACKET"):
                            break
                        continue
                    break
            self.eat("RBRACKET")
            return ListE(elements)
        if self.at("LPAREN"):
            self.eat()
            if self.at("RPAREN"):
                self.eat()
                return TupleE([])
            expr = self.parse_expr()
            if self.at("COMMA"):
                elements = [expr]
                while self.at("COMMA"):
                    self.eat()
                    if self.at("RPAREN"):
                        break
                    elements.append(self.parse_expr())
                self.eat("RPAREN")
                return TupleE(elements)
            self.eat("RPAREN")
            return expr
        tok = self.cur()
        raise TheaParseError(f"{self.path}:{tok.line}:{tok.col}: unexpected {tok.text!r}")


# --- runtime values --------------------------------------------------------

@dataclass
class Function:
    name: str
    params: list[str]
    body: list[Any]
    env: dict
    defaults: tuple[bool, ...] = ()
    _py_fn: Any = None


@dataclass
class TypeDef:
    name: str
    variants: list


@dataclass
class VariantCtor:
    type_name: str
    name: str
    fields: list[str]


@dataclass
class VariantVal:
    type_name: str
    name: str
    fields: list[str]
    values: list[Any]

    def get(self, field: str) -> Any:
        return self.values[self.fields.index(field)]


@dataclass
class ClassDef:
    name: str
    fields: list[str]
    methods: dict
    env: dict


@dataclass
class Instance:
    cls: ClassDef
    values: dict

    def copy_with(self, updates: dict) -> "Instance":
        merged = dict(self.values)
        merged.update(updates)
        return Instance(self.cls, merged)


@dataclass
class ModuleVal:
    name: str
    env: dict


@dataclass
class MethodRef:
    inst: Instance
    fn: Function


@dataclass
class TailCall:
    fn: Function
    args: list[Any]


@dataclass
class MutableValue:
    value: Any


class Scope(dict):
    """Small lexical frame; globals stay shared instead of copied per call."""

    def __init__(self, parent: dict):
        super().__init__()
        self.parent = parent

    def __missing__(self, key: str) -> Any:
        return self.parent[key]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


SENTINEL = object()


class _TheaSeq:
    __slots__ = ()


class ListCons(_TheaSeq):
    __slots__ = ("item", "rest", "length", "_flat")

    def __init__(self, item: Any, rest: Any, length: int):
        self.item = item
        self.rest = rest
        self.length = length
        self._flat: Optional[list[Any]] = None

    def __len__(self) -> int:
        return self.length

    def __iter__(self):
        return iter(_to_flat_list(self))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LIST_TYPES):
            return len(self) == len(other) and _to_flat_list(self) == _to_flat_list(other)
        return False


class ListView(_TheaSeq):
    __slots__ = ("buf", "start", "end")

    def __init__(self, buf: list[Any], start: int, end: int):
        self.buf = buf
        self.start = start
        self.end = end

    def __len__(self) -> int:
        return self.end - self.start

    def __iter__(self):
        buf, s, e = self.buf, self.start, self.end
        for i in range(s, e):
            yield buf[i]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LIST_TYPES):
            return len(self) == len(other) and _to_flat_list(self) == _to_flat_list(other)
        return False


class ListConcat(_TheaSeq):
    __slots__ = ("left", "right", "length", "_flat")

    def __init__(self, left: Any, right: Any, length: int):
        self.left = left
        self.right = right
        self.length = length
        self._flat: Optional[list[Any]] = None

    def __len__(self) -> int:
        return self.length

    def __iter__(self):
        return iter(_to_flat_list(self))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LIST_TYPES):
            return len(self) == len(other) and _to_flat_list(self) == _to_flat_list(other)
        return False


_LIST_TYPES = (list, ListCons, ListView, ListConcat)


def _to_flat_list(xs: Any) -> list[Any]:
    t = type(xs)
    if t is list:
        return xs
    if t is ListView:
        return xs.buf[xs.start : xs.end]
    if xs._flat is not None:
        return xs._flat
    out: list[Any] = []
    stack: list[Any] = [xs]
    while stack:
        cur = stack.pop()
        ct = type(cur)
        if ct is list:
            out.extend(cur)
        elif ct is ListView:
            out.extend(cur.buf[cur.start : cur.end])
        elif ct is ListCons:
            if cur._flat is not None:
                out.extend(cur._flat)
            else:
                out.append(cur.item)
                stack.append(cur.rest)
        elif ct is ListConcat:
            if cur._flat is not None:
                out.extend(cur._flat)
            else:
                stack.append(cur.right)
                stack.append(cur.left)
    xs._flat = out
    return out


def _fast_list_concat(a: Any, b: Any) -> Any:
    la = len(a)
    if la == 0:
        return b
    lb = len(b)
    if lb == 0:
        return a
    total = la + lb
    if la == 1:
        return ListCons(_fast_head(a), b, total)
    if total <= 8 and type(a) is list and type(b) is list:
        return a + b
    return ListConcat(a, b, total)


_HOST_FAST_NAMES = frozenset((
    "module_working_directory",
    "symbol_map_lookup_at",
    "find_substitution_at",
    "symbol_hash",
    "imported_symbol_in_list",
    "imported_opaque_owner_in_list",
    "module_export_symbol",
    "module_export_opaque_owner",
    "reverse_tokens",
    "join_reversed_list",
    "is_digit_code",
    "is_letter_code",
    "is_name_code",
    "identifier_end",
    "digits_end",
    "keyword_kind",
    "first_kind",
    "first_text",
    "first_number",
    "first_span",
    "linux_bytes",
    "linux_bytes_from",
    "native_u8_bytes",
    "native_uint_bytes_at",
    "linux_contains_int",
    "linux_is_call_placeholder",
    "linux_scan_calls",
    "linux_adjust_relocs",
    "linux_patch_calls",
))

_TRACE_NAMES = frozenset((
    "load_program",
    "load_program_cached",
    "load_module",
    "parse_source",
    "prepare_checked_program",
    "typecheck_program",
    "lower_checked_program",
    "compile_lowered_output",
    "compile_llvm_ir_with_debug",
))


def _fast_add(a: Any, b: Any) -> Any:
    ta, tb = type(a), type(b)
    if ta is int and tb is int:
        r = a + b
        if -INT_SIGN <= r < INT_SIGN:
            return r
        raise TheaAbort("Int overflow")
    if ta is str and tb is str:
        return a + b
    if isinstance(a, _LIST_TYPES) and isinstance(b, _LIST_TYPES):
        return _fast_list_concat(a, b)
    if ta is float or tb is float:
        return float(a) + float(b)
    return checked_int(int(a) + int(b))


def _fast_sub(a: Any, b: Any) -> Any:
    ta, tb = type(a), type(b)
    if ta is int and tb is int:
        r = a - b
        if -INT_SIGN <= r < INT_SIGN:
            return r
        raise TheaAbort("Int overflow")
    if ta is float or tb is float:
        return float(a) - float(b)
    return checked_int(int(a) - int(b))


def _fast_mul(a: Any, b: Any) -> Any:
    ta, tb = type(a), type(b)
    if ta is int and tb is int:
        r = a * b
        if -INT_SIGN <= r < INT_SIGN:
            return r
        raise TheaAbort("Int overflow")
    if ta is float or tb is float:
        return float(a) * float(b)
    return checked_int(int(a) * int(b))


def _fast_div(a: Any, b: Any) -> Any:
    if type(a) is float or type(b) is float:
        return float(a) / float(b)
    return thea_div(int(a), int(b))


def _fast_mod(a: Any, b: Any) -> Any:
    if type(a) is float or type(b) is float:
        return math.fmod(float(a), float(b))
    return thea_mod(int(a), int(b))


def _fast_pow(a: Any, b: Any) -> Any:
    if type(a) is float or type(b) is float:
        return float(a) ** float(b)
    ib = int(b)
    if ib < 0:
        raise TheaAbort("negative integer power")
    return wrap64(pow(int(a), ib, 1 << 64))


def _fast_neg(x: Any) -> Any:
    if type(x) is float:
        return -x
    return checked_int(-int(x))


def _fast_not(x: Any) -> bool:
    if type(x) is not bool:
        raise TheaAbort("not requires Bool")
    return not x


def _fast_bool(x: Any, msg: str) -> bool:
    if type(x) is not bool:
        raise TheaAbort(msg)
    return x


def _fast_eq(a: Any, b: Any) -> bool:
    ta = type(a)
    tb = type(b)
    if ta is tb:
        if ta is int or ta is str or ta is bool or ta is float:
            return a == b
        if ta is VariantVal:
            return a.name == b.name and all(_fast_eq(x, y) for x, y in zip(a.values, b.values))
        if ta is Instance:
            return a.cls.name == b.cls.name and a.values == b.values
        if ta is tuple:
            return len(a) == len(b) and all(_fast_eq(x, y) for x, y in zip(a, b))
        if ta is list:
            return len(a) == len(b) and all(_fast_eq(x, y) for x, y in zip(a, b))
        if isinstance(a, _LIST_TYPES):
            return len(a) == len(b) and all(_fast_eq(x, y) for x, y in zip(_to_flat_list(a), _to_flat_list(b)))
        return a == b
    if isinstance(a, _LIST_TYPES) and isinstance(b, _LIST_TYPES):
        return len(a) == len(b) and all(_fast_eq(x, y) for x, y in zip(_to_flat_list(a), _to_flat_list(b)))
    return False


def _fast_lookup(env: dict, bi: dict, name: str) -> Any:
    try:
        v = env[name]
        return v.value if type(v) is MutableValue else v
    except KeyError:
        v = bi.get(name, SENTINEL)
        if v is not SENTINEL:
            return v
        raise TheaAbort(f"undefined name {name}")


def _fast_set_global(env: dict, name: str, value: Any) -> None:
    prev = env.get(name)
    if type(prev) is MutableValue:
        prev.value = value
    else:
        env[name] = value


def _fast_member(target: Any, name: str) -> Any:
    t = type(target)
    if t is Instance:
        vals = target.values
        if name in vals:
            return vals[name]
        methods = target.cls.methods
        if name in methods:
            return MethodRef(target, methods[name])
        raise TheaAbort(f"no field {name}")
    if t is ModuleVal:
        if name not in target.env:
            raise TheaAbort(f"undefined name {target.name}.{name}")
        return target.env[name]
    if t is VariantVal:
        if name in target.fields:
            return target.get(name)
        raise TheaAbort(f"no field {name}")
    raise TheaAbort(f"member on {t}")


def _fast_index(target: Any, index: Any) -> Any:
    t = type(target)
    if t is str or t is list:
        n = len(target)
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise TheaAbort("string index out of range" if t is str else "list index out of range")
        return target[index]
    if t is ListView:
        n = target.end - target.start
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise TheaAbort("list index out of range")
        return target.buf[target.start + index]
    if isinstance(target, _LIST_TYPES):
        flat = _to_flat_list(target)
        n = len(flat)
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise TheaAbort("list index out of range")
        return flat[index]
    raise TheaAbort("index on non-sequence")


def _fast_slice(target: Any, start: Any, end: Any) -> Any:
    n = len(target)
    s = 0 if start is None else int(start)
    e = n if end is None else int(end)
    if s < 0:
        s += n
    if e < 0:
        e += n
    if s < 0:
        s = 0
    if e < 0:
        e = 0
    if s > n:
        s = n
    if e > n:
        e = n
    if e < s:
        e = s
    t = type(target)
    if t is str:
        return target[s:e]
    if t is ListView:
        if e - s == 0:
            return []
        return ListView(target.buf, target.start + s, target.start + e)
    if t is list:
        if e - s <= 8:
            return target[s:e]
        return ListView(target, s, e)
    flat = _to_flat_list(target)
    if e - s <= 8:
        return flat[s:e]
    return ListView(flat, s, e)


def _fast_tuple_idx(target: Any, idx: int) -> Any:
    if type(target) is not tuple or idx < 0 or idx >= len(target):
        raise TheaAbort(f"tuple index {idx} out of range")
    return target[idx]


def _fast_with(target: Any, updates: dict) -> Instance:
    if type(target) is not Instance:
        raise TheaAbort(".with on non-class")
    return target.copy_with(updates)


def _fast_call(interp: Any, callee: Any, args: list[Any]) -> Any:
    t = type(callee)
    if t is Function:
        return interp.call_fn(callee, args)
    if t is VariantCtor:
        if len(args) != len(callee.fields):
            raise TheaAbort(f"{callee.name} expected {len(callee.fields)} fields, got {len(args)}")
        return VariantVal(callee.type_name, callee.name, callee.fields, args)
    if t is ClassDef:
        if len(args) != len(callee.fields):
            raise TheaAbort(f"{callee.name} expected {len(callee.fields)} fields")
        return Instance(callee, dict(zip(callee.fields, args)))
    if t is MethodRef:
        return interp.call_fn(callee.fn, [callee.inst, *args])
    if callable(callee):
        return callee(*args)
    raise TheaAbort(f"cannot call {t}")


def _fast_tail_call(interp: Any, callee: Any, args: list[Any]) -> Any:
    t = type(callee)
    if t is Function:
        return TailCall(callee, args)
    if t is MethodRef:
        return TailCall(callee.fn, [callee.inst, *args])
    return _fast_call(interp, callee, args)


def _fast_head(xs: Any) -> Any:
    t = type(xs)
    if t is ListCons:
        return xs.item
    if t is ListView:
        if xs.start >= xs.end:
            raise TheaAbort("head of empty list")
        return xs.buf[xs.start]
    if t is list:
        if not xs:
            raise TheaAbort("head of empty list")
        return xs[0]
    if t is ListConcat:
        if xs.length == 0:
            raise TheaAbort("head of empty list")
        if xs._flat is not None:
            return xs._flat[0]
        cur = xs
        while type(cur) is ListConcat:
            cur = cur.left if len(cur.left) > 0 else cur.right
        return _fast_head(cur)
    raise TheaAbort("head of empty list")


def _fast_tail(xs: Any) -> Any:
    t = type(xs)
    if t is ListCons:
        return xs.rest
    if t is ListView:
        if xs.start >= xs.end:
            raise TheaAbort("tail of empty list")
        s = xs.start + 1
        if s >= xs.end:
            return []
        return ListView(xs.buf, s, xs.end)
    if t is list:
        n = len(xs)
        if n == 0:
            raise TheaAbort("tail of empty list")
        if n == 1:
            return []
        if n <= 8:
            return xs[1:]
        return ListView(xs, 1, n)
    if t is ListConcat:
        if xs.length == 0:
            raise TheaAbort("tail of empty list")
        flat = _to_flat_list(xs)
        if len(flat) == 1:
            return []
        return ListView(flat, 1, len(flat))
    raise TheaAbort("tail of empty list")


def _fast_byte_at(value: Any, index: Any) -> int:
    if type(value) is not str or type(index) is not int:
        raise TheaAbort("byte_at received an invalid native value")
    n = len(value)
    at = index + n if index < 0 else index
    if at < 0 or at >= n:
        raise TheaAbort(f"index {index} is out of bounds for length {n}")
    return ord(value[at]) & 255


def _fast_match_ctor(target: Any, name: str, arity: int) -> Any:
    t = type(target)
    if t is VariantVal:
        if target.name != name:
            return None
        if len(target.values) != arity:
            raise TheaAbort(f"match arity {name}")
        return target.values
    if t is Instance:
        if target.cls.name != name:
            return None
        if len(target.cls.fields) != arity:
            raise TheaAbort(f"match arity {name}")
        return [target.values[f] for f in target.cls.fields]
    return None


def _fast_match_pat(interp: Any, pat: Any, target: Any) -> Any:
    cand: dict[str, Any] = {}
    if interp.match_pattern(pat, target, cand):
        return cand
    return None


def _collect_pat_names(pat: Any, out: list[str]) -> None:
    if isinstance(pat, VarPat):
        out.append(pat.name)
    elif isinstance(pat, (CtorPat, TuplePat)):
        for sp in pat.args:
            _collect_pat_names(sp, out)


def _ast_is_compilable(stmts: list[Any]) -> bool:
    def check_expr(e: Any, top_rhs: bool = False) -> bool:
        if isinstance(e, (IfS, MatchS)):
            return top_rhs and check_stmt(e)
        if isinstance(e, (ListE, TupleE)):
            return all(check_expr(x) for x in e.elements)
        if isinstance(e, UnaryE):
            return check_expr(e.right)
        if isinstance(e, BinaryE):
            return check_expr(e.left) and check_expr(e.right)
        if isinstance(e, ConditionalE):
            return check_expr(e.condition) and check_expr(e.consequent) and check_expr(e.alternative)
        if isinstance(e, CallE):
            if e.named and not (isinstance(e.callee, MemberE) and e.callee.name == "with"):
                return False
            return check_expr(e.callee) and all(check_expr(a) for a in e.args) and all(check_expr(v) for _, v in e.named)
        if isinstance(e, (MemberE, TupleIndexE)):
            return check_expr(e.target)
        if isinstance(e, IndexE):
            return check_expr(e.target) and check_expr(e.index)
        if isinstance(e, SliceE):
            return check_expr(e.target) and (e.start is None or check_expr(e.start)) and (e.end is None or check_expr(e.end))
        if isinstance(e, RangeE):
            return check_expr(e.start) and check_expr(e.end)
        return True

    def check_stmt(s: Any) -> bool:
        if isinstance(s, FnS):
            return False
        if isinstance(s, (MutS, BindS, TupleBindS)):
            return check_expr(s.value, True)
        if isinstance(s, ReturnS):
            return s.value is None or check_expr(s.value, True)
        if isinstance(s, ExprS):
            return check_expr(s.value, True)
        if isinstance(s, IfS):
            return check_expr(s.condition) and all(check_stmt(x) for x in s.body) and all(check_stmt(x) for x in s.alternative)
        if isinstance(s, MatchS):
            return check_expr(s.target) and all(all(check_stmt(x) for x in body) for _, body in s.arms)
        if isinstance(s, ForS):
            return check_expr(s.sequence) and all(check_stmt(x) for x in s.body)
        if isinstance(s, WhileS):
            return check_expr(s.condition) and all(check_stmt(x) for x in s.body)
        return True

    return all(check_stmt(s) for s in stmts)


def _compile_thea_fn(interp: Any, fn: Function) -> Any:
    if not _ast_is_compilable(fn.body):
        return False

    counter = [0]
    has_self_tail = [False]
    allow_self_tail = fn.name not in _HOST_FAST_NAMES and fn.env.get(fn.name) is fn

    def fresh(prefix: str = "v") -> str:
        n = counter[0]
        counter[0] = n + 1
        return f"_{prefix}{n}"

    ns: dict[str, Any] = {
        "_env": fn.env,
        "_bi": interp.builtins,
        "_self_fn": fn,
        "_fast_add": _fast_add,
        "_fast_sub": _fast_sub,
        "_fast_mul": _fast_mul,
        "_fast_div": _fast_div,
        "_fast_mod": _fast_mod,
        "_fast_pow": _fast_pow,
        "_fast_neg": _fast_neg,
        "_fast_not": _fast_not,
        "_fast_bool": _fast_bool,
        "_fast_eq": _fast_eq,
        "_fast_lookup": _fast_lookup,
        "_fast_set_global": _fast_set_global,
        "_fast_member": _fast_member,
        "_fast_index": _fast_index,
        "_fast_slice": _fast_slice,
        "_fast_tuple_idx": _fast_tuple_idx,
        "_fast_with": _fast_with,
        "_fast_call": _fast_call,
        "_fast_tail_call": _fast_tail_call,
        "_fast_head": _fast_head,
        "_fast_tail": _fast_tail,
        "_fast_byte_at": _fast_byte_at,
        "_fast_match_ctor": _fast_match_ctor,
        "_fast_match_pat": _fast_match_pat,
        "wrap64": wrap64,
        "VariantVal": VariantVal,
        "Instance": Instance,
        "TailCall": TailCall,
        "TheaAbort": TheaAbort,
    }
    const_cache: dict[tuple[type, Any], str] = {}

    def add_const(val: Any, prefix: str = "c") -> str:
        key = (type(val), val) if isinstance(val, (str, float)) else (type(val), id(val))
        existing = const_cache.get(key)
        if existing is not None:
            return existing
        cname = fresh(prefix)
        ns[cname] = val
        const_cache[key] = cname
        return cname

    param_vars = [fresh("p") for _ in fn.params]
    init_scope: dict[str, tuple[str, bool]] = {p: (pv, False) for p, pv in zip(fn.params, param_vars)}

    def emit_expr(expr: Any, scope: dict[str, tuple[str, bool]]) -> str:
        t = type(expr)
        if t is NumberE:
            return repr(expr.value)
        if t is FloatE:
            if math.isfinite(expr.value):
                return repr(expr.value)
            return add_const(expr.value, "f")
        if t is BoolE:
            return "True" if expr.value else "False"
        if t is StringE:
            if len(expr.value) <= 48 and expr.value.isascii() and expr.value.isprintable():
                return repr(expr.value)
            return add_const(expr.value, "s")
        if t is ListE:
            return "[" + ", ".join(emit_expr(el, scope) for el in expr.elements) + "]"
        if t is TupleE:
            if len(expr.elements) == 1:
                return f"({emit_expr(expr.elements[0], scope)},)"
            return "(" + ", ".join(emit_expr(el, scope) for el in expr.elements) + ")"
        if t is TupleIndexE:
            return f"_fast_tuple_idx({emit_expr(expr.target, scope)}, {expr.index})"
        if t is RangeE:
            s = emit_expr(expr.start, scope)
            e = emit_expr(expr.end, scope)
            if expr.inclusive:
                return f"range(int({s}), int({e}) + 1)"
            return f"range(int({s}), int({e}))"
        if t is NameE:
            slot = scope.get(expr.name)
            if slot is not None:
                return slot[0]
            v = fn.env.get(expr.name, SENTINEL)
            if v is not SENTINEL and type(v) is not MutableValue:
                if type(v) in (int, bool):
                    return repr(v)
                return add_const(v, "g")
            if v is SENTINEL and expr.name in interp.builtins:
                bv = interp.builtins[expr.name]
                if type(bv) is int:
                    return repr(bv)
                return add_const(bv, "b")
            return f"_fast_lookup(_env, _bi, {expr.name!r})"
        if t is UnaryE:
            r = emit_expr(expr.right, scope)
            if expr.op == "-":
                return f"_fast_neg({r})"
            if expr.op == "~":
                return f"wrap64(~int({r}))"
            return f"_fast_not({r})"
        if t is BinaryE:
            op = expr.op
            l = emit_expr(expr.left, scope)
            r = emit_expr(expr.right, scope)
            if op == "and":
                return f"(bool({r}) if ({l}) else False)"
            if op == "or":
                return f"(True if ({l}) else bool({r}))"
            if op == "+":
                return f"_fast_add({l}, {r})"
            if op == "-":
                return f"_fast_sub({l}, {r})"
            if op == "*":
                return f"_fast_mul({l}, {r})"
            if op == "/":
                return f"_fast_div({l}, {r})"
            if op == "%":
                return f"_fast_mod({l}, {r})"
            if op == "**":
                return f"_fast_pow({l}, {r})"
            if op == "<<":
                return f"wrap64(int({l}) << (int({r}) & 63))"
            if op == ">>":
                return f"wrap64(int({l}) >> (int({r}) & 63))"
            if op == "&":
                return f"wrap64(int({l}) & int({r}))"
            if op == "|":
                return f"wrap64(int({l}) | int({r}))"
            if op == "^":
                return f"wrap64(int({l}) ^ int({r}))"
            if op == "==":
                return f"_fast_eq({l}, {r})"
            if op == "!=":
                return f"(not _fast_eq({l}, {r}))"
            return f"(({l}) {op} ({r}))"
        if t is ConditionalE:
            c = emit_expr(expr.condition, scope)
            a = emit_expr(expr.consequent, scope)
            b = emit_expr(expr.alternative, scope)
            return f"({a} if ({c}) else {b})"
        if t is MemberE:
            return f"_fast_member({emit_expr(expr.target, scope)}, {expr.name!r})"
        if t is IndexE:
            return f"_fast_index({emit_expr(expr.target, scope)}, {emit_expr(expr.index, scope)})"
        if t is SliceE:
            tgt = emit_expr(expr.target, scope)
            s = "None" if expr.start is None else emit_expr(expr.start, scope)
            e = "None" if expr.end is None else emit_expr(expr.end, scope)
            return f"_fast_slice({tgt}, {s}, {e})"
        if t is CallE:
            return emit_call(expr, scope, tail=False)
        raise TheaAbort(f"cannot compile expr {t}")

    def emit_call(expr: CallE, scope: dict[str, tuple[str, bool]], tail: bool) -> str:
        if isinstance(expr.callee, MemberE) and expr.callee.name == "with":
            tgt = emit_expr(expr.callee.target, scope)
            upd = ", ".join(f"{k!r}: {emit_expr(v, scope)}" for k, v in expr.named)
            return f"_fast_with({tgt}, {{{upd}}})"
        arg_codes = [emit_expr(a, scope) for a in expr.args]
        if isinstance(expr.callee, NameE) and expr.callee.name not in scope:
            cname = expr.callee.name
            v = fn.env.get(cname, SENTINEL)
            if type(v) is VariantCtor and len(arg_codes) == len(v.fields):
                vc = add_const(v, "vc")
                return f"VariantVal({vc}.type_name, {vc}.name, {vc}.fields, [{', '.join(arg_codes)}])"
            if type(v) is ClassDef and len(arg_codes) == len(v.fields):
                cc = add_const(v, "cls")
                pairs = ", ".join(f"{f!r}: {ac}" for f, ac in zip(v.fields, arg_codes))
                return f"Instance({cc}, {{{pairs}}})"
            if type(v) is Function:
                fc = add_const(v, "fn")
                if tail:
                    return f"TailCall({fc}, [{', '.join(arg_codes)}])"
                return f"_interp.call_fn({fc}, [{', '.join(arg_codes)}])"
            if v is SENTINEL and cname in interp.builtins:
                if cname == "len" and len(arg_codes) == 1:
                    return f"len({arg_codes[0]})"
                if cname == "head" and len(arg_codes) == 1:
                    return f"_fast_head({arg_codes[0]})"
                if cname == "tail" and len(arg_codes) == 1:
                    return f"_fast_tail({arg_codes[0]})"
                if cname == "byte_at" and len(arg_codes) == 2:
                    return f"_fast_byte_at({arg_codes[0]}, {arg_codes[1]})"
                if cname == "wrapping_add" and len(arg_codes) == 2:
                    return f"wrap64({arg_codes[0]} + {arg_codes[1]})"
                if cname == "wrapping_sub" and len(arg_codes) == 2:
                    return f"wrap64({arg_codes[0]} - {arg_codes[1]})"
                if cname == "wrapping_mul" and len(arg_codes) == 2:
                    return f"wrap64({arg_codes[0]} * {arg_codes[1]})"
                bc = add_const(interp.builtins[cname], "bi")
                return f"{bc}({', '.join(arg_codes)})"
        callee_code = emit_expr(expr.callee, scope)
        helper = "_fast_tail_call" if tail else "_fast_call"
        return f"{helper}(_interp, {callee_code}, [{', '.join(arg_codes)}])"

    lines: list[str] = []

    def emit_ret_expr(expr: Any, scope: dict[str, tuple[str, bool]], indent: str, in_loop: bool) -> None:
        if isinstance(expr, (IfS, MatchS)):
            emit_stmt(expr, scope, "__RET__", indent, in_loop)
            return
        if isinstance(expr, ConditionalE):
            lines.append(f"{indent}if {emit_expr(expr.condition, scope)}:")
            emit_ret_expr(expr.consequent, scope, indent + "  ", in_loop)
            lines.append(f"{indent}else:")
            emit_ret_expr(expr.alternative, scope, indent + "  ", in_loop)
            return
        if isinstance(expr, CallE):
            if (allow_self_tail and not in_loop and not expr.named
                    and isinstance(expr.callee, NameE) and expr.callee.name == fn.name
                    and expr.callee.name not in scope and len(expr.args) == len(fn.params)):
                has_self_tail[0] = True
                arg_codes = [emit_expr(a, scope) for a in expr.args]
                if len(param_vars) == 1:
                    lines.append(f"{indent}{param_vars[0]} = {arg_codes[0]}")
                elif len(param_vars) > 1:
                    lines.append(f"{indent}{', '.join(param_vars)} = {', '.join(arg_codes)}")
                lines.append(f"{indent}continue")
                return
            lines.append(f"{indent}return {emit_call(expr, scope, tail=True)}")
            return
        lines.append(f"{indent}return {emit_expr(expr, scope)}")

    def emit_assign_target(val_code: str, target: Optional[str], indent: str) -> None:
        if target is None:
            lines.append(f"{indent}{val_code}")
        elif target == "__RET__":
            lines.append(f"{indent}return {val_code}")
        else:
            lines.append(f"{indent}{target} = {val_code}")

    def emit_block(body: list[Any], scope: dict[str, tuple[str, bool]], target: Optional[str], indent: str, in_loop: bool) -> None:
        if not body:
            if target is None:
                lines.append(f"{indent}pass")
            elif target == "__RET__":
                lines.append(f"{indent}return None")
            else:
                lines.append(f"{indent}{target} = None")
            return
        last = len(body) - 1
        for idx, st in enumerate(body):
            emit_stmt(st, scope, target if idx == last else None, indent, in_loop)

    def emit_stmt(stmt: Any, scope: dict[str, tuple[str, bool]], target: Optional[str], indent: str, in_loop: bool) -> None:
        t = type(stmt)
        if t is ReturnS:
            if stmt.value is None:
                lines.append(f"{indent}return 0")
            else:
                emit_ret_expr(stmt.value, scope, indent, in_loop)
            return
        if t is BreakS:
            lines.append(f"{indent}break")
            return
        if t is ContinueS:
            lines.append(f"{indent}continue")
            return
        if t is MutS:
            pv = fresh("m")
            if isinstance(stmt.value, (IfS, MatchS)):
                emit_stmt(stmt.value, scope, pv, indent, in_loop)
            else:
                lines.append(f"{indent}{pv} = {emit_expr(stmt.value, scope)}")
            scope[stmt.name] = (pv, True)
            if target is not None:
                emit_assign_target(pv, target, indent)
            return
        if t is BindS:
            existing = scope.get(stmt.name)
            if existing is not None and existing[1]:
                pv = existing[0]
                if isinstance(stmt.value, (IfS, MatchS)):
                    tmp = fresh("t")
                    emit_stmt(stmt.value, scope, tmp, indent, in_loop)
                    lines.append(f"{indent}{pv} = {tmp}")
                else:
                    lines.append(f"{indent}{pv} = {emit_expr(stmt.value, scope)}")
            elif existing is None and type(fn.env.get(stmt.name)) is MutableValue:
                tmp = fresh("t")
                if isinstance(stmt.value, (IfS, MatchS)):
                    emit_stmt(stmt.value, scope, tmp, indent, in_loop)
                else:
                    lines.append(f"{indent}{tmp} = {emit_expr(stmt.value, scope)}")
                lines.append(f"{indent}_fast_set_global(_env, {stmt.name!r}, {tmp})")
                pv = tmp
            else:
                pv = fresh("v")
                if isinstance(stmt.value, (IfS, MatchS)):
                    emit_stmt(stmt.value, scope, pv, indent, in_loop)
                else:
                    lines.append(f"{indent}{pv} = {emit_expr(stmt.value, scope)}")
                scope[stmt.name] = (pv, False)
            if target is not None:
                emit_assign_target(pv, target, indent)
            return
        if t is TupleBindS:
            tv = fresh("tp")
            if isinstance(stmt.value, (IfS, MatchS)):
                emit_stmt(stmt.value, scope, tv, indent, in_loop)
            else:
                lines.append(f"{indent}{tv} = {emit_expr(stmt.value, scope)}")
            lines.append(f"{indent}if type({tv}) is not tuple or len({tv}) != {len(stmt.names)}:")
            lines.append(f"{indent}  raise TheaAbort('tuple binding arity mismatch')")
            for idx, name in enumerate(stmt.names):
                if name == "_":
                    continue
                existing = scope.get(name)
                if existing is not None and existing[1]:
                    lines.append(f"{indent}{existing[0]} = {tv}[{idx}]")
                else:
                    pv = fresh("v")
                    lines.append(f"{indent}{pv} = {tv}[{idx}]")
                    scope[name] = (pv, False)
            if target is not None:
                emit_assign_target(tv, target, indent)
            return
        if t is ForS:
            lv = fresh("fi")
            lines.append(f"{indent}for {lv} in {emit_expr(stmt.sequence, scope)}:")
            inner = dict(scope)
            inner[stmt.name] = (lv, False)
            emit_block(stmt.body, inner, None, indent + "  ", True)
            if target is not None:
                emit_assign_target("0", target, indent)
            return
        if t is WhileS:
            if type(stmt.condition) is BoolE and stmt.condition.value is True:
                lines.append(f"{indent}while True:")
            else:
                lines.append(f"{indent}while _fast_bool({emit_expr(stmt.condition, scope)}, 'while requires Bool'):")
            emit_block(stmt.body, dict(scope), None, indent + "  ", True)
            if target is not None:
                emit_assign_target("0", target, indent)
            return
        if t is ExprS:
            if target == "__RET__":
                emit_ret_expr(stmt.value, scope, indent, in_loop)
            elif isinstance(stmt.value, (IfS, MatchS)):
                emit_stmt(stmt.value, scope, target, indent, in_loop)
            else:
                emit_assign_target(emit_expr(stmt.value, scope), target, indent)
            return
        if t is IfS:
            lines.append(f"{indent}if _fast_bool({emit_expr(stmt.condition, scope)}, 'if requires Bool'):")
            emit_block(stmt.body, dict(scope), target, indent + "  ", in_loop)
            if stmt.alternative:
                lines.append(f"{indent}else:")
                emit_block(stmt.alternative, dict(scope), target, indent + "  ", in_loop)
            elif target is not None:
                lines.append(f"{indent}else:")
                emit_assign_target("None", target, indent + "  ")
            return
        if t is MatchS:
            mv = fresh("m")
            lines.append(f"{indent}{mv} = {emit_expr(stmt.target, scope)}")
            unconditional = False
            for idx, (pat, body) in enumerate(stmt.arms):
                kw = "if" if idx == 0 else "elif"
                arm_scope = dict(scope)
                if type(pat) is WildPat:
                    if idx == 0:
                        lines.append(f"{indent}if True:")
                    else:
                        lines.append(f"{indent}else:")
                    emit_block(body, arm_scope, target, indent + "  ", in_loop)
                    unconditional = True
                    break
                if type(pat) is VarPat:
                    if idx == 0:
                        lines.append(f"{indent}if True:")
                    else:
                        lines.append(f"{indent}else:")
                    pv = fresh("v")
                    lines.append(f"{indent}  {pv} = {mv}")
                    arm_scope[pat.name] = (pv, False)
                    emit_block(body, arm_scope, target, indent + "  ", in_loop)
                    unconditional = True
                    break
                if type(pat) is LitPat:
                    lit = add_const(pat.value, "lit") if type(pat.value) is str else repr(pat.value)
                    lines.append(f"{indent}{kw} _fast_eq({mv}, {lit}):")
                    emit_block(body, arm_scope, target, indent + "  ", in_loop)
                    continue
                if type(pat) is CtorPat and all(type(sp) in (VarPat, WildPat) for sp in pat.args):
                    vals_var = fresh("mv")
                    lines.append(f"{indent}{kw} ({vals_var} := _fast_match_ctor({mv}, {pat.name!r}, {len(pat.args)})) is not None:")
                    for aidx, sp in enumerate(pat.args):
                        if type(sp) is VarPat:
                            pv = fresh("v")
                            lines.append(f"{indent}  {pv} = {vals_var}[{aidx}]")
                            arm_scope[sp.name] = (pv, False)
                    emit_block(body, arm_scope, target, indent + "  ", in_loop)
                    continue
                pc = add_const(pat, "pat")
                cand_var = fresh("mc")
                lines.append(f"{indent}{kw} ({cand_var} := _fast_match_pat(_interp, {pc}, {mv})) is not None:")
                bnames: list[str] = []
                _collect_pat_names(pat, bnames)
                for bname in bnames:
                    pv = fresh("v")
                    lines.append(f"{indent}  {pv} = {cand_var}[{bname!r}]")
                    arm_scope[bname] = (pv, False)
                emit_block(body, arm_scope, target, indent + "  ", in_loop)
            if not unconditional:
                lines.append(f"{indent}else:" if stmt.arms else f"{indent}if True:")
                lines.append(f"{indent}  raise TheaAbort(f'unmatched value in match: {{type({mv}).__name__}}')")
            return
        raise TheaAbort(f"cannot compile stmt {t}")

    emit_block(fn.body, init_scope, "__RET__", "    ", False)

    header = [f"def _compiled_fn(_interp, _args):"]
    header.append(f"  if len(_args) != {len(fn.params)}:")
    header.append(f"    raise TheaAbort({f'{fn.name} expected {len(fn.params)} args, got '!r} + str(len(_args)))")
    if len(param_vars) == 1:
        header.append(f"  {param_vars[0]} = _args[0]")
    elif len(param_vars) > 1:
        header.append(f"  {', '.join(param_vars)} = _args")
    if has_self_tail[0]:
        header.append("  while True:")
        src = "\n".join(header + lines)
    else:
        src = "\n".join(header + [line[2:] for line in lines])
    exec(compile(src, f"<thea:{fn.name}>", "exec"), ns)
    return ns["_compiled_fn"]


# Recovery shortcuts stay restricted to the actual compiler functions and
# canonical runtime metadata. Unsupported inputs retain the Thea match/errors.
_RECOVERY_TRIE_NAMES = ("symbol_map_lookup_at", "find_substitution_at")


def _recovery_trie_constructor(env, name, type_name, fields):
    value = env.get(name)
    if (type(value) is VariantCtor and value.name == name
            and value.type_name == type_name and type(value.fields) is list
            and value.fields == fields):
        return value
    return None


def _recovery_trie_variant(value, constructor):
    return (type(value) is VariantVal
            and value.name == constructor.name
            and value.type_name == constructor.type_name
            and value.fields is constructor.fields
            and type(value.values) is list
            and len(value.values) == len(constructor.fields))


def _recovery_trie_make(constructor, values):
    return VariantVal(constructor.type_name, constructor.name, constructor.fields, values)


def _recovery_trie_lookup(self, fn, args):
    name = fn.name
    if name not in _RECOVERY_TRIE_NAMES:
        return SENTINEL
    module_name = 'checker_context' if name == _RECOVERY_TRIE_NAMES[0] else 'type_system'
    stem = os.path.join(self._source_root(), 'compiler', 'analysis', module_name)
    module = self.modules.get(stem + '.thea') or self.modules.get(stem + '.th')
    if module is None or module.env.get(name) is not fn:
        return SENTINEL
    expected_arity = 4 if name == _RECOVERY_TRIE_NAMES[0] else 3
    if (len(args) != expected_arity or type(args[0]) is not int
            or not 0 <= args[0] < INT_SIGN):
        return SENTINEL
    index = args[0]
    env = fn.env
    if name == _RECOVERY_TRIE_NAMES[0]:
        _, space, query, node = args
        if (type(space) is not int or not -INT_SIGN <= space < INT_SIGN
                or type(query) is not str):
            return SENTINEL
        empty = _recovery_trie_constructor(env, 'EmptySymbolMap', 'SymbolMap', [])
        branch = _recovery_trie_constructor(env, 'SymbolMapNode', 'SymbolMap', ['entries', 'zero', 'one'])
        branch8 = _recovery_trie_constructor(env, 'SymbolMapNode8', 'SymbolMap', ['entries', 'c0', 'c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7'])
        layered = _recovery_trie_constructor(env, 'LayeredSymbolMap', 'SymbolMap', ['primary', 'fallback'])
        missing = _recovery_trie_constructor(env, 'SymbolMissing', 'SymbolLookup', [])
        found = _recovery_trie_constructor(env, 'SymbolFound', 'SymbolLookup', ['value'])
        entry_class = env.get('SymbolEntry')
        if (any(item is None for item in (empty, branch, missing, found))
                or type(entry_class) is not ClassDef
                or entry_class.name != 'SymbolEntry'
                or entry_class.fields != ['space', 'name', 'value']):
            return SENTINEL

        def scan_entries(entries):
            if not isinstance(entries, _LIST_TYPES):
                return SENTINEL
            for entry in _to_flat_list(entries):
                if (type(entry) is not Instance or entry.cls is not entry_class
                        or type(entry.values) is not dict):
                    return SENTINEL
                try:
                    entry_space = entry.values['space']
                    entry_name = entry.values['name']
                    value = entry.values['value']
                except KeyError:
                    return SENTINEL
                if (type(entry_space) is not int
                        or not -INT_SIGN <= entry_space < INT_SIGN
                        or type(entry_name) is not str):
                    return SENTINEL
                if entry_space == space and entry_name == query:
                    return _recovery_trie_make(found, [value])
            return _recovery_trie_make(missing, [])

        def lookup_node(cur_id, cur):
            while True:
                if _recovery_trie_variant(cur, empty):
                    return _recovery_trie_make(missing, [])
                if branch8 is not None and _recovery_trie_variant(cur, branch8):
                    if cur_id == 0:
                        return scan_entries(cur.values[0])
                    cur = cur.values[1 + (cur_id & 7)]
                    cur_id >>= 3
                    continue
                if _recovery_trie_variant(cur, branch):
                    if cur_id == 0:
                        return scan_entries(cur.values[0])
                    cur = cur.values[2 if (cur_id & 1) else 1]
                    cur_id >>= 1
                    continue
                if layered is not None and _recovery_trie_variant(cur, layered):
                    res = lookup_node(cur_id, cur.values[0])
                    if res is SENTINEL:
                        return SENTINEL
                    if res.name == 'SymbolFound':
                        return res
                    cur = cur.values[1]
                    continue
                return SENTINEL

        return lookup_node(index, node)
    _, original_id, node = args
    if type(original_id) is not int or not -INT_SIGN <= original_id < INT_SIGN:
        return SENTINEL
    empty = _recovery_trie_constructor(env, 'EmptyTypeBindings', 'TypeBindings', [])
    branch = _recovery_trie_constructor(env, 'TypeBindingsNode', 'TypeBindings', ['present', 'value', 'zero', 'one'])
    branch8 = _recovery_trie_constructor(env, 'TypeBindingsNode8', 'TypeBindings', ['present', 'value', 'c0', 'c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7'])
    variable = _recovery_trie_constructor(env, 'VariableType', 'TypeNode', ['id'])
    if any(item is None for item in (empty, branch, variable)):
        return SENTINEL
    while True:
        if _recovery_trie_variant(node, empty):
            return _recovery_trie_make(variable, [original_id])
        if branch8 is not None and _recovery_trie_variant(node, branch8):
            if index == 0:
                present, value = node.values[0], node.values[1]
                if type(present) is not bool:
                    return SENTINEL
                return value if present else _recovery_trie_make(variable, [original_id])
            node = node.values[2 + (index & 7)]
            index >>= 3
            continue
        if not _recovery_trie_variant(node, branch):
            return SENTINEL
        present, value, zero, one = node.values
        if index == 0:
            if type(present) is not bool:
                return SENTINEL
            return value if present else _recovery_trie_make(variable, [original_id])
        node = one if index & 1 else zero
        index >>= 1


def _absolute_module_path(path: str) -> str:
    """Use the same drive spelling as normalize_path in the native loader."""
    absolute = os.path.abspath(path)
    if os.name == "nt" and absolute[1:2] == ":":
        return absolute[0].upper() + absolute[1:]
    return absolute


def _module_source(stem: str) -> Optional[str]:
    """Match the self-hosted loader's per-directory legacy-first ordering."""
    for suffix in (".thea", ".th"):
        path = stem + suffix
        if os.path.isfile(path):
            return path
    return None


class Interpreter:
    def __init__(self, library_root: str, argv: list[str]):
        self.library_root = _absolute_module_path(library_root)
        self.argv = argv
        self.modules: dict[str, ModuleVal] = {}
        self.loading: set[str] = set()
        self.builtins = self.make_builtins()

    def load_module(self, dotted: str, importer_path: Optional[str]) -> ModuleVal:
        path = self.resolve(dotted, importer_path)
        if path == "<virtual:stdlib>":
            return self.modules.setdefault(path, ModuleVal("stdlib", {}))
        key = _absolute_module_path(path)
        if key in self.modules:
            return self.modules[key]
        if key in self.loading:
            raise TheaAbort(f"import cycle: {dotted}")
        self.loading.add(key)
        source = Path(path).read_bytes().decode("latin-1")
        tokens = lex(source, path)
        ast = Parser(tokens, path).parse_module()
        env: dict[str, Any] = {}
        mod = ModuleVal(dotted, env)
        self.modules[key] = mod
        # Publish declarations and literal constants before loading children.
        # Package facades and their child modules can import each other; the
        # native loader resolves that cycle from interfaces before execution.
        for stmt in ast.statements:
            if isinstance(stmt, FnS):
                env[stmt.name] = Function(stmt.name, stmt.params, stmt.body, env, stmt.defaults)
            elif isinstance(stmt, TypeS):
                env[stmt.name] = TypeDef(stmt.name, stmt.variants)
                for vname, fields in stmt.variants:
                    env[vname] = VariantCtor(stmt.name, vname, fields)
            elif isinstance(stmt, ClassS):
                methods = {}
                for method in stmt.methods:
                    methods[method.name] = Function(method.name, method.params, method.body, env, method.defaults)
                env[stmt.name] = ClassDef(stmt.name, stmt.fields, methods, env)
            elif isinstance(stmt, BindS) and isinstance(
                stmt.value, (NumberE, FloatE, BoolE, StringE)
            ):
                env[stmt.name] = self.eval_expr(stmt.value, env)
        # Publishing first breaks interface cycles, but imported helpers must
        # not replace this module's own declarations (for example the two
        # different generic_type_key helpers in analysis and IR lowering).
        declarations = dict(env)
        for item in ast.imports:
            self.apply_import(item, env, path)
        env.update(declarations)
        for stmt in ast.statements:
            if isinstance(stmt, (FnS, TypeS, ClassS)):
                continue
            self.exec_stmt(stmt, env)
        self.loading.discard(key)
        return mod

    def _shipped_root(self) -> str:
        sibling = os.path.normpath(os.path.join(self.library_root, "..", "library"))
        markers = (("core", "option"), ("metal", "metal"), ("option",))
        for root in (self.library_root, sibling):
            if any(_module_source(os.path.join(root, *marker)) for marker in markers):
                return root
        return self.library_root

    def _source_root(self) -> str:
        sibling = os.path.normpath(os.path.join(self.library_root, "..", "src"))
        for root in (self.library_root, sibling):
            if _module_source(os.path.join(root, "compiler", "main")) or _module_source(os.path.join(root, "language", "program", "builtins")):
                return root
        return self.library_root

    def _resolve_shipped(self, dotted: str) -> Optional[str]:
        shipped = self._shipped_root()
        parts = dotted.split(".")
        stem = os.path.join(shipped, *parts)
        found = _module_source(stem) or _module_source(os.path.join(stem, parts[-1]))
        if not found and (moved := moved_stem(dotted)):
            found = _module_source(os.path.join(shipped, *moved))
        return found

    def resolve(self, dotted: str, importer_path: Optional[str]) -> str:
        if dotted in ("stdlib", "thea.stdlib"):
            return "<virtual:stdlib>"
        rel = dotted.replace(".", "/")
        for prefix in ("thea.stdlib.", "stdlib."):
            if dotted.startswith(prefix):
                found = self._resolve_shipped(dotted[len(prefix):])
                if found:
                    return found
                raise TheaAbort(f"cannot resolve {dotted} from {self.library_root}")
        if dotted == "thea" or dotted.startswith("thea."):
            tail = dotted[len("thea."):] if dotted.startswith("thea.") else ""
            if tail:
                found = self._resolve_shipped(tail)
                if found:
                    return found
            candidate = _module_source(os.path.join(self._source_root(), tail.replace(".", "/") if tail else "thea"))
            if candidate:
                return candidate
            raise TheaAbort(f"cannot resolve {dotted} from {self.library_root}")
        if importer_path:
            importer_path = _absolute_module_path(importer_path)
        if dotted in SHIPPED_STEMS or dotted in FACADES:
            found = self._resolve_shipped(dotted)
            if found and found != importer_path:
                if importer_path and dotted in ("metal", "cuda", "hip"):
                    local = _module_source(os.path.join(os.path.dirname(importer_path), rel))
                    if local and local != found:
                        raise TheaAbort(f"module '{dotted}' exists locally and in the installed library; use an explicit qualified import")
                return found
        if importer_path:
            base = os.path.dirname(importer_path)
            candidate = _module_source(os.path.join(base, rel))
            if candidate:
                return candidate
            if os.path.basename(base) == dotted:
                candidate = _module_source(base)
                if candidate:
                    return candidate
            package = os.path.splitext(importer_path)[0]
            candidate = _module_source(os.path.join(package, rel))
            if candidate:
                return candidate
        found = self._resolve_shipped(dotted)
        if found:
            return found
        candidate = _module_source(os.path.join(self._source_root(), rel))
        if candidate:
            return candidate
        raise TheaAbort(f"cannot resolve {dotted} imported from {importer_path or '<root>'}")

    def apply_import(self, item: Any, env: dict, importer_path: str) -> None:
        if isinstance(item, ImportNS):
            imported = env.get(item.module)
            if not isinstance(imported, ModuleVal):
                imported = self.load_module(item.module, importer_path)
            env[item.alias] = imported
            return
        imported = env.get(item.module)
        if not isinstance(imported, ModuleVal):
            imported = self.load_module(item.module, importer_path)
        if item.star:
            for name, value in imported.env.items():
                env[name] = value
            return
        for src, local in item.names:
            if imported.name == "stdlib" and src not in imported.env:
                imported.env[src] = self.load_module("thea.stdlib." + src, importer_path)
            if src not in imported.env:
                raise TheaAbort(f"module does not export '{src}'")
            env[local] = imported.env[src]

    def exec_block(self, body: list[Any], env: dict, tail: bool = False) -> Any:
        result: Any = None
        last = len(body) - 1
        for i, stmt in enumerate(body):
            result = self.exec_stmt(stmt, env, tail and i == last)
        return result

    def match_pattern(self, pat: Any, target: Any, bindings: dict) -> bool:
        if isinstance(pat, WildPat):
            return True
        if isinstance(pat, VarPat):
            bindings[pat.name] = target
            return True
        if isinstance(pat, LitPat):
            return self.equal(target, pat.value)
        if isinstance(pat, TuplePat):
            return (
                type(target) is tuple
                and len(target) == len(pat.args)
                and all(self.match_pattern(part, value, bindings)
                        for part, value in zip(pat.args, target))
            )
        if isinstance(pat, CtorPat):
            if isinstance(target, Instance):
                tag = target.cls.name
                values = [target.values[field] for field in target.cls.fields]
            elif isinstance(target, VariantVal):
                tag = target.name
                values = target.values
            else:
                return False
            if tag != pat.name:
                return False
            if len(pat.args) != len(values):
                raise TheaAbort(f"match arity {pat.name}")
            for subpat, val in zip(pat.args, values):
                if not self.match_pattern(subpat, val, bindings):
                    return False
            return True
        raise TheaAbort(f"unhandled pattern {type(pat)}")

    def exec_stmt(self, stmt: Any, env: dict, tail: bool = False) -> Any:
        if isinstance(stmt, ReturnS):
            if stmt.value is None:
                raise ReturnSignal(0)
            raise ReturnSignal(self.eval_expr(stmt.value, env, True))
        if isinstance(stmt, BreakS):
            raise BreakSignal()
        if isinstance(stmt, ContinueS):
            raise ContinueSignal()
        if isinstance(stmt, MutS):
            value = self.eval_expr(stmt.value, env)
            env[stmt.name] = MutableValue(value)
            return value
        if isinstance(stmt, TupleBindS):
            value = self.eval_expr(stmt.value, env)
            if not isinstance(value, tuple) or len(value) != len(stmt.names):
                raise TheaAbort("tuple binding arity mismatch")
            for name, item in zip(stmt.names, value):
                if name == "_":
                    continue
                previous = env.get(name)
                if isinstance(previous, MutableValue):
                    previous.value = item
                else:
                    env[name] = item
            return value
        if isinstance(stmt, BindS):
            value = self.eval_expr(stmt.value, env)
            previous = env.get(stmt.name)
            if isinstance(previous, MutableValue):
                previous.value = value
            else:
                env[stmt.name] = value
            return value
        if isinstance(stmt, ForS):
            for value in self.eval_expr(stmt.sequence, env):
                local = Scope(env)
                local[stmt.name] = value
                try:
                    self.exec_block(stmt.body, local)
                except BreakSignal:
                    break
                except ContinueSignal:
                    continue
            return 0
        if isinstance(stmt, WhileS):
            while True:
                condition = self.eval_expr(stmt.condition, env)
                if not isinstance(condition, bool):
                    raise TheaAbort("while requires Bool")
                if not condition:
                    return 0
                try:
                    self.exec_block(stmt.body, Scope(env))
                except BreakSignal:
                    break
                except ContinueSignal:
                    continue
            return 0
        if isinstance(stmt, ExprS):
            return self.eval_expr(stmt.value, env, tail)
        if isinstance(stmt, IfS):
            cond = self.eval_expr(stmt.condition, env)
            if not isinstance(cond, bool):
                raise TheaAbort("if requires Bool")
            if cond:
                return self.exec_block(stmt.body, Scope(env), tail)
            if stmt.alternative:
                return self.exec_block(stmt.alternative, Scope(env), tail)
            return None
        if isinstance(stmt, MatchS):
            target = self.eval_expr(stmt.target, env)
            for pat, body in stmt.arms:
                cand: dict[str, Any] = {}
                if self.match_pattern(pat, target, cand):
                    local = Scope(env)
                    local.update(cand)
                    return self.exec_block(body, local, tail)
            raise TheaAbort(f"unmatched value in match: {type(target).__name__}")
        if isinstance(stmt, FnS):
            env[stmt.name] = Function(stmt.name, stmt.params, stmt.body, env, stmt.defaults)
            return env[stmt.name]
        raise TheaAbort(f"unhandled statement {type(stmt)}")

    def eval_expr(self, expr: Any, env: dict, tail: bool = False) -> Any:
        if isinstance(expr, NumberE):
            return expr.value
        if isinstance(expr, FloatE):
            return expr.value
        if isinstance(expr, BoolE):
            return expr.value
        if isinstance(expr, StringE):
            return expr.value
        if isinstance(expr, ListE):
            return [self.eval_expr(el, env) for el in expr.elements]
        if isinstance(expr, TupleE):
            return tuple(self.eval_expr(el, env) for el in expr.elements)
        if isinstance(expr, TupleIndexE):
            target = self.eval_expr(expr.target, env)
            if not isinstance(target, tuple) or expr.index < 0 or expr.index >= len(target):
                raise TheaAbort(f"tuple index {expr.index} out of range")
            return target[expr.index]
        if isinstance(expr, RangeE):
            start = int(self.eval_expr(expr.start, env))
            end = int(self.eval_expr(expr.end, env))
            return range(start, end + 1 if expr.inclusive else end)
        if isinstance(expr, (IfS, MatchS)):
            return self.exec_stmt(expr, env, tail)
        if isinstance(expr, NameE):
            try:
                value = env[expr.name]
                return value.value if isinstance(value, MutableValue) else value
            except KeyError:
                builtin = self.builtin(expr.name)
                if builtin is not SENTINEL:
                    return builtin
                raise TheaAbort(f"undefined name {expr.name}")
        if isinstance(expr, UnaryE):
            right = self.eval_expr(expr.right, env)
            if expr.op == "-":
                if isinstance(right, float):
                    return -right
                return checked_int(-int(right))
            if expr.op == "~":
                return wrap64(~int(right))
            if expr.op == "not":
                if not isinstance(right, bool):
                    raise TheaAbort("not requires Bool")
                return not right
        if isinstance(expr, BinaryE):
            if expr.op == "and":
                left = self.eval_expr(expr.left, env)
                if not left:
                    return False
                right = self.eval_expr(expr.right, env)
                return bool(right)
            if expr.op == "or":
                left = self.eval_expr(expr.left, env)
                if left:
                    return True
                return bool(self.eval_expr(expr.right, env))
            left = self.eval_expr(expr.left, env)
            right = self.eval_expr(expr.right, env)
            return self.binary(expr.op, left, right)
        if isinstance(expr, ConditionalE):
            condition = self.eval_expr(expr.condition, env)
            branch = expr.consequent if condition else expr.alternative
            return self.eval_expr(branch, env, tail)
        if isinstance(expr, CallE):
            return self.eval_call(expr, env, tail)
        if isinstance(expr, MemberE):
            target = self.eval_expr(expr.target, env)
            if isinstance(target, ModuleVal):
                if expr.name not in target.env:
                    raise TheaAbort(f"undefined name {target.name}.{expr.name}")
                return target.env[expr.name]
            if isinstance(target, Instance):
                if expr.name in target.values:
                    return target.values[expr.name]
                if expr.name in target.cls.methods:
                    return MethodRef(target, target.cls.methods[expr.name])
                raise TheaAbort(f"no field {expr.name}")
            if isinstance(target, VariantVal):
                if expr.name in target.fields:
                    return target.get(expr.name)
                raise TheaAbort(f"no field {expr.name}")
            raise TheaAbort(f"member on {type(target)}")
        if isinstance(expr, IndexE):
            target = self.eval_expr(expr.target, env)
            index = self.eval_expr(expr.index, env)
            return self.index(target, index)
        if isinstance(expr, SliceE):
            target = self.eval_expr(expr.target, env)
            start = None if expr.start is None else self.eval_expr(expr.start, env)
            end = None if expr.end is None else self.eval_expr(expr.end, env)
            return self.slice_value(target, start, end)
        raise TheaAbort(f"unhandled expr {type(expr)}")

    def eval_call(self, expr: CallE, env: dict, tail: bool = False) -> Any:
        if isinstance(expr.callee, MemberE) and expr.callee.name == "with":
            target = self.eval_expr(expr.callee.target, env)
            if not isinstance(target, Instance):
                raise TheaAbort(".with on non-class")
            updates = {name: self.eval_expr(value, env) for name, value in expr.named}
            return target.copy_with(updates)
        callee = self.eval_expr(expr.callee, env)
        args = [self.eval_expr(a, env) for a in expr.args]
        if isinstance(callee, ClassDef):
            if expr.named:
                values = {name: self.eval_expr(value, env) for name, value in expr.named}
                return Instance(callee, {f: values[f] for f in callee.fields})
            if len(args) != len(callee.fields):
                raise TheaAbort(f"{callee.name} expected {len(callee.fields)} fields")
            return Instance(callee, dict(zip(callee.fields, args)))
        if isinstance(callee, VariantCtor):
            if len(args) != len(callee.fields):
                raise TheaAbort(f"{callee.name} expected {len(callee.fields)} fields, got {len(args)}")
            return VariantVal(callee.type_name, callee.name, callee.fields, args)
        if isinstance(callee, MethodRef):
            if tail:
                return TailCall(callee.fn, [callee.inst] + args)
            return self.call_fn(callee.fn, [callee.inst] + args)
        if isinstance(callee, Function):
            if tail:
                return TailCall(callee, args)
            return self.call_fn(callee, args)
        if callable(callee):
            return callee(*args)
        raise TheaAbort(f"cannot call {type(callee)}")

    def call_fn(self, fn: Function, args: list[Any]) -> Any:
        global _CALL_DEPTH
        if fn.name in _HOST_FAST_NAMES:
            host_fast = self.host_fast_fn(fn, args)
            if host_fast is not SENTINEL:
                return host_fast
        _CALL_DEPTH += 1
        _CALL_TRAIL.append(fn.name)
        if _TRACE and fn.name in _TRACE_NAMES:
            extra = ""
            if fn.name == "load_module" and args:
                extra = f" {args[0]}"
            elif fn.name == "parse_source" and len(args) > 1:
                extra = f" {args[1]}"
            print(f"thea-host: enter {fn.name}{extra}", file=sys.stderr, flush=True)
        if _CALL_DEPTH >= 32000:
            print("thea-host: recursion trail (last 60):", file=sys.stderr, flush=True)
            for name in _CALL_TRAIL[-60:]:
                print(f"  {name}", file=sys.stderr, flush=True)
            raise TheaAbort(f"thea-host recursion cap at {fn.name}")
        try:
            while True:
                if fn.defaults:
                    omitted = len(fn.params) - len(args)
                    if 0 < omitted <= len(fn.defaults):
                        args = [*args, *fn.defaults[-omitted:]]
                py_fn = fn._py_fn
                if py_fn is None:
                    py_fn = _compile_thea_fn(self, fn)
                    fn._py_fn = py_fn
                if py_fn is not False:
                    result = py_fn(self, args)
                else:
                    if len(args) != len(fn.params):
                        raise TheaAbort(f"{fn.name} expected {len(fn.params)} args, got {len(args)}")
                    local = Scope(fn.env)
                    for name, value in zip(fn.params, args):
                        local[name] = value
                    try:
                        result = self.exec_block(fn.body, local, True)
                    except ReturnSignal as ret:
                        result = ret.value
                if type(result) is TailCall:
                    if result.fn.name in _HOST_FAST_NAMES:
                        fast = self.host_fast_fn(result.fn, result.args)
                        if fast is not SENTINEL:
                            return fast
                    fn = result.fn
                    args = result.args
                    _CALL_TRAIL[-1] = fn.name
                    continue
                return result
        finally:
            _CALL_TRAIL.pop()
            _CALL_DEPTH -= 1

    def host_fast_fn(self, fn: Function, args: list[Any]) -> Any:
        # Recovery-only: same semantics as the Thea helpers, without a
        # Python frame per byte. Native Thea uses tail calls for these.
        name = fn.name
        if name == "module_working_directory" and not args:
            # Same path as thea_sys_fs_cwd, without native FFI during bootstrap.
            try:
                return os.getcwd()
            except OSError:
                return ""
        if name in _RECOVERY_TRIE_NAMES:
            return _recovery_trie_lookup(self, fn, args)
        if name == "symbol_hash" and len(args) == 2 and type(args[0]) is int and isinstance(args[1], str):
            space, text = args
            n = len(text)
            h = wrap64(wrap64(wrap64(space + 1) * 2654435761) + n)
            if n > 0:
                h = wrap64(wrap64(h * 131) + (ord(text[n - 1]) & 255))
                if n > 1:
                    h = wrap64(wrap64(h * 131) + (ord(text[0]) & 255))
                    if n > 2:
                        h = wrap64(wrap64(h * 131) + (ord(text[n - 2]) & 255))
                        if n > 3:
                            h = wrap64(wrap64(h * 131) + (ord(text[n >> 1]) & 255))
                            if n > 4:
                                h = wrap64(wrap64(h * 131) + (ord(text[n - 3]) & 255))
                                if n > 5:
                                    h = wrap64(wrap64(h * 131) + (ord(text[n - 4]) & 255))
            return (h ^ wrap64(h >> 15)) & 32767
        if name in ("imported_symbol_in_list", "imported_opaque_owner_in_list", "module_export_symbol", "module_export_opaque_owner") and len(args) == 2 and isinstance(args[1], _LIST_TYPES):
            imported = name.startswith("imported_")
            tag = "ImportedName" if imported else "ModuleExport"
            fields = ["name", "symbol", "opaque_owner"] if imported else ["public_name", "symbol", "opaque_owner", "extern_c"]
            result_index = 1 if ("_symbol" in name) else 2
            query, entries = args
            cls = fn.env.get(tag)
            for entry in _to_flat_list(entries):
                # Preserve the actual Thea match/error behavior on unexpected
                # records instead of guessing a compatible representation.
                if not isinstance(entry, Instance) or entry.cls is not cls or entry.cls.fields != fields:
                    return SENTINEL
                try:
                    values = [entry.values[field] for field in fields]
                except (KeyError, TypeError):
                    return SENTINEL
                if self.equal(values[0], query):
                    return values[result_index]
            return ""
        if name == "reverse_tokens" and len(args) == 2 and isinstance(args[0], _LIST_TYPES) and isinstance(args[1], _LIST_TYPES):
            rev = list(reversed(_to_flat_list(args[0])))
            if len(args[1]) == 0:
                return rev
            return rev + _to_flat_list(args[1])
        if name == "join_reversed_list" and len(args) == 1 and isinstance(args[0], _LIST_TYPES):
            flat = _to_flat_list(args[0])
            if all(type(x) is str for x in flat):
                return "".join(reversed(flat))
            return SENTINEL
        if name in ("is_digit_code", "is_letter_code", "is_name_code") and len(args) == 1:
            code = args[0]
            digit = 48 <= code <= 57
            letter = 65 <= code <= 90 or 97 <= code <= 122
            if name == "is_digit_code":
                return digit
            if name == "is_letter_code":
                return letter
            return digit or letter or code == 95
        if name in ("identifier_end", "digits_end") and len(args) == 2 and args[1] >= 0:
            source, index = args
            while index < len(source):
                code = ord(source[index]) & 255
                if not (48 <= code <= 57 or code == 95 or (name == "identifier_end" and
                        (65 <= code <= 90 or 97 <= code <= 122))):
                    break
                index += 1
            return index
        if name == "keyword_kind" and len(args) == 1:
            word = args[0]
            words = ("if", "else", "type", "class", "match", "import", "from", "as",
                     "export", "true", "false", "and", "or", "not", "for", "while",
                     "return", "break", "continue")
            key = "TOKEN_" + word.upper() if word in words else "TOKEN_NAME"
            return fn.env[key]
        if name in ("first_kind", "first_text", "first_number", "first_span") and len(args) == 1 and isinstance(args[0], _LIST_TYPES) and len(args[0]) > 0:
            token = _fast_head(args[0])
            if isinstance(token, Instance) and token.cls.name == "Token":
                return token.values[name[6:]]
        if name == "linux_bytes":
            if len(args) != 1:
                raise TheaAbort("linux_bytes expected 1 arg")
            return "".join(chr(int(v) & 255) for v in _to_flat_list(args[0]))
        if name == "linux_bytes_from":
            if len(args) != 2:
                raise TheaAbort("linux_bytes_from expected 2 args")
            return args[1] + "".join(chr(int(v) & 255) for v in _to_flat_list(args[0]))
        if name == "native_u8_bytes":
            if len(args) != 1:
                raise TheaAbort("native_u8_bytes expected 1 arg")
            return chr(int(args[0]) & 255)
        if name == "native_uint_bytes_at":
            if len(args) != 3:
                raise TheaAbort("native_uint_bytes_at expected 3 args")
            value, remaining, output = int(args[0]), int(args[1]), args[2]
            parts = [output]
            while remaining > 0:
                parts.append(chr(value & 255))
                value >>= 8
                remaining -= 1
            return "".join(parts)
        if name == "linux_contains_int":
            if len(args) != 2:
                raise TheaAbort("linux_contains_int expected 2 args")
            return int(args[1]) in {int(v) for v in _to_flat_list(args[0])}
        if name == "linux_is_call_placeholder":
            if len(args) != 2:
                raise TheaAbort("linux_is_call_placeholder expected 2 args")
            code, index = args[0], int(args[1])
            if index + 4 >= len(code):
                return False
            return (
                ord(code[index]) == 232
                and ord(code[index + 1]) == 0
                and ord(code[index + 2]) == 0
                and ord(code[index + 3]) == 0
                and ord(code[index + 4]) == 0
            )
        if name == "linux_scan_calls":
            if len(args) != 4:
                raise TheaAbort("linux_scan_calls expected 4 args")
            code, index, skip, found = args[0], int(args[1]), _to_flat_list(args[2]), list(_to_flat_list(args[3]))
            skip_set = {int(v) for v in skip}
            n = len(code)
            while index + 4 < n:
                if (
                    ord(code[index]) == 232
                    and ord(code[index + 1]) == 0
                    and ord(code[index + 2]) == 0
                    and ord(code[index + 3]) == 0
                    and ord(code[index + 4]) == 0
                    and index not in skip_set
                ):
                    found.append(index)
                index += 1
            return found
        if name == "linux_adjust_relocs":
            if len(args) != 2:
                raise TheaAbort("linux_adjust_relocs expected 2 args")
            relocs, delta = _to_flat_list(args[0]), int(args[1])
            out = []
            for reloc in relocs:
                if not isinstance(reloc, Instance) or reloc.cls.name != "ElfRelocation":
                    return SENTINEL
                out.append(
                    Instance(
                        reloc.cls,
                        {
                            "offset": int(reloc.values["offset"]) + delta,
                            "symbol": reloc.values["symbol"],
                            "kind": reloc.values["kind"],
                        },
                    )
                )
            return out
        if name == "linux_patch_calls":
            if len(args) != 3:
                raise TheaAbort("linux_patch_calls expected 3 args")
            code, offsets, target_offset = args[0], _to_flat_list(args[1]), int(args[2])
            if not offsets:
                return code
            chars = list(code)
            for call_offset in offsets:
                call_offset = int(call_offset)
                rel = target_offset - call_offset
                disp = (rel - 5) & 0xFFFFFFFF
                chars[call_offset] = chr(232)
                chars[call_offset + 1] = chr(disp & 255)
                chars[call_offset + 2] = chr((disp >> 8) & 255)
                chars[call_offset + 3] = chr((disp >> 16) & 255)
                chars[call_offset + 4] = chr((disp >> 24) & 255)
            return "".join(chars)
        return SENTINEL

    def binary(self, op: str, left: Any, right: Any) -> Any:
        if op == "+":
            return _fast_add(left, right)
        if op == "-":
            return _fast_sub(left, right)
        if op == "*":
            return _fast_mul(left, right)
        if op == "/":
            return _fast_div(left, right)
        if op == "%":
            return _fast_mod(left, right)
        if op == "**":
            return _fast_pow(left, right)
        if op == "<<":
            return wrap64(int(left) << (int(right) & 63))
        if op == ">>":
            return wrap64(int(left) >> (int(right) & 63))
        if op == "&":
            return wrap64(int(left) & int(right))
        if op == "|":
            return wrap64(int(left) | int(right))
        if op == "^":
            return wrap64(int(left) ^ int(right))
        if op == "==":
            return _fast_eq(left, right)
        if op == "!=":
            return not _fast_eq(left, right)
        if op == "<":
            return left < right
        if op == ">":
            return left > right
        if op == "<=":
            return left <= right
        if op == ">=":
            return left >= right
        raise TheaAbort(f"unknown operator {op}")

    def equal(self, left: Any, right: Any) -> bool:
        return _fast_eq(left, right)

    def index(self, target: Any, index: int) -> Any:
        return _fast_index(target, index)

    def slice_value(self, target: Any, start: Any, end: Any) -> Any:
        return _fast_slice(target, start, end)

    def builtin(self, name: str) -> Any:
        return self.builtins.get(name, SENTINEL)

    def make_builtins(self) -> dict[str, Any]:
        return {
            "unit": 0,
            "print": self.bi_print,
            "len": len,
            "list_compact": lambda xs: list(_to_flat_list(xs)),
            "list_reverse": lambda xs: list(reversed(_to_flat_list(xs))),
            "buffer": lambda: [],
            "buffer_push": lambda xs, value: _fast_list_concat(xs, [value]),
            "buffer_len": len,
            "freeze": lambda xs: list(_to_flat_list(xs)),
            "wrapping_add": lambda a, b: wrap64(a + b),
            "wrapping_sub": lambda a, b: wrap64(a - b),
            "wrapping_mul": lambda a, b: wrap64(a * b),
            "head": _fast_head,
            "tail": _fast_tail,
            "arguments": lambda: list(self.argv),
            "read_file": self.bi_read,
            "write_file": self.bi_write,
            "host_read_file": self.bi_host_read,
            "host_read_file_bounded": self.bi_host_read_bounded,
            "host_read_file_range": self.bi_host_read_range,
            "host_write_file": self.bi_host_write,
            "exit": self.bi_exit,
            "abort": self.bi_abort,
            "byte_code": self.bi_byte_code,
            "byte_at": self.bi_byte_at,
            "byte_text": self.bi_byte_text,
            "number_text": lambda n: str(int(n)),
            "float_text": lambda n: format(float(n), ".17g"),
            "parse_number": self.bi_parse_number,
            "parse_float": self.bi_parse_float,
            "abs_float": lambda x: math.fabs(float(x)),
            "host_process_wait": self.bi_process,
            "host_windows_paths": lambda: os.name == "nt",
            "host_memory_control": lambda op, val: 0,
            "Int": self.bi_int,
            "c_call_i32": self.bi_c_call_i32,
            "c_call_i64": self.bi_c_call_i64,
        }

    def bi_int(self, value: Any) -> int:
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, int):
            return wrap64(value)
        raise TheaAbort(f"Int() received unsupported value {type(value).__name__}")

    def bi_c_call_i64(self, symbol: str, signature: str, *args: Any) -> int:
        if symbol == "thea_sys_getpid" and signature == "" and not args:
            return os.getpid()
        raise TheaAbort(f"Stage 1 recovery host does not support c_call_i64({symbol!r}, {signature!r})")

    def bi_c_call_i32(self, symbol: str, signature: str, *args: Any) -> int:
        if symbol == "thea_sys_fs_rename" and signature == "ss" and len(args) == 2:
            old_path, new_path = args
            if not isinstance(old_path, str) or not isinstance(new_path, str):
                return -22
            if "\0" in old_path or "\0" in new_path or not old_path or not new_path:
                return -22
            try:
                os.replace(old_path, new_path)
                return 0
            except OSError as exc:
                return -(exc.errno or 1)
        if symbol == "thea_sys_fs_remove" and signature == "s" and len(args) == 1:
            (path,) = args
            if not isinstance(path, str) or "\0" in path or not path:
                return -22
            try:
                os.unlink(path)
                return 0
            except OSError as exc:
                return -(exc.errno or 1)
        raise TheaAbort(f"Stage 1 recovery host does not support c_call_i32({symbol!r}, {signature!r})")

    def bi_byte_code(self, value: Any) -> int:
        if not isinstance(value, str) or len(value) != 1:
            raise TheaAbort("byte_code() needs a one-byte string")
        return ord(value[0]) & 255

    def bi_byte_text(self, value: Any) -> str:
        if type(value) is not int or value < 0 or value > 255:
            raise TheaAbort("byte_text() needs an Int from 0 through 255")
        return chr(value)

    def bi_byte_at(self, value: Any, index: Any) -> int:
        if not isinstance(value, str) or type(index) is not int:
            raise TheaAbort("byte_at received an invalid native value")
        at = index + len(value) if index < 0 else index
        if at < 0 or at >= len(value):
            raise TheaAbort(f"index {index} is out of bounds for length {len(value)}")
        return ord(value[at]) & 255

    def bi_parse_number(self, text: Any) -> int:
        if not isinstance(text, str):
            raise TheaAbort("parse_number received an invalid native value")
        negative = text.startswith("-")
        start = 1 if text and text[0] in "+-" else 0
        if start == len(text):
            raise TheaAbort("parse_number: invalid Int text")
        bound = INT_SIGN if negative else INT_SIGN - 1
        prefix, final_digit = divmod(bound, 10)
        value = 0
        for char in text[start:]:
            digit = ord(char) - 48
            if digit < 0 or digit > 9:
                raise TheaAbort("parse_number: invalid Int text")
            if value > prefix or (value == prefix and digit > final_digit):
                raise TheaAbort("parse_number: Int text exceeds signed 64-bit range")
            value = value * 10 + digit
        return -value if negative else value

    def bi_parse_float(self, text: Any) -> float:
        if not isinstance(text, str):
            raise TheaAbort("parse_float received an invalid native value")
        try:
            data = text.encode("latin-1")
        except UnicodeEncodeError:
            raise TheaAbort("parse_float: invalid Float text") from None
        buffer = ctypes.create_string_buffer(data)
        end = ctypes.c_void_p()
        value = _HOST_STRTOD(buffer, ctypes.byref(end))
        start = ctypes.addressof(buffer)
        if end.value == start or end.value != start + len(data):
            raise TheaAbort("parse_float: invalid Float text")
        return value

    def bi_print(self, value: Any) -> Any:
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, float):
            text = format(value, ".17g")
        else:
            text = str(value)
        sys.stdout.write(text + "\n")
        return value

    def bi_read(self, path: str) -> str:
        return Path(path).read_bytes().decode("latin-1")

    def bi_write(self, path: str, content: str) -> int:
        data = content.encode("latin-1")
        Path(path).write_bytes(data)
        return len(data)

    def bi_abort(self, message: str) -> None:
        raise TheaAbort(str(message))

    def bi_host_read(self, path: str) -> list[str]:
        if "\0" in path:
            return ["path contains a NUL byte", path]
        try:
            stream = open(path, "rb")
        except OSError:
            return ["cannot open file", path]
        try:
            content = stream.read().decode("latin-1")
        except OSError:
            try:
                stream.close()
            except OSError:
                pass
            return ["incomplete or failed transfer", path]
        try:
            stream.close()
        except OSError:
            return ["cannot close file", path]
        return [content]

    def bi_host_read_bounded(self, path: str, max_bytes: int) -> list[str]:
        if int(max_bytes) < 0:
            return ["byte limit cannot be negative", path]
        if "\0" in path:
            return ["path contains a NUL byte", path]
        try:
            stream = open(path, "rb", buffering=0)
        except OSError:
            return ["cannot open file", path]
        try:
            size = os.lseek(stream.fileno(), 0, os.SEEK_END)
            if size < 0:
                raise OSError("negative file size")
            if size > int(max_bytes):
                try:
                    stream.close()
                except OSError:
                    return ["cannot close file", path]
                return ["file exceeds byte limit", path]
            if os.lseek(stream.fileno(), 0, os.SEEK_SET) != 0:
                raise OSError("cannot rewind file")
            chunks = []
            remaining = size
            while remaining:
                chunk = stream.read(remaining)
                if not chunk:
                    raise OSError("incomplete transfer")
                chunks.append(chunk)
                remaining -= len(chunk)
            content = b"".join(chunks).decode("latin-1")
        except OSError:
            try:
                stream.close()
            except OSError:
                pass
            return ["incomplete or failed transfer", path]
        try:
            stream.close()
        except OSError:
            return ["cannot close file", path]
        return [content]

    def bi_host_read_range(self, path: str, offset: int, max_bytes: int) -> list[str]:
        if int(offset) < 0:
            return ["byte offset cannot be negative", path]
        if int(max_bytes) < 0:
            return ["byte limit cannot be negative", path]
        if "\0" in path:
            return ["path contains a NUL byte", path]
        try:
            stream = open(path, "rb", buffering=0)
        except OSError:
            return ["cannot open file", path]
        try:
            size = os.lseek(stream.fileno(), 0, os.SEEK_END)
            if size < 0:
                raise OSError("negative file size")
            start = int(offset)
            count = 0 if start >= size else min(int(max_bytes), size - start)
            if count and os.lseek(stream.fileno(), start, os.SEEK_SET) != start:
                raise OSError("cannot seek file")
            chunks = []
            remaining = count
            while remaining:
                chunk = stream.read(remaining)
                if not chunk:
                    raise OSError("incomplete transfer")
                chunks.append(chunk)
                remaining -= len(chunk)
            content = b"".join(chunks).decode("latin-1")
        except OSError:
            try:
                stream.close()
            except OSError:
                pass
            return ["incomplete or failed transfer", path]
        try:
            stream.close()
        except OSError:
            return ["cannot close file", path]
        return [content]

    def bi_host_write(self, path: str, content: str) -> int:
        if "\0" in path:
            return -1
        try:
            stream = open(path, "wb")
        except OSError:
            return -2
        data = content.encode("latin-1")
        try:
            written = stream.write(data)
        except OSError:
            try:
                stream.close()
            except OSError:
                pass
            return -3
        try:
            stream.close()
        except OSError:
            return -4
        return written if written == len(data) else -3

    def bi_exit(self, status: int) -> None:
        raise SystemExit(status & 255)

    def bi_process(self, executable: str, args: list[str]) -> int:
        import subprocess

        try:
            process = subprocess.Popen([executable, *_to_flat_list(args)])
        except OSError as exc:
            return -(exc.errno or 1)
        try:
            status = process.wait()
        except OSError as exc:
            return -(256 + (exc.errno or 1))
        return (status << 8) if status >= 0 else (-status & 127)


def compiler_entry(argv: list[str]) -> None:
    if len(argv) < 3 or len(argv) > 10:
        raise TheaAbort("usage: thea-compiler <check|check-json|native|native-library|llvm|llvm-library|object|native-object|c-header> <source.th> <output> [library-root] [target-triple] [none|speed]")
    library_root = argv[3] if len(argv) >= 4 else "library"
    repo = Path(__file__).resolve().parents[1]
    if not os.path.isabs(library_root):
        candidate = os.path.join(os.getcwd(), library_root)
        if os.path.isdir(candidate):
            library_root = candidate
        else:
            library_root = str(repo / "library")
    host = Interpreter(library_root, argv)
    host.load_module("thea.compiler.main", None)


def main(argv: list[str]) -> int:
    try:
        compiler_entry(argv)
        return 0
    except TheaAbort as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1
    except TheaParseError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
