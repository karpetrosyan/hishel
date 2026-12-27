"""
Multi-step RFC 9111 scenarios written as full request/response exchanges.

Each test drives the whole cache state machine (via the bdd DSL) exactly the
way the production loop does: requests come in, origin responses are fed when
the machine asks for them, and outcomes are observed on the delivered
responses and the cache's storage.
"""

from __future__ import annotations

from typing import Dict

import pytest
import time_machine

from hishel import CacheOptions
from tests._core.spec.bdd import CacheScenario, http_date

LAST_WEEK = http_date(7 * 24 * 3600)


def test_304_freshens_stored_response(cache: CacheScenario) -> None:
    """
    RFC 9111 §4.3.4: "the cache MUST update the stored response as described
    in Section 3.2" — a 304 revalidation freshens the stored entry and serves
    it from cache.
    """
    cache.get().responds(200, etag='"abc"', max_age=0).assert_stored()

    exchange = cache.get()
    exchange.assert_needs_revalidation(if_none_match='"abc"')
    exchange.responds(304, etag='"abc"', max_age=7200)
    exchange.assert_from_cache(revalidated=True)

    # The freshened headers are visible in storage.
    assert cache.entry_for().response.headers["cache-control"] == "max-age=7200"


def test_full_response_during_revalidation_replaces_entry(cache: CacheScenario) -> None:
    """
    RFC 9111 §4.3.3: "the cache MUST use the full response to satisfy the
    request" — and the fed response object is marked as stored + revalidated.
    """
    cache.seed(response={"max_age": 0, "etag": '"old"'})

    exchange = cache.get()
    exchange.assert_needs_revalidation(if_none_match='"old"')
    exchange.responds(200, max_age=3600)
    exchange.assert_stored(revalidated=True)


def test_conditional_request_carries_validators(cache: CacheScenario) -> None:
    """
    RFC 9111 §4.3.1: a cache "MUST send the relevant entity tags (using
    If-None-Match)... SHOULD send the Last-Modified value (using
    If-Modified-Since)".
    """
    cache.seed(response={"max_age": 0, "etag": '"abc123"', "last_modified": LAST_WEEK})

    cache.get().assert_needs_revalidation(if_none_match='"abc123"', if_modified_since=LAST_WEEK)


@pytest.mark.parametrize("stored_age", [0, 1800])
def test_age_header_reflects_stored_age(cache: CacheScenario, stored_age: int) -> None:
    """
    RFC 9111 §4: "the cache MUST include a single Age header field in the
    response with a value equal to the stored response's current_age".
    """
    cache.get().responds(200, max_age=3600, age_seconds=stored_age).assert_stored()

    cache.get().assert_age(stored_age, stored_age + 6)


def test_most_recent_of_multiple_fresh_entries_is_served(cache: CacheScenario) -> None:
    """
    RFC 9111 §4: "When more than one suitable response is stored, a cache
    MUST use the most recent one (as determined by the Date header field)."
    """
    cache.seed(response={"max_age": 7200, "age_seconds": 3000})
    cache.seed(response={"max_age": 7200, "age_seconds": 1000})
    cache.seed(response={"max_age": 7200, "age_seconds": 2000})

    cache.get().assert_age(1000, 1006)


def test_most_recent_of_multiple_revalidated_entries_is_served(cache: CacheScenario) -> None:
    """
    RFC 9111 §4: when a 304 freshens more than one stored response, the cache
    MUST serve the most recent one (as determined by Date), not the oldest.
    """
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False):
        cache.seed(response={"max_age": 100, "age_seconds": 3000, "etag": '"v1"', "headers": {"x-version": "1"}})
        cache.seed(response={"max_age": 100, "age_seconds": 1000, "etag": '"v1"', "headers": {"x-version": "3"}})
        cache.seed(response={"max_age": 100, "age_seconds": 2000, "etag": '"v1"', "headers": {"x-version": "2"}})

        exchange = cache.get()
        exchange.assert_needs_revalidation(if_none_match='"v1"')
        exchange.responds(304, etag='"v1"', max_age=7200).assert_from_cache(revalidated=True)

        assert exchange.response.headers["x-version"] == "3"
        assert all(entry.response.headers["cache-control"] == "max-age=7200" for entry in cache.entries)


def test_304_after_prior_200_revalidation_serves_most_recent_entry(cache: CacheScenario) -> None:
    """
    Revalidating with a 200 leaves the previous entry in storage; a subsequent
    304 matching both entries by Last-Modified must serve the newer one.
    """
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=10, last_modified=LAST_WEEK, headers={"x-version": "1"}).assert_stored()

        traveller.shift(20)
        exchange = cache.get()
        exchange.assert_needs_revalidation(if_modified_since=LAST_WEEK)
        exchange.responds(200, max_age=10, last_modified=LAST_WEEK, headers={"x-version": "2"}).assert_stored(
            revalidated=True
        )

        traveller.shift(20)
        exchange = cache.get()
        exchange.assert_needs_revalidation(if_modified_since=LAST_WEEK)
        exchange.responds(304, max_age=60, last_modified=LAST_WEEK).assert_from_cache(revalidated=True)

        assert exchange.response.headers["x-version"] == "2"


