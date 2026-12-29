from decimal import Decimal

import pytest

from src.ledger.models import JournalEntry, Posting, Side, ValidationError
from src.ledger.validation import validate_entry


def entry(*postings, key="k-1"):
    return JournalEntry(reference="INV-1", idempotency_key=key, postings=tuple(postings))


def test_validate_entry_balanced_entry_passes():
    validate_entry(entry(Posting("cash", Side.DEBIT, Decimal("10.00"), "AED"),
                         Posting("revenue", Side.CREDIT, Decimal("10.00"), "AED")))


def test_validate_entry_unbalanced_raises():
    with pytest.raises(ValidationError, match="not balanced"):
        validate_entry(entry(Posting("cash", Side.DEBIT, Decimal("10.00"), "AED"),
                             Posting("revenue", Side.CREDIT, Decimal("9.99"), "AED")))


def test_validate_entry_too_many_decimals_raises():
    with pytest.raises(ValidationError, match="decimal places"):
        validate_entry(entry(Posting("cash", Side.DEBIT, Decimal("10.001"), "AED"),
                             Posting("revenue", Side.CREDIT, Decimal("10.001"), "AED")))
