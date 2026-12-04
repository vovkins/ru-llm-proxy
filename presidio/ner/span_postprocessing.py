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
_JSON_KEY_PREFIX_RE = re.compile(r'"([^"\\]{1,64})"\s*:\s*$')
_CD_COMMAND_ONLY_RE = re.compile(
    r"^\s*(?:builtin\s+)?cd(?:\s+(?:-[LPe@]+|--))*\s+$"
)
_PATH_ASSIGNMENT_PREFIX_RE = re.compile(
    r"(?:^|[\s;|&(])([A-Za-z_][A-Za-z0-9_.-]{0,63})=$"
)
_STANDARD_BASE64_ONLY_RE = re.compile(r"^[A-Za-z0-9/]+$")
_CANONICAL_MOD2_TAIL_CHARS = frozenset("AQgw")
_CANONICAL_MOD3_TAIL_CHARS = frozenset("AEIMQUYcgkosw048")
_MAX_CD_SCAN_CHARS = 4096


def _is_confirmed_path_field_name(name: str | None) -> bool:
    return bool(name and name.strip().lower() in _CONFIRMED_PATH_FIELD_NAMES)


def _is_confirmed_command_field_name(name: str | None) -> bool:
    return bool(name and name.strip().lower() in _CONFIRMED_COMMAND_FIELD_NAMES)


def _json_key_before(text: str, pos: int) -> str | None:
    prefix_window = text[max(0, pos - 128) : pos]
    match = _JSON_KEY_PREFIX_RE.search(prefix_window)
    return match.group(1) if match else None


def _assignment_key_before(text: str, pos: int) -> str | None:
    prefix_window = text[max(0, pos - 128) : pos]
    match = _PATH_ASSIGNMENT_PREFIX_RE.search(prefix_window)
    return match.group(1) if match else None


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


