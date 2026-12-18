"""POSTMARK_TOKEN pasted with a space or a line break around it still sends (17 Dec 2026).

The HTTP client refuses a header value with whitespace at either end (h11: LocalProtocolError, before Postmark sees
the request), so every e-mail failed from the moment such a value was set. The settings keep the token without it.
"""

import pytest

from config.settings import Settings


@pytest.mark.parametrize("pasted", ["pm-token\n", " pm-token", "pm-token \r\n", "\tpm-token\t"])
def test_a_token_pasted_with_spaces_around_is_kept_without_them(pasted):
    assert Settings(_env_file=None, postmark_token=pasted).postmark_token == "pm-token"


@pytest.mark.parametrize("given", ["pm-token", ""])
def test_a_clean_token_or_none_is_left_as_it_is(given):
    assert Settings(_env_file=None, postmark_token=given).postmark_token == given


def test_the_token_from_the_environment_is_cleaned_too(monkeypatch):
    monkeypatch.setenv("POSTMARK_TOKEN", "pm-token\n")
    assert Settings(_env_file=None).postmark_token == "pm-token"
