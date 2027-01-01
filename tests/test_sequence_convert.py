#!/usr/bin/env python3
"""`spock sequence-convert` without --sequence.

Its default, public.*, was handed to Snowflake as if it were a sequence and
always failed. Expanding it must not reach identity columns: converting one
stops replication.
"""

import re

from aspects import spock_operations
from tests.conftest import FakeExecutor
from tests.test_health_check_suites import plan_with

SEP = "\x1f"


def convert(listing="", sequence=None, **replies):
    executor = FakeExecutor(replies={
        **replies, "c.relkind = ": (True, listing)})
    plan = plan_with()
    args = [sequence] if sequence else []
    ok, output = spock_operations.sequence_convert(executor, plan,
                                                   plan.node("n1"), *args)
    calls = [re.search(r"to_snowflake\((.*)\);", c).group(1)
             for c in executor.commands
             if "convert_sequence_to_snowflake" in c]
    return ok, output, calls


def test_the_default_converts_each_sequence_by_name():
    ok, output, calls = convert(
        f"public.a_id_seq{SEP}convert\npublic.b_id_seq{SEP}convert\n")

    assert ok is True
    assert len(calls) == 2
    assert "public.a_id_seq" in calls[0] and "public.b_id_seq" in calls[1]
    assert "2 converted: public.a_id_seq, public.b_id_seq" in output


def test_identity_columns_are_named_and_left_alone():
    ok, output, calls = convert(
        f"public.a_id_seq{SEP}convert\npublic.i_id_seq{SEP}identity\n")

    assert ok is True
    assert len(calls) == 1 and "a_id_seq" in calls[0]
    assert "NOT converted" in output and "public.i_id_seq" in output


def test_a_second_run_has_nothing_to_do():
    ok, output, calls = convert(
        f"public.a_id_seq{SEP}converted\npublic.loose{SEP}unused\n")

    assert ok is True and calls == []
    assert "nothing to convert" in output and "1 already converted" in output


def test_one_failure_is_reported_and_does_not_stop_the_rest():
    ok, output, calls = convert(
        f"public.a_id_seq{SEP}convert\npublic.b_id_seq{SEP}convert\n",
        **{"to_snowflake('\"'\"'public.a_id_seq": (False, "ERROR: no")})

    assert ok is False
    assert len(calls) == 2
    assert "1 failed: public.a_id_seq" in output
    assert "1 converted: public.b_id_seq" in output


def test_sequences_that_cannot_be_read_are_a_failure():
    executor = FakeExecutor(replies={"c.relkind = ": (False, "refused")})
    plan = plan_with()

    ok, output = spock_operations.sequence_convert(executor, plan,
                                                   plan.node("n1"))

    assert ok is False and "cannot read" in output


def test_a_named_sequence_still_goes_straight_to_snowflake():
    ok, _, calls = convert(sequence="app.orders_id_seq")

    assert ok is True
    assert len(calls) == 1 and "app.orders_id_seq" in calls[0]
