"""Keep secrets out of the log"""
import re


def redact_card_numbers(text: str) -> str:
    """Redact JSON `cardNo` values from log output when privacy mode is enabled"""
    return re.sub(r'("cardNo"\s*:\s*")(?:[^"\\]|\\.)*', r'\1***', text, flags=re.IGNORECASE)


def redact_passwords(text: str) -> str:
    """Redact the JSON passwords from log output"""
    return re.sub(r'("(?:newPassword|password)"\s*:\s*")(?:[^"\\]|\\.)*', r'\1***', text, flags=re.IGNORECASE)