def test_missing_date_header_does_not_break_selection(cache: CacheScenario) -> None:
    """A stored response without a Date header must not break entry selection."""
    cache.seed(response={"max_age": 3600, "with_date": False})
    cache.seed(response={"max_age": 3600, "age_seconds": 100})

    cache.get().assert_from_cache()


@pytest.mark.parametrize(
    "vary,stored_headers,mismatching_headers",
    [
        pytest.param(
            "Accept",
            {"accept": "application/json"},
            {"accept": "text/xml"},
            id="accept",
        ),
        pytest.param(
            "Accept-Encoding",
            {"accept-encoding": "gzip"},
            {"accept-encoding": "br"},
            id="accept-encoding",
        ),
        pytest.param(
            "Accept, Accept-Encoding, Accept-Language",
            {"accept": "application/json", "accept-encoding": "gzip", "accept-language": "en-US"},
            {"accept": "application/json", "accept-encoding": "gzip", "accept-language": "fr-FR"},
            id="multiple-vary-headers",
        ),
    ],
)
def test_content_negotiation_with_vary(
    cache: CacheScenario,
    vary: str,
    stored_headers: Dict[str, str],
    mismatching_headers: Dict[str, str],
) -> None:
    """
    RFC 9111 §4.1: selecting header fields nominated by Vary must match for
    reuse; a mismatch demotes the entry to revalidation.
    """
    cache.get(headers=stored_headers).responds(200, max_age=3600, vary=vary).assert_stored()

    cache.get(headers=stored_headers).assert_from_cache()
    cache.get(headers=mismatching_headers).assert_needs_revalidation()


def test_lifecycle_fresh_to_stale(cache: CacheScenario) -> None:
    """
    RFC 9111 §4.2: the same stored response is served while fresh and demoted
    to revalidation once its age exceeds the freshness lifetime.
    """
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=20).assert_stored()
        cache.get().assert_from_cache()

        traveller.shift(30)

        cache.get().assert_needs_revalidation()


@pytest.mark.parametrize("headers", [{}, {"date": "not a date"}])
def test_response_without_valid_date_goes_stale(cache: CacheScenario, headers: Dict[str, str]) -> None:
    """
    RFC 9110 §6.6.1: a cache receiving a response without a Date "MUST record
    the time it was received and append a corresponding Date header field",
    and MAY do the same for an invalid one, so the response still ages.
    """
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=20, headers=headers, with_date=False).assert_stored()
        assert cache.entry_for().response.headers["date"] == "Sat, 01 Aug 2026 12:00:00 GMT"
        cache.get().assert_from_cache()

        traveller.shift(30)

        cache.get().assert_needs_revalidation()


@pytest.mark.parametrize(
    "cache_control",
    ["max-age=0", "max-age=9", "min-fresh=51", "max-age=60, min-fresh=51", "max-age=9, min-fresh=0"],
)
def test_request_freshness_constraints_require_revalidation(cache: CacheScenario, cache_control: str) -> None:
    """RFC 9111 §5.2.1: request preferences can require validating a fresh response."""
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=60, etag='"v1"').assert_stored()
        traveller.shift(10)

        exchange = cache.get(cache_control=cache_control)
        exchange.assert_needs_revalidation(if_none_match='"v1"')
        assert exchange.sent_request is not None
        assert exchange.sent_request.headers["cache-control"] == cache_control
        exchange.responds(304, max_age=60, etag='"v1"').assert_from_cache()


@pytest.mark.parametrize(
    "cache_control",
    ["", "max-age=10", "max-age=11", "min-fresh=50", "min-fresh=49", "max-age=invalid, min-fresh=invalid"],
)
def test_request_freshness_constraints_allow_matching_responses(cache: CacheScenario, cache_control: str) -> None:
    """The exact max-age/min-fresh boundaries allow reuse; invalid directives are ignored."""
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=60).assert_stored()
        traveller.shift(10)

        cache.get(cache_control=cache_control).assert_from_cache()


@pytest.mark.parametrize("cache_control", ["max-age=19", "min-fresh=0"])
def test_request_freshness_constraints_override_allow_stale(cache: CacheScenario, cache_control: str) -> None:
    """Allowing stale responses does not override the client's freshness constraints."""
    cache.options = CacheOptions(allow_stale=True)
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=10, etag='"v1"').assert_stored()
        traveller.shift(20)

        cache.get(cache_control=cache_control).assert_needs_revalidation(if_none_match='"v1"')


