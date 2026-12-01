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
_PATH_PREFIX_RE = re.compile(r"^(?:/|\./|\.\./|~/)")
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
_JSON_KEY_PREFIX_RE = re.compile(r'"([^"\\]{1,64})"\s*:\s*$')
_CD_PREFIX_RE = re.compile(
    r"""(?:^|[\n;|&(`"'])\s*(?:builtin\s+)?cd(?:\s+(?:-[LPe@]+|--))*\s+["']?$"""
)
_PATH_ASSIGNMENT_PREFIX_RE = re.compile(r"(?:^|[\s;|&(`'\"])([A-Za-z_][A-Za-z0-9_.-]{0,63})=$")
_UNPADDED_BASE64_ONLY_RE = re.compile(r"^[A-Za-z0-9/]+$")


def _is_confirmed_path_field_name(name: str | None) -> bool:
    return bool(name and name.strip().lower() in _CONFIRMED_PATH_FIELD_NAMES)


def _has_confirmed_path_role(
    text: str,
    left: int,
    right: int,
    *,
    context_start: int,
    is_json_string: bool,
    field_name: str | None,
) -> bool:
    """Return True only when the specific value at [left, right) has a confirmed path role."""
    if field_name is not None and left == 0 and right == len(text):
        if _is_confirmed_path_field_name(field_name):
            return True
    prefix_window = text[max(0, context_start - 128) : context_start]
    if is_json_string:
        key_match = _JSON_KEY_PREFIX_RE.search(prefix_window)
        if key_match and _is_confirmed_path_field_name(key_match.group(1)):
            return True
    if _CD_PREFIX_RE.search(prefix_window):
        return True
    assign_match = _PATH_ASSIGNMENT_PREFIX_RE.search(prefix_window)
    if assign_match and _is_confirmed_path_field_name(assign_match.group(1)):
        return True
    return False


def _filesystem_path_segment(
    text: str,
    left: int,
    right: int,
    start: int,
    end: int,
    *,
    context_start: int,
    is_json_string: bool,
    field_name: str | None,
) -> tuple[int, int] | None:
    """Bound SECRET_KEY/AUTH_TOKEN expansion to one segment of a structurally confirmed path."""
    if start < left or end > right or "/" in text[start:end]:
        return None
    if not _has_confirmed_path_role(
        text,
        left,
        right,
        context_start=context_start,
        is_json_string=is_json_string,
        field_name=field_name,
    ):
        return None
    value = text[left:right]
    if "/" not in value or "://" in value or "+" in value or "=" in value:
        return None
    if any(ch in "\r\n\t" for ch in value):
        return None
    # Guard against conflict with canonical unpadded Base64 (e.g. alpha/bravo/charly/delta).
    if (
        not _PATH_PREFIX_RE.match(value)
        and len(value) >= 16
        and len(value) % 4 == 0
        and _UNPADDED_BASE64_ONLY_RE.match(value)
    ):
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
    def __init__(self, text, *, contracts, field_name: str | None = None):
        self.text = text
        self.field_name = field_name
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
                    segment = _filesystem_path_segment(
                        self.text,
                        literal.content_start,
                        literal.content_end,
                        start,
                        end,
                        context_start=literal.start,
                        is_json_string=(self.text[literal.start:literal.content_start] == '"'),
                        field_name=self.field_name,
                    )
                    if segment is not None:
                        return bounded(*segment)
                    inner_scalar = self._containing(self.scalars, self.scalar_starts, start, end)
                    if (
                        inner_scalar is not None
                        and literal.content_start <= inner_scalar[0]
                        and inner_scalar[1] <= literal.content_end
                    ):
                        segment = _filesystem_path_segment(
                            self.text,
                            inner_scalar[0],
                            inner_scalar[1],
                            start,
                            end,
                            context_start=inner_scalar[0],
                            is_json_string=False,
                            field_name=None,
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
            segment = _filesystem_path_segment(
                self.text,
                left,
                right,
                start,
                end,
                context_start=left,
                is_json_string=False,
                field_name=self.field_name,
            )
            if segment is not None:
                return bounded(*segment)
        return bounded(left, right) if left <= start else bounded(start, right, confirm_left=False)


def expand_value_spans(
    text: str, spans: list[Span], mode: str, *, field_name: str | None = None,
) -> list[Span]:
    """Preserve input order and duplicates for source-evidence associations."""
    return [
        value.span
        for value in expand_value_spans_with_evidence(text, spans, mode, field_name=field_name)
    ]


def expand_value_spans_with_evidence(
    text: str, spans: list[Span], mode: str, *, field_name: str | None = None,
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
    )
    repaired = []
    for span in spans:
        repaired.append(boundaries.expand(span) if span[2] in labels else ValueSpanExpansion(span))
    return repaired


def postprocess_spans(
    text: str, spans: list[Span], mode: str, *, field_name: str | None = None,
) -> list[Span]:
    repaired = expand_value_spans(text, spans, mode, field_name=field_name)
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if mode == SPAN_POSTPROCESSING_NONE or not any(label in labels for _, _, label, _ in spans):
        return repaired
    # Only exact duplicates are redundant; scores/types and overlaps survive.
    return sorted(set(repaired))
