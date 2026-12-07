"""Russian phone number recognizer."""

import re
from typing import List

from presidio_analyzer import Pattern, PatternRecognizer


class RuPhoneRecognizer(PatternRecognizer):
    """Recognize Russian phone numbers in various formats.

    Supports:
      - +7 (XXX) XXX-XX-XX
      - +7XXXXXXXXXX
      - 8XXXXXXXXXX
      - 8 (XXX) XXX-XX-XX
      - With spaces, dashes, dots as separators
    """

    PATTERNS = [
        # +7 (XXX) XXX-XX-XX or variations; preserve Unicode digit boundaries on both sides.
        Pattern(
            name="ru_phone_with_country_code",
            regex=r"(?<!\d)(?:\+?7|8)[\s\-\.]?\(?\d{3}\)?[\s\-\.]?\d{3}[\s\-\.]?\d{2}[\s\-\.]?\d{2}(?!\d)",
            score=0.85,
        ),
        # 10-digit number starting with 9 (mobile without prefix)
        Pattern(
            name="ru_phone_mobile_10digit",
            regex=r"(?<!\d)9\d{9}(?!\d)",
            score=0.5,
        ),
    ]

    _ALLOWED_PHONE_PREFIXES = frozenset({
        "tel", "phone", "mob", "mobile", "fax", "call",
    })
    _MAX_ALLOWED_PREFIX_LEN = max(len(prefix) for prefix in _ALLOWED_PHONE_PREFIXES)
    _MAX_FORMATTED_LABEL_PREFIX_LEN = 32
    _MAX_EXTENSION_SCAN_CHARS = 20
    _HEX_CHARS = frozenset("0123456789abcdefABCDEF")
    _ALLOWED_PHONE_SUFFIX_RE = re.compile(
        r"(?:ext\.?|ex\.?|x)[ \t]*[0-9]{1,6}(?![A-Za-z\d])",
        re.IGNORECASE,
    )

    CONTEXT = [
        "телефон", "тел", "тел.", "мобильный", "сотовый",
        "звонить", "позвонить", "набрать", "номер",
        "phone", "tel", "mobile", "call",
        "контактный", "т.", "mob.",
    ]

    def __init__(
        self,
        name: str = "RuPhoneRecognizer",
        supported_language: str = "ru",
        supported_entity: str = "PHONE_NUMBER",
    ):
        super().__init__(
            supported_entity=supported_entity,
            patterns=self.PATTERNS,
            context=self.CONTEXT,
            name=name,
            supported_language=supported_language,
        )

    @staticmethod
    def _is_ascii_alnum(ch: str) -> bool:
        return ch.isascii() and ch.isalnum()

    @classmethod
    def _ascii_alnum_run_bounds(cls, text: str, index: int) -> tuple[int, int]:
        """Compute [start, end) of the contiguous ASCII-alnum run containing index."""
        left = index
        while left > 0 and cls._is_ascii_alnum(text[left - 1]):
            left -= 1
        right = index + 1
        text_len = len(text)
        while right < text_len and cls._is_ascii_alnum(text[right]):
            right += 1
        return left, right

    @classmethod
    def _has_valid_right_boundary(cls, text: str, end: int) -> bool:
        if end >= len(text) or not cls._is_ascii_alnum(text[end]):
            return True
        return bool(
            cls._ALLOWED_PHONE_SUFFIX_RE.match(
                text, end, min(len(text), end + cls._MAX_EXTENSION_SCAN_CHARS)
            )
        )

    @classmethod
    def _is_embedded_in_non_phone_token(
        cls,
        text: str,
        start: int,
        end: int,
        *,
        left_run_start: int | None = None,
    ) -> bool:
        """Reject candidates embedded inside hex hashes or machine IDs without O(N^2) rescanning."""
        match_text = text[start:end]
        # Spaces or parentheses never appear inside hex hashes or machine identifiers.
        if any(ch in match_text for ch in " ()"):
            return False

        has_left_alnum = start > 0 and cls._is_ascii_alnum(text[start - 1])
        has_right_alnum = end < len(text) and cls._is_ascii_alnum(text[end])
        if not has_left_alnum and not has_right_alnum:
            return False

        if has_right_alnum and not cls._has_valid_right_boundary(text, end):
            return True

        if not has_left_alnum or match_text.startswith("+"):
            return False

        sep_count = match_text.count("-") + match_text.count(".")
        # Multi-separator phone formats (e.g. 8-903-123-45-67, 8.903.123.45.67) are not hex hashes.
        if sep_count >= 2:
            return False

        if left_run_start is None:
            left_run_start, _ = cls._ascii_alnum_run_bounds(text, start - 1)
        prefix_len = start - left_run_start
        if prefix_len <= cls._MAX_ALLOWED_PREFIX_LEN:
            if text[left_run_start:start].lower() in cls._ALLOWED_PHONE_PREFIXES:
                return False
        if sep_count == 1 and prefix_len <= cls._MAX_FORMATTED_LABEL_PREFIX_LEN:
            prefix = text[left_run_start:start]
            if prefix.isalpha() and not all(ch in cls._HEX_CHARS for ch in prefix):
                return False
        return True

    def analyze(self, text: str, entities: List[str], nlp_artifacts=None, regex_flags=None):
        results = super().analyze(
            text=text,
            entities=entities,
            nlp_artifacts=nlp_artifacts,
            regex_flags=regex_flags,
        )
        if not results:
            return results
        results = sorted(results, key=lambda result: (result.start, result.end))
        filtered = []
        cached_run_start = -1
        cached_run_end = -1
        for result in results:
            start = result.start
            end = result.end
            left_run_start: int | None = None
            if start > 0 and self._is_ascii_alnum(text[start - 1]):
                match_text = text[start:end]
                needs_left_bounds = (
                    not match_text.startswith("+")
                    and not any(ch in match_text for ch in " ()")
                    and (match_text.count("-") + match_text.count(".")) < 2
                    and self._has_valid_right_boundary(text, end)
                )
                if needs_left_bounds:
                    if cached_run_start <= start <= cached_run_end:
                        left_run_start = cached_run_start
                    else:
                        cached_run_start, cached_run_end = self._ascii_alnum_run_bounds(
                            text, start - 1
                        )
                        left_run_start = cached_run_start
            if not self._is_embedded_in_non_phone_token(
                text, start, end, left_run_start=left_run_start
            ):
                filtered.append(result)
        return filtered

    def validate_result(self, pattern_text: str) -> bool:
        """Validate that the matched text looks like a real phone number."""
        digits = re.sub(r"\D", "", pattern_text)
        # After stripping non-digits, should have 10 or 11 digits
        if len(digits) == 11 and digits[0] in ("7", "8"):
            return True
        if len(digits) == 10:
            return True
        return False
