"""Token version checks (no database required)."""
from app.core.security import token_version_matches


def test_matching_version_is_accepted():
    assert token_version_matches({"ver": 3}, 3)
    assert token_version_matches({"ver": 0}, 0)


def test_old_tokens_are_rejected_after_a_bump():
    assert not token_version_matches({"ver": 2}, 3)
    assert not token_version_matches({}, 1)


def test_malformed_versions_are_rejected():
    assert not token_version_matches({"ver": "abc"}, 1)
    assert not token_version_matches({"ver": None}, 1)
    assert token_version_matches({}, 0)
