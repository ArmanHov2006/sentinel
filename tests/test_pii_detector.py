"""Tests for the default PII entity list, using Presidio's real recognizers."""

import pytest
import spacy
from presidio_analyzer import AnalyzerEngine
from presidio_analyzer.nlp_engine import SpacyNlpEngine

from sentinel.domain.models import PIIType
from sentinel.shield import pii_detector
from sentinel.shield.pii_detector import PIIDetector
from sentinel.shield.pii_shield import PIIAction, PIIShield


@pytest.fixture
def detector(monkeypatch):
    """A real Presidio analyzer on an empty English pipeline.

    Cards, SSNs, IPs and emails are found by pattern, so no language model has
    to be downloaded. Names and places need one and are not tested here.
    """
    engine = SpacyNlpEngine(models=[{"lang_code": "en", "model_name": "blank"}])
    engine.nlp = {"en": spacy.blank("en")}
    monkeypatch.setattr(pii_detector, "_build_analyzer", lambda: AnalyzerEngine(nlp_engine=engine))
    return PIIDetector()


# Sample values that belong to nobody: a test card number from payment docs, an
# SSN from an old government pamphlet, a private address and a 555 phone number.
@pytest.mark.parametrize(
    ("text", "secret", "expected"),
    [
        ("My card is 4111 1111 1111 1111, ok?", "4111 1111 1111 1111", PIIType.CREDIT_CARD),
        ("My SSN is 219-09-9999.", "219-09-9999", PIIType.SSN),
        ("The server is at 192.168.0.1 today", "192.168.0.1", PIIType.IP_ADDRESS),
        ("Write to jane@example.com please", "jane@example.com", PIIType.EMAIL),
        ("Try 416-555-0199 tonight", "416-555-0199", PIIType.PHONE),
    ],
)
def test_defaults_find_and_redact(detector, text, secret, expected):
    assert expected in {finding.type for finding in detector.detect(text)}
    redacted = PIIShield(action=PIIAction.REDACT, detector=detector).scan_text(text).processed_text
    assert secret not in redacted
    assert not any(part in redacted for part in secret.replace("@", " ").split() if len(part) > 3)