@pytest.mark.parametrize("status", [200, 204, 301])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "PROPFIND"])
def test_unsafe_request_invalidates_on_non_error_response(cache: CacheScenario, method: str, status: int) -> None:
    """
    RFC 9111 §4.4: "A cache MUST invalidate the target URI when it receives a
    non-error status code in response to an unsafe request method (including
    methods whose safety is unknown)."
    """
    entry = cache.seed(response={"max_age": 3600})

    exchange = cache.get(method=method)
    exchange.assert_cache_miss()
    assert cache.entries == [entry]  # kept until the response is known

    exchange.responds(status)
    exchange.assert_not_stored().assert_invalidated(entry)

    cache.get().assert_cache_miss()


@pytest.mark.parametrize("status", [400, 404, 500, 503])
def test_unsafe_request_keeps_entries_on_error_response(cache: CacheScenario, status: int) -> None:
    """RFC 9111 §4.4 only invalidates on a non-error status code."""
    cache.seed(response={"max_age": 3600})

    cache.get(method="POST").responds(status).assert_not_stored()

    cache.get().assert_from_cache()


def test_unsafe_request_only_invalidates_its_own_url(cache: CacheScenario) -> None:
    """A custom key can hold entries of other URLs, and §4.4 is about the target URI."""
    other_url = "https://example.com/other"
    cache.seed(response={"max_age": 3600})
    cache.seed(request={"url": other_url}, response={"max_age": 3600})

    cache.get(method="POST").responds(200)

    cache.get().assert_cache_miss()
    cache.get(other_url).assert_from_cache()


def test_unsafe_request_with_range_header_still_invalidates(cache: CacheScenario) -> None:
    """The Range shortcut only applies to reading from the cache."""
    entry = cache.seed(response={"max_age": 3600})

    cache.get(method="PUT", headers={"range": "bytes=0-1"}).responds(200).assert_invalidated(entry)


def test_invalidating_response_can_also_be_stored(cache: CacheScenario) -> None:
    """With an unsafe method in `supported_methods`, the old entry goes and the new one stays."""
    cache.options = CacheOptions(supported_methods=["GET", "HEAD", "POST"])
    entry = cache.seed(response={"max_age": 3600})

    exchange = cache.get(method="POST").responds(200, max_age=3600)

    exchange.assert_stored().assert_invalidated(entry)
    assert [stored.request.method for stored in cache.entries] == ["POST"]


@pytest.mark.parametrize("with_date", [True, False])
def test_received_age_counts_toward_staleness(cache: CacheScenario, with_date: bool) -> None:
    """
    RFC 9111 §4.2.3: current_age = corrected_initial_age + resident_time, and
    the initial age includes the received Age. A response that arrives 598
    seconds old with max-age=600 has 2 seconds of freshness left, whether its
    Date is the time it was sent or is missing.
    """
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=600, headers={"age": "598"}, with_date=with_date).assert_stored()
        assert cache.entry_for().response.headers["date"] == "Sat, 01 Aug 2026 11:50:02 GMT"
        cache.get().assert_age(598, 599)

        traveller.shift(1)
        cache.get().assert_age(599, 600)

        traveller.shift(2)
        cache.get().assert_needs_revalidation()


@pytest.mark.parametrize("age", ["60", "not-a-number", "-5", ""])
def test_received_age_does_not_move_an_older_date(cache: CacheScenario, age: str) -> None:
    """
    A Date that already accounts for the received Age is kept, as is the Date
    of a response whose Age is invalid (RFC 9111 §5.1: "a cache SHOULD ignore
    the field").
    """
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False):
        cache.get().responds(200, max_age=7200, age_seconds=3600, headers={"age": age}).assert_stored()
        assert cache.entry_for().response.headers["date"] == "Sat, 01 Aug 2026 11:00:00 GMT"
        cache.get().assert_age(3600, 3601)


def test_first_member_of_a_list_based_age_is_used(cache: CacheScenario) -> None:
    """RFC 9111 §5.1: "a cache encountering a message with a list-based Age field value SHOULD use the first member"."""
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False):
        cache.get().responds(200, max_age=600, headers={"age": "30, 500"}).assert_stored()
        cache.get().assert_age(30, 31)


def test_received_age_on_a_304_counts_toward_staleness(cache: CacheScenario) -> None:
    """A 304 that comes from an upstream cache carries an Age too, and the freshened response starts from it."""
    with time_machine.travel("2026-08-01 12:00 +0000", tick=False) as traveller:
        cache.get().responds(200, max_age=60, etag='"v1"').assert_stored()
        traveller.shift(100)

        exchange = cache.get()
        exchange.assert_needs_revalidation(if_none_match='"v1"')
        exchange.responds(304, max_age=60, etag='"v1"', headers={"age": "58"}).assert_from_cache()
        cache.get().assert_age(58, 59)

        traveller.shift(3)
        cache.get().assert_needs_revalidation()
