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
    _ALLOWED_PHONE_SUFFIX_RE = re.compile(
        r"^(?:ext|ex|x)\d{1,6}$",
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

    @classmethod
    def _is_embedded_in_non_phone_token(cls, text: str, start: int, end: int) -> bool:
        """Reject bare digit candidates embedded inside hex hashes or machine IDs."""
        match_text = text[start:end]
        left = start
        while left > 0 and text[left - 1].isascii() and text[left - 1].isalnum():
            left -= 1
        right = end
        while right < len(text) and text[right].isascii() and text[right].isalnum():
            right += 1

        prefix = text[left:start]
        suffix = text[end:right]
        if not prefix and not suffix:
            return False

        # Formatted numbers with spaces/parentheses or explicit +7 are not hex/machine IDs.
        if any(ch in match_text for ch in " ()"):
            return False
        left_ok = (
            not prefix
            or match_text.startswith("+")
            or prefix.lower() in cls._ALLOWED_PHONE_PREFIXES
        )
        right_ok = (
            not suffix
            or bool(cls._ALLOWED_PHONE_SUFFIX_RE.match(suffix))
        )
        if left_ok and right_ok:
            return False
        return True

    def analyze(self, text: str, entities: List[str], nlp_artifacts=None, regex_flags=None):
        results = super().analyze(
            text=text,
            entities=entities,
            nlp_artifacts=nlp_artifacts,
            regex_flags=regex_flags,
        )
        return [
            result
            for result in results
            if not self._is_embedded_in_non_phone_token(text, result.start, result.end)
        ]

    def validate_result(self, pattern_text: str) -> bool:
        """Validate that the matched text looks like a real phone number."""
        digits = re.sub(r"\D", "", pattern_text)
        # After stripping non-digits, should have 10 or 11 digits
        if len(digits) == 11 and digits[0] in ("7", "8"):
            return True
        if len(digits) == 10:
            return True
        return False
