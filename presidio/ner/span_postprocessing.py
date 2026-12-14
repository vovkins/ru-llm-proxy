"""Expand NER fragments within a value; leave conflicts to the common merger.

No finding is discarded or relabelled here. Existing string syntax bounds
quoted values; URI components use the standard parser. Unknown scalar values
keep punctuation, rather than guessing which part belongs to a secret.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from string_spans import StringSpans
from model_profiles import (
    SPAN_POSTPROCESSING_NONE,
    SPAN_POSTPROCESSING_SECRETS_CONTRACTS,
    SPAN_POSTPROCESSING_MODES,
)
from .boundary_values import (
    VALUE_ROLE_JSON_KEY,
    VALUE_ROLE_JSON_VALUE,
    VALUE_ROLE_TEXT,
)

Span = tuple[int, int, str, float]
CREDENTIAL_TYPES = frozenset({"LOGIN", "PASSWORD", "SECRET_KEY", "AUTH_TOKEN"})
_PATH_BOUNDED_CREDENTIAL_TYPES = frozenset({"SECRET_KEY", "AUTH_TOKEN"})
CONTRACT_TYPES = frozenset({"CONTRACT_NUMBER"})
_SCALAR = re.compile(r"[^\s\"'`,;()\[\]{}<>]+")
_ASSIGNMENT = re.compile(r"[^\W\d][\w.-]*=(?!=)")
_URI = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'`<>]+")
_CONFIRMED_PATH_FIELD_NAMES = frozenset({
    "workdir",
    "working_dir",
    "working_directory",
    "cwd",
    "path",
    "file_path",
    "filepath",
    "target_path",
    "source_path",
    "dest_path",
    "destination_path",
    "old_path",
    "new_path",
    "dir_path",
    "directory_path",
    "directory",
    "root_dir",
    "base_dir",
})
_CONFIRMED_COMMAND_FIELD_NAMES = frozenset({
    "command",
    "cmd",
    "shell_command",
    "script",
})
_CD_COMMAND_ONLY_RE = re.compile(
    r"^\s*(?:builtin\s+)?cd(?:\s+(?:-[LPe@]+|--))*\s+$"
)
_ASSIGNMENT_CMD_PREFIX_RE = re.compile(r"^\s*(?:export\s+)?$")
_PATH_ASSIGNMENT_PREFIX_RE = re.compile(
    r"(?:^|[\s;|&])([A-Za-z_][A-Za-z0-9_.-]{0,63})=$"
)
_STANDALONE_CD_PREFIX_RE = re.compile(
    r"^[ \t]*(?:builtin[ \t]+)?cd(?:[ \t]+(?:-[LPe@]+|--))*[ \t]+$"
)
_STANDALONE_ASSIGN_PREFIX_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_.-]{0,63})=$"
)
_TRAILING_SPACES_RE = re.compile(r"^[ \t]*$")
_STANDARD_BASE64_ONLY_RE = re.compile(r"^[A-Za-z0-9/]+$")
_CANONICAL_MOD2_TAIL_CHARS = frozenset("AQgw")
_CANONICAL_MOD3_TAIL_CHARS = frozenset("AEIMQUYcgkosw048")
_MAX_CD_SCAN_CHARS = 4096
_SHELL_ARG_END_DELIMITERS = frozenset(" \t\r\n;|&")
_UNQUOTED_SHELL_OPERATORS = frozenset("|&$")


def _is_confirmed_path_field_name(name: str | None) -> bool:
    return bool(name and name.strip().lower() in _CONFIRMED_PATH_FIELD_NAMES)


def _is_confirmed_command_field_name(name: str | None) -> bool:
    return bool(name and name.strip().lower() in _CONFIRMED_COMMAND_FIELD_NAMES)


def _has_confirmed_shell_arg_end(
    text: str,
    end: int,
    document_edges: tuple[bool, bool],
    *,
    scope_end: int | None = None,
) -> bool:
    """Confirm the shell argument actually ends at end (never on an artificial cut or suffix)."""
    limit = len(text) if scope_end is None else scope_end
    if end < limit:
        return text[end] in _SHELL_ARG_END_DELIMITERS
    if end != limit:
        return False
    return True if scope_end is not None else document_edges[1]


def _is_standalone_plain_text_quoted_path(
    text: str,
    literal_start: int,
    literal_end: int,
    document_edges: tuple[bool, bool],
) -> bool:
    """Confirm the entire text (ignoring outer spaces) is a single quoted cd or path assignment."""
    if not all(document_edges) or _TRAILING_SPACES_RE.match(text[literal_end:]) is None:
        return False
    prefix = text[:literal_start]
    if _STANDALONE_CD_PREFIX_RE.match(prefix):
        return True
    match = _STANDALONE_ASSIGN_PREFIX_RE.match(prefix)
    return bool(match and _is_confirmed_path_field_name(match.group(1)))


def _is_standalone_plain_text_scalar_path(
    text: str,
    scalar_start: int,
    left: int,
    right: int,
    document_edges: tuple[bool, bool],
) -> bool:
    """Confirm the entire text (ignoring outer spaces) is a single cd or path assignment."""
    if not all(document_edges):
        return False
    if left > scalar_start and text[left - 1] == "=":
        if any(ch in _UNQUOTED_SHELL_OPERATORS for ch in text[left:right]):
            return False
        if _TRAILING_SPACES_RE.match(text[right:]) is None:
            return False
        match = _STANDALONE_ASSIGN_PREFIX_RE.match(text[:left])
        return bool(match and _is_confirmed_path_field_name(match.group(1)))
    if left == scalar_start:
        if (
            not any(ch in _UNQUOTED_SHELL_OPERATORS for ch in text[left:right])
            and _TRAILING_SPACES_RE.match(text[right:]) is not None
        ):
            if _STANDALONE_CD_PREFIX_RE.match(text[:left]):
                return True
        if (
            left >= 1
            and right < len(text)
            and text[left - 1] in ("'", '"')
            and text[right] == text[left - 1]
            and _TRAILING_SPACES_RE.match(text[right + 1 :]) is not None
        ):
            return bool(_STANDALONE_CD_PREFIX_RE.match(text[: left - 1]))
    return False


def _is_canonical_standard_base64(value: str) -> bool:
    """Return True if value is a canonical standard Base64 spelling by format only.

    Length does not clear ambiguity with standard Base64, nor does a leading
    slash (e.g. '/ab/bravo/gA' and '/alpha/bravo/charly/xxxx' are both
    canonical spellings over [A-Za-z0-9/]). Canonical unpadded tails
    (len % 4 in {2, 3}) require zero trailing padding bits.
    """
    if len(value) < 2 or not _STANDARD_BASE64_ONLY_RE.match(value):
        return False
    rem = len(value) % 4
    if rem == 0:
        return True
    if rem == 2:
        return value[-1] in _CANONICAL_MOD2_TAIL_CHARS
    if rem == 3:
        return value[-1] in _CANONICAL_MOD3_TAIL_CHARS
    return False


def _shell_prefix_state(
    text: str,
    scope_start: int,
    pos: int,
    *,
    reject_backslashes: bool = False,
) -> tuple[int, str | None, int] | None:
    """Scan [scope_start, pos) for active shell quote, comment, substitution, and grouping state.

    Returns (cmd_start, quote, quote_pos) when outside comments, trailing escapes,
    unsupported substitutions (${, $(, $', $", `, <<), and unclosed grouping ((...), {...}),
    or None when shell context cannot be safely proved.
    """
    if pos < scope_start or pos - scope_start > _MAX_CD_SCAN_CHARS:
        return None
    if reject_backslashes and "\\" in text[scope_start:pos]:
        return None
    quote: str | None = None
    quote_pos = -1
    escaped = False
    in_comment = False
    paren_depth = 0
    brace_depth = 0
    bracket_depth = 0
    cmd_start = scope_start
    for idx in range(scope_start, pos):
        ch = text[idx]
        if in_comment:
            if ch == "\n":
                in_comment = False
                cmd_start = idx + 1
            continue
        if escaped:
            escaped = False
            continue
        if quote == "'":
            if ch == "'":
                quote = None
                quote_pos = -1
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "`":
            # Conservatively reject backticks (outside single quotes) without a full shell parser.
            return None
        if ch == "$" and idx + 1 < pos and text[idx + 1] in ("{", "(", "'", '"'):
            # Conservatively reject ${...}, $(...), $'...', $"..." expansions (even inside "...").
            return None
        if quote == '"':
            if ch == '"':
                quote = None
                quote_pos = -1
            continue
        if ch == "#" and (idx == scope_start or text[idx - 1] in " \t\r\n;|&"):
            in_comment = True
            continue
        if ch == "<" and idx + 1 < pos and text[idx + 1] == "<":
            # Conservatively reject heredocs/here-strings without a full shell parser.
            return None
        if ch == "<" and text[idx : idx + 4] == "<!--":
            return None
        if (
            ch == "/"
            and idx + 1 < pos
            and text[idx + 1] == "*"
            and not text[cmd_start:idx].strip()
        ):
            return None
        if ch in ("'", '"'):
            quote = ch
            quote_pos = idx
            continue
        if ch == "(":
            paren_depth += 1
            continue
        if ch == ")":
            if paren_depth == 0:
                return None
            paren_depth -= 1
            continue
        if ch == "{":
            brace_depth += 1
            continue
        if ch == "}":
            if brace_depth == 0:
                return None
            brace_depth -= 1
            continue
        if ch == "[":
            bracket_depth += 1
            continue
        if ch == "]":
            if bracket_depth == 0:
                return None
            bracket_depth -= 1
            continue
        if (
            paren_depth == 0
            and brace_depth == 0
            and bracket_depth == 0
            and ch in ("\n", ";", "&", "|")
        ):
            if ch in ("&", "|") and idx > scope_start and text[idx - 1] in ("<", ">"):
                continue
            cmd_start = idx + 1
    if escaped or in_comment or paren_depth > 0 or brace_depth > 0 or bracket_depth > 0:
        return None
    return cmd_start, quote, quote_pos


def _cd_command_quote_before(
    text: str,
    scope_start: int,
    path_start: int,
    *,
    reject_backslashes: bool = False,
    allow_open_quote: bool = False,
) -> tuple[bool, str | None]:
    """Return (True, quote_char) only when path_start is a direct argument of an unquoted cd."""
    if path_start <= scope_start:
        return False, None
    state = _shell_prefix_state(
        text, scope_start, path_start, reject_backslashes=reject_backslashes
    )
    if state is None:
        return False, None
    cmd_start, quote, quote_pos = state
    if quote is not None:
        if not allow_open_quote or quote_pos != path_start - 1:
            return False, None
        return bool(_CD_COMMAND_ONLY_RE.match(text[cmd_start:quote_pos])), quote
    return bool(_CD_COMMAND_ONLY_RE.match(text[cmd_start:path_start])), None


def _is_cd_command_prefix(
    text: str,
    scope_start: int,
    path_start: int,
    *,
    reject_backslashes: bool = False,
) -> bool:
    """Return True only when path_start is preceded by an unquoted cd command with closed quotes."""
    matched, _quote = _cd_command_quote_before(
        text,
        scope_start,
        path_start,
        reject_backslashes=reject_backslashes,
        allow_open_quote=False,
    )
    return matched


def _is_path_assignment_prefix(
    text: str,
    scope_start: int,
    assign_start: int,
    key_name: str,
    *,
    reject_backslashes: bool = False,
) -> bool:
    """Return True only when assign_start begins an unquoted shell path assignment."""
    if not _is_confirmed_path_field_name(key_name):
        return False
    state = _shell_prefix_state(
        text, scope_start, assign_start, reject_backslashes=reject_backslashes
    )
    if state is None:
        return False
    cmd_start, quote, _quote_pos = state
    if quote is not None:
        return False
    return bool(_ASSIGNMENT_CMD_PREFIX_RE.match(text[cmd_start:assign_start]))


def _is_quoted_path_assignment_before(
    text: str,
    scope_start: int,
    literal_start: int,
    *,
    reject_backslashes: bool = False,
) -> bool:
    """Return True when literal_start is the quoted value of an unquoted shell path assignment."""
    window_start = max(scope_start, literal_start - 128)
    match = _PATH_ASSIGNMENT_PREFIX_RE.search(text[window_start:literal_start])
    if match is None:
        return False
    assign_start = window_start + match.start(1)
    return _is_path_assignment_prefix(
        text, scope_start, assign_start, match.group(1), reject_backslashes=reject_backslashes
    )


def _narrow_path_segment(
    text: str,
    left: int,
    right: int,
    start: int,
    end: int,
) -> tuple[int, int] | None:
    """Bound SECRET_KEY/AUTH_TOKEN expansion to one segment of a confirmed path."""
    if start < left or end > right or "/" in text[start:end]:
        return None
    value = text[left:right]
    if "/" not in value or "\\" in value or "://" in value or "+" in value or "=" in value:
        return None
    if _SCALAR.fullmatch(value) is None:
        return None
    # Give Base64 ambiguity priority over path narrowing, regardless of length or leading '/'.
    if _is_canonical_standard_base64(value):
        return None
    rel_left = value.rfind("/", 0, start - left)
    seg_left = left if rel_left == -1 else left + rel_left + 1
    rel_right = value.find("/", end - left)
    seg_right = right if rel_right == -1 else left + rel_right
    if seg_left == left and seg_right == right:
        return None
    if seg_left >= seg_right:
        return None
    return seg_left, seg_right


@dataclass(frozen=True)
class ValueSpanExpansion:
    span: Span
    left_confirmed: bool = False
    right_confirmed: bool = False


def _uri_values(text):
    """Raw source offsets, without percent-decoding or rewriting the URI."""
    values, owners = [], []
    for match in _URI.finditer(text):
        raw = match.group()
        try:
            uri = urlsplit(raw)
        except ValueError:
            continue
        found = []
        authority_start = match.start() + raw.index("://") + 3
        userinfo, separator, _ = uri.netloc.rpartition("@")
        if separator:
            login, colon, password = userinfo.partition(":")
            if login:
                found.append((authority_start, authority_start + len(login)))
            if colon and password:
                found.append((authority_start + len(login) + 1, authority_start + len(userinfo)))
        if uri.query:
            offset = match.start() + raw.index("?") + 1
            for pair in uri.query.split("&"):
                key, equals, value = pair.partition("=")
                if equals and value:
                    found.append((offset + len(key) + 1, offset + len(pair)))
                offset += len(pair) + 1
        if found:
            values.extend(found)
            owners.append(match.span())
    return sorted(values), owners


class _ValueBoundaries:
    def __init__(
        self,
        text,
        *,
        contracts,
        field_name: str | None = None,
        value_role: str | None = None,
        document_edges: tuple[bool, bool] = (True, True),
    ):
        self.text = text
        self.field_name = field_name
        if value_role is None:
            self.value_role = VALUE_ROLE_JSON_VALUE if field_name is not None else VALUE_ROLE_TEXT
        else:
            self.value_role = value_role
        self.document_edges = document_edges
        self.strings = StringSpans(text)
        self.scalars = [match.span() for match in _SCALAR.finditer(text)]
        self.scalar_starts = [start for start, _ in self.scalars]
        self.scalar_cache = {}
        self._standalone_json_keys: dict[tuple[int, int], str] | None = None
        self.uri_values, self.uri_owners = _uri_values(text)
        self.uri_starts = [start for start, _ in self.uri_values]
        self.owner_starts = [start for start, _ in self.uri_owners]
        if contracts:
            from result_merging import contract_context_evidence
            self.contracts = contract_context_evidence(text, _strings=self.strings)
        else:
            self.contracts = []
        self.contract_starts = [start for start, _ in self.contracts]

    @staticmethod
    def _containing(ranges, starts, start, end):
        index = bisect_right(starts, start) - 1
        if index >= 0 and end <= ranges[index][1]:
            return ranges[index]
        return None

    def _standalone_json_key_for_literal(self, literal) -> str | None:
        """Confirm literal's JSON key only when the whole text is standalone valid JSON."""
        if not all(self.document_edges):
            return None
        if self._standalone_json_keys is None:
            from recognizers.json_strings import JsonArgumentView, MAX_JSON_CHARS
            keys: dict[tuple[int, int], str] = {}
            if len(self.text) <= MAX_JSON_CHARS:
                view = JsonArgumentView.parse(self.text, lambda: None)
                if view is not None:
                    keys = {
                        (scalar.source_offsets[0], scalar.source_offsets[-1]): scalar.key
                        for scalar in view.scalars
                        if not scalar.is_key and scalar.key is not None
                    }
            self._standalone_json_keys = keys
        return self._standalone_json_keys.get((literal.content_start, literal.content_end))

    def expand(self, span):
        start, end, label, score = span
        unknown = ValueSpanExpansion(span)

        def bounded(left, right, *, confirm_left=True):
            # A document edge is not evidence for an internal window cut.
            return ValueSpanExpansion((left, right, label, score),
                                      confirm_left and left > 0, right < len(self.text))

        if not 0 <= start < end <= len(self.text):
            return unknown
        if label in CREDENTIAL_TYPES:
            uri = self._containing(self.uri_values, self.uri_starts, start, end)
            if uri is not None:
                return bounded(*uri)
            if self._containing(self.uri_owners, self.owner_starts, start, end):
                return unknown
        elif label in CONTRACT_TYPES:
            contract = self._containing(self.contracts, self.contract_starts, start, end)
            if contract is not None:
                return bounded(*contract)
        is_plain_text = self.value_role == VALUE_ROLE_TEXT
        is_json_value = self.value_role == VALUE_ROLE_JSON_VALUE
        is_confirmed_command = (
            is_json_value
            and self.document_edges[0]
            and _is_confirmed_command_field_name(self.field_name)
        )
        literal = self.strings.at(start)
        if literal is not None:
            if literal.content_start <= start < end <= literal.content_end:
                if label in _PATH_BOUNDED_CREDENTIAL_TYPES and self.value_role != VALUE_ROLE_JSON_KEY:
                    is_json_string = self.text[literal.start:literal.content_start] == '"'
                    json_key = (
                        self._standalone_json_key_for_literal(literal)
                        if (is_plain_text and is_json_string)
                        else None
                    )
                    whole_literal_confirmed = False
                    if json_key is not None:
                        whole_literal_confirmed = _is_confirmed_path_field_name(json_key)
                    elif is_plain_text:
                        whole_literal_confirmed = _is_standalone_plain_text_quoted_path(
                            self.text, literal.start, literal.end, self.document_edges
                        )
                    elif is_confirmed_command and _has_confirmed_shell_arg_end(
                        self.text, literal.end, self.document_edges
                    ):
                        whole_literal_confirmed = (
                            _is_cd_command_prefix(self.text, 0, literal.start)
                            or _is_quoted_path_assignment_before(self.text, 0, literal.start)
                        )
                    if whole_literal_confirmed:
                        segment = _narrow_path_segment(
                            self.text,
                            literal.content_start,
                            literal.content_end,
                            start,
                            end,
                        )
                        if segment is not None:
                            return bounded(*segment)
                    if (
                        is_plain_text
                        and all(self.document_edges)
                        and json_key is not None
                        and _is_confirmed_command_field_name(json_key)
                    ):
                        inner_scalar = self._containing(self.scalars, self.scalar_starts, start, end)
                        if (
                            inner_scalar is not None
                            and literal.content_start <= inner_scalar[0]
                            and inner_scalar[1] <= literal.content_end
                        ):
                            narrow_bounds: tuple[int, int] | None = None
                            cd_matched, cd_quote = _cd_command_quote_before(
                                self.text,
                                literal.content_start,
                                inner_scalar[0],
                                reject_backslashes=True,
                                allow_open_quote=True,
                            )
                            if cd_matched:
                                if cd_quote is not None:
                                    if (
                                        inner_scalar[1] < literal.content_end
                                        and self.text[inner_scalar[1]] == cd_quote
                                        and _has_confirmed_shell_arg_end(
                                            self.text,
                                            inner_scalar[1] + 1,
                                            self.document_edges,
                                            scope_end=literal.content_end,
                                        )
                                    ):
                                        narrow_bounds = (inner_scalar[0], inner_scalar[1])
                                elif (
                                    not any(
                                        ch in _UNQUOTED_SHELL_OPERATORS
                                        for ch in self.text[inner_scalar[0] : inner_scalar[1]]
                                    )
                                    and _has_confirmed_shell_arg_end(
                                        self.text,
                                        inner_scalar[1],
                                        self.document_edges,
                                        scope_end=literal.content_end,
                                    )
                                ):
                                    narrow_bounds = (inner_scalar[0], inner_scalar[1])
                            else:
                                inner_assignment = _ASSIGNMENT.match(
                                    self.text, inner_scalar[0], inner_scalar[1]
                                )
                                if (
                                    inner_assignment is not None
                                    and inner_assignment.end() <= start
                                    and not any(
                                        ch in _UNQUOTED_SHELL_OPERATORS
                                        for ch in self.text[inner_assignment.end() : inner_scalar[1]]
                                    )
                                    and _has_confirmed_shell_arg_end(
                                        self.text,
                                        inner_scalar[1],
                                        self.document_edges,
                                        scope_end=literal.content_end,
                                    )
                                    and _is_path_assignment_prefix(
                                        self.text,
                                        literal.content_start,
                                        inner_scalar[0],
                                        self.text[inner_scalar[0] : inner_assignment.end() - 1],
                                        reject_backslashes=True,
                                    )
                                ):
                                    narrow_bounds = (inner_assignment.end(), inner_scalar[1])
                            if narrow_bounds is not None:
                                segment = _narrow_path_segment(
                                    self.text,
                                    narrow_bounds[0],
                                    narrow_bounds[1],
                                    start,
                                    end,
                                )
                                if segment is not None:
                                    return bounded(*segment)
                return bounded(literal.content_start, literal.content_end)
            return unknown
        scalar = self._containing(self.scalars, self.scalar_starts, start, end)
        if scalar is None:
            return unknown
        if scalar not in self.scalar_cache:
            left, right = scalar
            assignment = _ASSIGNMENT.match(self.text, left, right)
            if assignment:
                left = assignment.end()
            elif ":" in self.text[left:right]:
                # Reuse strict key grammars; a colon alone does not prove that
                # an unlabelled secret starts with a field name.
                from recognizers.credential_rules import (
                    LoginRecognizer,
                    PasswordRecognizer,
                    SecretKeyRecognizer,
                    AuthTokenRecognizer,
                )
                for recognizer in (LoginRecognizer, PasswordRecognizer, SecretKeyRecognizer, AuthTokenRecognizer):
                    for rule in recognizer.RULES:
                        if not rule.rule_id.startswith("credential.kv."):
                            continue
                        match = rule.regex.match(self.text, left, right)
                        if match:
                            left = match.start("value")
                            break
                    else:
                        continue
                    break
            self.scalar_cache[scalar] = left, right
        left, right = self.scalar_cache[scalar]
        if (
            label in _PATH_BOUNDED_CREDENTIAL_TYPES
            and left <= start
            and self.value_role != VALUE_ROLE_JSON_KEY
        ):
            scalar_confirmed = False
            if (
                is_json_value
                and all(self.document_edges)
                and left == 0
                and right == len(self.text)
            ):
                scalar_confirmed = _is_confirmed_path_field_name(self.field_name)
            elif is_plain_text:
                scalar_confirmed = _is_standalone_plain_text_scalar_path(
                    self.text, scalar[0], left, right, self.document_edges
                )
            elif is_confirmed_command:
                if left > scalar[0] and self.text[left - 1] == "=":
                    scalar_confirmed = (
                        not any(ch in _UNQUOTED_SHELL_OPERATORS for ch in self.text[left:right])
                        and _has_confirmed_shell_arg_end(self.text, right, self.document_edges)
                        and _is_path_assignment_prefix(
                            self.text, 0, scalar[0], self.text[scalar[0] : left - 1]
                        )
                    )
                elif left == scalar[0]:
                    cd_matched, cd_quote = _cd_command_quote_before(
                        self.text, 0, left, allow_open_quote=True
                    )
                    if cd_matched:
                        if cd_quote is not None:
                            scalar_confirmed = (
                                right < len(self.text)
                                and self.text[right] == cd_quote
                                and _has_confirmed_shell_arg_end(
                                    self.text, right + 1, self.document_edges
                                )
                            )
                        else:
                            scalar_confirmed = (
                                not any(
                                    ch in _UNQUOTED_SHELL_OPERATORS for ch in self.text[left:right]
                                )
                                and _has_confirmed_shell_arg_end(
                                    self.text, right, self.document_edges
                                )
                            )
            if scalar_confirmed:
                segment = _narrow_path_segment(self.text, left, right, start, end)
                if segment is not None:
                    return bounded(*segment)
        return bounded(left, right) if left <= start else bounded(start, right, confirm_left=False)


_PII_SPLIT_WORD_TYPES = frozenset({"PERSON", "ORGANIZATION", "LOCATION"})
_MAX_SPLIT_WORD_PREFIX = 4
_MIN_SPLIT_WORD_SPAN = 4
_SPLIT_WORD_LEFT_FORBIDDEN = frozenset("_\\/@#$")
_SPLIT_WORD_RIGHT_FORBIDDEN = frozenset("_(/[]=")


def _is_cyrillic_letter(ch: str) -> bool:
    return ("А" <= ch <= "я") or ch in "Ёё"


def _is_ascii_letter(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def _expand_split_word_left(
    text: str,
    span: Span,
    document_edges: tuple[bool, bool],
) -> Span:
    """Recover a WordPiece leading subword (1..4 letters) when a PII span starts mid-word."""
    start, end, label, score = span
    if (
        label not in _PII_SPLIT_WORD_TYPES
        or start <= 0
        or end > len(text)
        or (end - start) < _MIN_SPLIT_WORD_SPAN
        or not text[start].isalpha()
        or not text[start - 1].isalpha()
    ):
        return span
    new_start = start
    while new_start > 0 and text[new_start - 1].isalpha():
        new_start -= 1
    if not 1 <= (start - new_start) <= _MAX_SPLIT_WORD_PREFIX:
        return span
    if new_start == 0:
        if not document_edges[0]:
            return span
    elif (
        text[new_start - 1].isalnum()
        or text[new_start - 1] in _SPLIT_WORD_LEFT_FORBIDDEN
    ):
        return span
    # Inspect the full lexeme including characters past `end` so trailing code
    # suffixes (e.g. `testvalueID`, `toolmeadow()`, `name_v2`) never get expanded.
    lexeme_end = start
    while lexeme_end < len(text) and text[lexeme_end].isalpha():
        lexeme_end += 1
    if lexeme_end > end:
        return span
    if lexeme_end == len(text):
        if not document_edges[1]:
            return span
    elif (
        text[lexeme_end].isalnum()
        or text[lexeme_end] in _SPLIT_WORD_RIGHT_FORBIDDEN
    ):
        return span
    full_word = text[new_start:lexeme_end]
    is_cyrillic = all(_is_cyrillic_letter(ch) for ch in full_word)
    is_ascii = (not is_cyrillic) and all(_is_ascii_letter(ch) for ch in full_word)
    if not (is_cyrillic or is_ascii):
        return span
    is_upper = full_word.isupper()
    is_title = full_word[0].isupper() and full_word[1:].islower()
    if is_ascii:
        # All-lowercase ASCII tokens (e.g. `toolmeadow`, `testvalue`) are ambiguous code identifiers.
        if not (is_upper or is_title):
            return span
    elif not (is_upper or is_title or full_word.islower()):
        return span
    if (
        new_start > 0
        and text[new_start - 1] == "."
        and new_start >= 2
        and (text[new_start - 2].isalnum() or text[new_start - 2] in "_)")
        and full_word.islower()
    ):
        return span
    return (new_start, end, label, score)


def expand_value_spans(
    text: str,
    spans: list[Span],
    mode: str,
    *,
    field_name: str | None = None,
    value_role: str | None = None,
    document_edges: tuple[bool, bool] = (True, True),
) -> list[Span]:
    """Preserve input order and duplicates for source-evidence associations."""
    return [
        value.span
        for value in expand_value_spans_with_evidence(
            text,
            spans,
            mode,
            field_name=field_name,
            value_role=value_role,
            document_edges=document_edges,
        )
    ]


def expand_value_spans_with_evidence(
    text: str,
    spans: list[Span],
    mode: str,
    *,
    field_name: str | None = None,
    value_role: str | None = None,
    document_edges: tuple[bool, bool] = (True, True),
) -> list[ValueSpanExpansion]:
    """Use the existing grammar to distinguish bounded values from no-ops."""
    if mode not in SPAN_POSTPROCESSING_MODES:
        raise ValueError(f"unknown span post-processing mode: {mode}")
    if mode == SPAN_POSTPROCESSING_NONE:
        return [ValueSpanExpansion(span) for span in spans]
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if not any(label in labels for _, _, label, _ in spans):
        return [ValueSpanExpansion(span) for span in spans]
    boundaries = _ValueBoundaries(
        text,
        contracts=any(label in CONTRACT_TYPES for _, _, label, _ in spans),
        field_name=field_name,
        value_role=value_role,
        document_edges=document_edges,
    )
    return [
        boundaries.expand(span) if span[2] in labels else ValueSpanExpansion(span)
        for span in spans
    ]


def postprocess_spans(
    text: str,
    spans: list[Span],
    mode: str,
    *,
    field_name: str | None = None,
    value_role: str | None = None,
    document_edges: tuple[bool, bool] = (True, True),
) -> list[Span]:
    repaired = expand_value_spans(
        text,
        spans,
        mode,
        field_name=field_name,
        value_role=value_role,
        document_edges=document_edges,
    )
    if mode == SPAN_POSTPROCESSING_NONE:
        return repaired
    if any(label in _PII_SPLIT_WORD_TYPES for _, _, label, _ in repaired):
        repaired = [
            _expand_split_word_left(text, span, document_edges)
            if span[2] in _PII_SPLIT_WORD_TYPES
            else span
            for span in repaired
        ]
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if not any(label in labels for _, _, label, _ in spans) and repaired == spans:
        return repaired
    # Only exact duplicates are redundant; scores/types and overlaps survive.
    return sorted(set(repaired))