def _is_cd_command_prefix(
    text: str,
    scope_start: int,
    path_start: int,
    *,
    reject_backslashes: bool = False,
) -> bool:
    """Return True only when path_start is the direct path argument of an unquoted cd command.

    Scans from scope_start so multi-line quotes, heredocs, and shell comments
    cannot be misread as a new cd command on a later line or after ';'.
    """
    if path_start <= scope_start:
        return False
    if path_start - scope_start > _MAX_CD_SCAN_CHARS:
        return False
    if reject_backslashes and "\\" in text[scope_start:path_start]:
        return False
    quote: str | None = None
    quote_pos = -1
    escaped = False
    in_comment = False
    cmd_start = scope_start
    for idx in range(scope_start, path_start):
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
        if quote == '"':
            if ch == '"':
                quote = None
                quote_pos = -1
            continue
        if ch == "#" and (idx == scope_start or text[idx - 1] in " \t\r\n;|&("):
            in_comment = True
            continue
        if ch == "<" and idx + 1 < path_start and text[idx + 1] == "<":
            # Conservatively reject heredocs/here-strings without a full shell parser.
            return False
        if ch in ("'", '"'):
            quote = ch
            quote_pos = idx
            continue
        if ch in ("\n", ";", "&", "|", "("):
            cmd_start = idx + 1
    if escaped or in_comment:
        return False
    if quote is not None:
        # Allow a quote only when it wraps the path argument itself (e.g. cd "/path"),
        # never when cd itself sits inside a quoted literal (e.g. echo 'cd /path').
        if quote_pos != path_start - 1:
            return False
        return bool(_CD_COMMAND_ONLY_RE.match(text[cmd_start:quote_pos]))
    return bool(_CD_COMMAND_ONLY_RE.match(text[cmd_start:path_start]))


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
    if any(ch in "\r\n\t" for ch in value):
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
        document_edges: tuple[bool, bool] = (True, True),
    ):
        self.text = text
        self.field_name = field_name
        self.document_edges = document_edges
        self.strings = StringSpans(text)
        self.scalars = [match.span() for match in _SCALAR.finditer(text)]
        self.scalar_starts = [start for start, _ in self.scalars]
        self.scalar_cache = {}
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
        literal = self.strings.at(start)
        if literal is not None:
            if literal.content_start <= start < end <= literal.content_end:
                if label in _PATH_BOUNDED_CREDENTIAL_TYPES:
                    is_json_string = self.text[literal.start:literal.content_start] == '"'
                    json_key = _json_key_before(self.text, literal.start) if is_json_string else None
                    whole_literal_confirmed = False
                    if json_key is not None:
                        whole_literal_confirmed = _is_confirmed_path_field_name(json_key)
                    elif self.field_name is None or _is_confirmed_command_field_name(self.field_name):
                        whole_literal_confirmed = (
                            (
                                self.document_edges[0]
                                and _is_cd_command_prefix(self.text, 0, literal.start)
                            )
                            or _is_confirmed_path_field_name(
                                _assignment_key_before(self.text, literal.start)
                            )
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
                        self.document_edges[0]
                        and json_key is not None
                        and _is_confirmed_command_field_name(json_key)
                    ):
                        inner_scalar = self._containing(self.scalars, self.scalar_starts, start, end)
                        if (
                            inner_scalar is not None
                            and literal.content_start <= inner_scalar[0]
                            and inner_scalar[1] <= literal.content_end
                            and _is_cd_command_prefix(
                                self.text,
                                literal.content_start,
                                inner_scalar[0],
                                reject_backslashes=True,
                            )
                        ):
                            segment = _narrow_path_segment(
                                self.text,
                                inner_scalar[0],
                                inner_scalar[1],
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
        if label in _PATH_BOUNDED_CREDENTIAL_TYPES and left <= start:
            scalar_confirmed = False
            if (
                self.field_name is not None
                and all(self.document_edges)
                and left == 0
                and right == len(self.text)
            ):
                scalar_confirmed = _is_confirmed_path_field_name(self.field_name)
            elif self.field_name is None or _is_confirmed_command_field_name(self.field_name):
                if left > scalar[0] and self.text[left - 1] == "=":
                    scalar_confirmed = _is_confirmed_path_field_name(
                        self.text[scalar[0] : left - 1]
                    )
                elif left == scalar[0] and self.document_edges[0]:
                    scalar_confirmed = _is_cd_command_prefix(self.text, 0, left)
            if scalar_confirmed:
                segment = _narrow_path_segment(self.text, left, right, start, end)
                if segment is not None:
                    return bounded(*segment)
        return bounded(left, right) if left <= start else bounded(start, right, confirm_left=False)


def expand_value_spans(
    text: str,
    spans: list[Span],
    mode: str,
    *,
    field_name: str | None = None,
    document_edges: tuple[bool, bool] = (True, True),
) -> list[Span]:
    """Preserve input order and duplicates for source-evidence associations."""
    return [
        value.span
        for value in expand_value_spans_with_evidence(
            text, spans, mode, field_name=field_name, document_edges=document_edges
        )
    ]


def expand_value_spans_with_evidence(
    text: str,
    spans: list[Span],
    mode: str,
    *,
    field_name: str | None = None,
    document_edges: tuple[bool, bool] = (True, True),
) -> list[ValueSpanExpansion]:
    """Use the existing grammar to distinguish bounded values from no-ops."""
    if mode not in SPAN_POSTPROCESSING_MODES:
        raise ValueError(f"unknown span post-processing mode: {mode}")
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if mode == SPAN_POSTPROCESSING_NONE or not any(label in labels for _, _, label, _ in spans):
        return [ValueSpanExpansion(span) for span in spans]
    boundaries = _ValueBoundaries(
        text,
        contracts=any(label in CONTRACT_TYPES for _, _, label, _ in spans),
        field_name=field_name,
        document_edges=document_edges,
    )
    repaired = []
    for span in spans:
        repaired.append(boundaries.expand(span) if span[2] in labels else ValueSpanExpansion(span))
    return repaired


def postprocess_spans(
    text: str,
    spans: list[Span],
    mode: str,
    *,
    field_name: str | None = None,
    document_edges: tuple[bool, bool] = (True, True),
) -> list[Span]:
    repaired = expand_value_spans(
        text, spans, mode, field_name=field_name, document_edges=document_edges
    )
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if mode == SPAN_POSTPROCESSING_NONE or not any(label in labels for _, _, label, _ in spans):
        return repaired
    # Only exact duplicates are redundant; scores/types and overlaps survive.
    return sorted(set(repaired))
