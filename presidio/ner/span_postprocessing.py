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
_SIMPLE_PATH_SEG_RE = re.compile(r"^(?:\.?[a-z0-9][a-z0-9._-]*|[A-Z][a-z0-9._-]*|\.\.)$")
_FILE_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")


def _filesystem_path_segment(
    text: str, left: int, right: int, start: int, end: int,
) -> tuple[int, int] | None:
    """Bound SECRET_KEY/AUTH_TOKEN expansion to one segment of a multi-segment filesystem path."""
    if start < left or end > right or "/" in text[start:end]:
        return None
    value = text[left:right]
    if "/" not in value or "://" in value or "+" in value or "=" in value:
        return None
    if any(ch.isspace() for ch in value):
        return None
    slash_count = value.count("/")
    has_path_prefix = bool(_PATH_PREFIX_RE.match(value))
    if not (has_path_prefix and slash_count >= 2) and slash_count < 3:
        return None
    rel_left = value.rfind("/", 0, start - left)
    seg_left = left if rel_left == -1 else left + rel_left + 1
    rel_right = value.find("/", end - left)
    seg_right = right if rel_right == -1 else left + rel_right
    if seg_left == left and seg_right == right:
        return None
    other_segments = []
    pos = left
    for part in value.split("/"):
        part_end = pos + len(part)
        if part and not (pos == seg_left and part_end == seg_right):
            other_segments.append(part)
        pos = part_end + 1
    if len(other_segments) < 2:
        return None
    ordinary = sum(
        1 for seg in other_segments
        if _SIMPLE_PATH_SEG_RE.match(seg) or _FILE_EXT_RE.search(seg)
    )
    if ordinary < 2 or ordinary < len(other_segments) * 0.6:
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
    def __init__(self, text, *, contracts):
        self.text = text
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
                        self.text, literal.content_start, literal.content_end, start, end,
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
            segment = _filesystem_path_segment(self.text, left, right, start, end)
            if segment is not None:
                return bounded(*segment)
        return bounded(left, right) if left <= start else bounded(start, right, confirm_left=False)


def expand_value_spans(text: str, spans: list[Span], mode: str) -> list[Span]:
    """Preserve input order and duplicates for source-evidence associations."""
    return [value.span for value in expand_value_spans_with_evidence(text, spans, mode)]


def expand_value_spans_with_evidence(
    text: str, spans: list[Span], mode: str,
) -> list[ValueSpanExpansion]:
    """Use the existing grammar to distinguish bounded values from no-ops."""
    if mode not in SPAN_POSTPROCESSING_MODES:
        raise ValueError(f"unknown span post-processing mode: {mode}")
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if mode == SPAN_POSTPROCESSING_NONE or not any(label in labels for _, _, label, _ in spans):
        return [ValueSpanExpansion(span) for span in spans]
    boundaries = _ValueBoundaries(text, contracts=any(label in CONTRACT_TYPES for _, _, label, _ in spans))
    repaired = []
    for span in spans:
        repaired.append(boundaries.expand(span) if span[2] in labels else ValueSpanExpansion(span))
    return repaired


def postprocess_spans(text: str, spans: list[Span], mode: str) -> list[Span]:
    repaired = expand_value_spans(text, spans, mode)
    labels = CREDENTIAL_TYPES | (CONTRACT_TYPES if mode == SPAN_POSTPROCESSING_SECRETS_CONTRACTS else frozenset())
    if mode == SPAN_POSTPROCESSING_NONE or not any(label in labels for _, _, label, _ in spans):
        return repaired
    # Only exact duplicates are redundant; scores/types and overlaps survive.
    return sorted(set(repaired))
