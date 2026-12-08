"""CSV-only V3 cycle tests; no calendar approximations or new fill thresholds."""

from copy import deepcopy

import pytest

from trading_system.research.plan_e_review_cycles import check_cycles

SESSIONS = [
    "2027-02-25",
    "2027-02-26",
    "2027-03-01",
    "2027-03-02",
    "2027-03-03",
    "2027-05-28",
    "2027-05-31",
    "2027-06-01",
    "2027-06-02",
]
AS_OF = "2027-06-02"
PAIRS = [("2027-02-26", "2027-03-01"), ("2027-05-31", "2027-06-01")]


def data(action="NEW_BUY", status="FILLED", filled="100", requested="100", *, sealed=True):
    gate, orders, v3, account = [], [], [], []
    for judge, execute in PAIRS:
        record = dict(trade_date=execute, v_rebalance_day="True", observation_status="PREOPEN")
        if sealed:
            record.update(v_quarter_sealed="True", v_audit_row_count="1")
        gate.append(record)
        account.extend(
            dict(trade_date=day, valuation_status="CONFIRMED") for day in (judge, execute)
        )
        side = "SELL" if action in {"DROP_SELL", "HEADWIND_SELL"} else "BUY"
        v3.append(
            dict(
                judge_date=judge,
                exec_date=execute,
                code="7203",
                action=action,
                disclosure_cutoff_ok="True",
                pbr="1",
                expected_div_yield="0.05",
                exec_qty=filled if action not in {"KEEP", "SKIPPED_UNIT"} else "0",
                actual_exec_date=execute if filled != "0" else "",
            )
        )
        if action not in {"KEEP", "SKIPPED_UNIT"}:
            orders.append(
                dict(
                    trade_date=execute,
                    order_id=f"{execute}-V-{side}-7203-OPEN",
                    strategy="V",
                    side=side,
                    code="7203",
                    session_type="OPEN",
                    order_qty=requested,
                    filled_qty=filled,
                    fill_status=status,
                    valuation_status="CONFIRMED",
                )
            )
    return gate, orders, v3, account


def run(rows, sessions=SESSIONS, as_of=AS_OF):
    return check_cycles(*rows, sessions, as_of)


def first_reason(result):
    return "|".join(result["cycles"][0]["reasons"])


def test_two_calendar_fixed_cycles_complete_without_mutating_inputs():
    rows = data()
    before = deepcopy(rows)
    result = run(rows)
    assert result["passed"] and result["completed"] == result["required"] == 2
    assert [(c["judge_date"], c["exec_date"]) for c in result["cycles"]] == PAIRS
    assert rows == before


def test_as_of_before_first_execution_does_not_count_future_csv_rows():
    result = run(data(), SESSIONS[:2], "2027-02-28")
    assert result["completed"] == 0 and not result["passed"]


@pytest.mark.parametrize(
    "status,filled",
    [("MISSED_LIMIT", "0"), ("MISSED_LIQUIDITY", "0"), ("SKIPPED_CASH", "0"), ("PARTIAL", "40")],
)
def test_confirmed_legal_buy_nonfills_resolve_without_new_full_fill_threshold(status, filled):
    result = run(data(status=status, filled=filled))
    assert result["completed"] == 2
    assert result["cycles"][0]["legal_nonfills"][0]["outcome"] == status


@pytest.mark.parametrize("action", ["KEEP", "SKIPPED_UNIT"])
def test_keep_and_skipped_unit_are_confirmed_without_inventing_orders(action):
    result = run(data(action=action))
    assert result["completed"] == 2
    assert result["cycles"][0]["actions"][0]["audit_exec_qty"] == 0


def test_empty_cycle_only_counts_with_sealed_zero_evidence():
    gate, orders, _, account = data()
    for row in gate:
        row["v_audit_row_count"] = "0"
    result = run((gate, [], [], account))
    assert result["completed"] == 2
    legacy = data(sealed=False)
    assert run((legacy[0], [], [], legacy[3]))["completed"] == 0


def test_empty_cycle_with_pending_or_missing_account_does_not_count():
    gate, _, _, account = data()
    for row in gate:
        row["v_audit_row_count"] = "0"
    account[1]["valuation_status"] = "PENDING_REVIEW"
    result = run((gate, [], [], account))
    assert result["completed"] == 1 and "account_not_confirmed" in first_reason(result)


@pytest.mark.parametrize("value", ["False", "0", "", "unknown"])
def test_seal_false_or_unknown_cannot_be_truthy_csv_string(value):
    rows = data()
    rows[0][0]["v_quarter_sealed"] = value
    assert run(rows)["completed"] == 1


def test_sealed_count_mismatch_or_unknown_never_counts():
    rows = data()
    rows[0][0]["v_audit_row_count"] = "2"
    assert "sealed_v_audit_row_count_mismatch" in first_reason(run(rows))
    rows[0][0]["v_audit_row_count"] = ""
    assert "sealed_v_audit_row_count_unknown" in first_reason(run(rows))


def test_nonempty_legacy_cannot_prove_prior_seal_or_complete_expected_audit_count():
    rows = data(sealed=False)
    result = run(rows)
    assert result["completed"] == 0
    assert "legacy_csv_cannot_prove" in first_reason(result)


def test_same_quarter_extra_judge_or_duplicate_code_does_not_inflate_count():
    rows = data()
    repeated = dict(rows[2][0], judge_date="2027-02-25")
    rows[2].append(repeated)
    result = run(rows)
    assert result["completed"] == 1
    assert "unexpected_judge_dates" in first_reason(result)
    rows = data()
    rows[2].append(dict(rows[2][0]))
    rows[0][0]["v_audit_row_count"] = "2"
    assert "duplicate_v_decision_code" in first_reason(run(rows))


def test_expected_exchange_dates_and_rebalance_flag_are_required():
    rows = data()
    rows[2][0]["exec_date"] = "2027-03-02"
    assert "scheduled_exec_date_mismatch" in first_reason(run(rows))
    rows = data()
    rows[0][0]["v_rebalance_day"] = "False"
    assert "scheduled_gate_not_rebalance" in first_reason(run(rows))


def test_disclosure_false_or_unknown_on_new_buy_is_not_accepted():
    rows = data()
    rows[2][0]["disclosure_cutoff_ok"] = "False"
    assert "disclosure_cutoff_not_confirmed" in first_reason(run(rows))
    rows[2][0]["disclosure_cutoff_ok"] = ""
    assert run(rows)["completed"] == 1


def test_headwind_sell_can_have_explicitly_nonapplicable_financial_cutoff():
    rows = data(action="HEADWIND_SELL")
    for row in rows[2]:
        row.update(disclosure_cutoff_ok="", pbr="", expected_div_yield="")
    assert run(rows)["completed"] == 2
    rows[2][0]["disclosure_cutoff_ok"] = "False"
    assert run(rows)["completed"] == 1


def test_unknown_audit_quantity_does_not_become_zero():
    rows = data(action="KEEP")
    rows[2][0]["exec_qty"] = ""
    assert "v_action_unconfirmed" in first_reason(run(rows))


def test_d_and_v_same_code_keep_distinct_one_way_orders():
    rows = data()
    rows[1].append(dict(rows[1][0], strategy="D", order_id="same-code-D-order"))
    assert run(rows)["completed"] == 2
    rows[1][-1]["order_id"] = rows[1][0]["order_id"]
    assert "one_way_order_id_not_unique" in first_reason(run(rows))


def test_d_trade_cannot_substitute_for_missing_v_buy():
    rows = data()
    rows[1][0]["strategy"] = "D"
    assert "new_buy_attempt_missing" in first_reason(run(rows))


def test_pending_order_or_inconsistent_filled_quantity_never_counts():
    rows = data()
    rows[1][0]["valuation_status"] = "PENDING_REVIEW"
    assert "order_not_confirmed" in first_reason(run(rows))
    rows = data()
    rows[1][0]["filled_qty"] = "50"
    assert "order_status_quantity_conflict" in first_reason(run(rows))
    assert "buy_audit_quantity_mismatch" in first_reason(run(rows))


def test_deferred_sell_needs_every_session_attempt_remaining_chain_and_final_close():
    rows = data(action="DROP_SELL")
    first = rows[1][0]
    first.update(fill_status="DEFERRED_STOP_LOW", filled_qty="0")
    rows[1].extend(
        [
            dict(
                first,
                trade_date="2027-03-02",
                order_id="deferred-2",
                fill_status="PARTIAL",
                filled_qty="40",
            ),
            dict(
                first,
                trade_date="2027-03-03",
                order_id="deferred-3",
                fill_status="FILLED",
                order_qty="60",
                filled_qty="60",
            ),
        ]
    )
    rows[2][0].update(actual_exec_date="2027-03-03", exec_qty="60")
    rows[3].extend(
        dict(trade_date=d, valuation_status="CONFIRMED") for d in ("2027-03-02", "2027-03-03")
    )
    result = run(rows)
    assert result["completed"] == 2
    assert result["cycles"][0]["resolution_date"] == "2027-03-03"
    rows[1][-1]["order_qty"] = "100"
    assert "remaining_quantity_mismatch" in first_reason(run(rows))


def test_sell_still_deferred_or_partial_is_unresolved_not_a_fill_rate_failure():
    rows = data(action="DROP_SELL", status="PARTIAL", filled="40")
    assert "sell_obligation_still_open" in first_reason(run(rows))
    rows = data(action="DROP_SELL", status="DEFERRED_STOP_LOW", filled="0")
    assert "sell_resolution_date_missing" in first_reason(run(rows))


def test_missing_deferred_day_cannot_be_skipped_by_latest_filled_row():
    rows = data(action="DROP_SELL")
    rows[1][0].update(fill_status="DEFERRED_STOP_LOW", filled_qty="0")
    rows[1].append(
        dict(
            rows[1][0],
            trade_date="2027-03-03",
            order_id="late",
            fill_status="FILLED",
            filled_qty="100",
        )
    )
    rows[2][0].update(actual_exec_date="2027-03-03")
    rows[3].extend(
        dict(trade_date=d, valuation_status="CONFIRMED") for d in ("2027-03-02", "2027-03-03")
    )
    assert "deferred_sell_attempt_missing:2027-03-02" in first_reason(run(rows))


def test_duplicate_gate_or_account_is_ambiguous():
    rows = data()
    rows[0].append(dict(rows[0][0]))
    assert "gate_duplicate" in first_reason(run(rows))
    rows = data()
    rows[3].append(dict(rows[3][0]))
    assert "account_duplicate" in first_reason(run(rows))


def test_sessions_are_supplied_unique_and_bounded_not_inferred_from_weekdays():
    result = run(data(), SESSIONS + [SESSIONS[-1]])
    assert result["completed"] == 0
    result = run(data(), SESSIONS + ["2027-06-03"])
    assert result["completed"] == 0


def test_keep_cannot_hide_a_v_order_and_extra_v_order_is_unmatched():
    rows = data(action="KEEP")
    rows[1].append(data()[1][0])
    assert "unexpected_trade_for_nontrading_v_action" in first_reason(run(rows))
    rows = data()
    rows[1].append(dict(rows[1][0], code="6758", order_id="unmatched"))
    assert "unmatched_v_order_on_rebalance" in first_reason(run(rows))


def test_legacy_projection_can_be_reproved_by_sealed_count_columns():
    rows = data(sealed=False)
    assert run(rows)["completed"] == 0
    for gate in rows[0]:
        gate.update(v_quarter_sealed="True", v_audit_row_count="1")
    assert run(rows)["completed"] == 2


def test_unconfirmed_sell_resolution_account_is_not_completed():
    rows = data(action="DROP_SELL")
    rows[3][1]["valuation_status"] = "PENDING_REVIEW"
    assert run(rows)["completed"] == 1


def test_sale_without_applicable_financial_fields_rejects_unknown_cutoff_if_fields_present():
    rows = data(action="DROP_SELL")
    rows[2][0]["disclosure_cutoff_ok"] = ""
    assert "sell_disclosure_cutoff_unconfirmed" in first_reason(run(rows))


def test_audit_cannot_assign_sell_to_a_future_or_non_session_day():
    rows = data(action="DROP_SELL")
    rows[2][0]["actual_exec_date"] = "2027-06-03"
    assert "outside_observed_sessions" in first_reason(run(rows))
    rows[2][0]["actual_exec_date"] = "2027-02-28"
    assert "outside_observed_sessions" in first_reason(run(rows))


def test_malformed_quantities_and_invalid_session_remain_unconfirmed():
    rows = data()
    rows[1][0]["filled_qty"] = "NaN"
    assert run(rows)["completed"] == 1
    rows = data()
    rows[1][0]["session_type"] = "AFTER_HOURS"
    assert run(rows)["completed"] == 1


def test_future_quarters_are_not_due_before_missing_calendar_checks():
    result = run(data(), ["2026-12-09"], "2026-12-09")
    assert all(c["reasons"] == ["quarter_not_due"] for c in result["cycles"])
    result = run(data(), [d for d in SESSIONS if not d.startswith("2027-02")])
    assert "judge_calendar_session_missing" in first_reason(result)


def test_nonempty_unknown_sell_cutoff_is_not_treated_as_explicit_not_applicable():
    rows = data(action="HEADWIND_SELL")
    rows[2][0].update(disclosure_cutoff_ok="PENDING", pbr="", expected_div_yield="")
    assert "sell_disclosure_cutoff_unconfirmed" in first_reason(run(rows))


def test_multiple_actual_v_buys_cannot_be_hidden_in_one_decision_quantity():
    rows = data()
    rows[1].append(dict(rows[1][0], order_id="duplicate-target-extra-buy"))
    rows[2][0]["exec_qty"] = "200"
    assert "multiple_new_buy_attempts" in first_reason(run(rows))


@pytest.mark.parametrize("skip", ["ONE_PRICE_LIMIT_UP", "CORPORATE_EXCLUSION"])
def test_evidenced_new_buy_not_submitted_resolves_without_fabricating_order(skip):
    rows = data(filled="0", status="MISSED_LIMIT")
    rows[1].clear()
    for row in rows[2]:
        row["execution_skip_reason"] = skip
    result = run(rows)
    assert result["completed"] == 2
    assert result["cycles"][0]["legal_nonfills"] == [
        dict(code="7203", outcome=skip, treatment="confirmed_evidenced_new_buy_not_submitted")
    ]


@pytest.mark.parametrize("skip", ["", "UNKNOWN", "LIMIT_UP", "one_price_limit_up"])
def test_unsubmitted_new_buy_without_supported_evidence_stays_unprocessed(skip):
    rows = data(filled="0", status="MISSED_LIMIT")
    rows[1].clear()
    for row in rows[2]:
        row["execution_skip_reason"] = skip
    assert run(rows)["completed"] == 0


@pytest.mark.parametrize("inconsistency", ["order", "quantity", "actual_date"])
def test_execution_skip_evidence_cannot_coexist_with_order_or_execution(inconsistency):
    rows = data(filled="0", status="MISSED_LIMIT")
    if inconsistency != "order":
        rows[1].clear()
    for row in rows[2]:
        row["execution_skip_reason"] = "ONE_PRICE_LIMIT_UP"
        if inconsistency == "quantity":
            row["exec_qty"] = "100"
        elif inconsistency == "actual_date":
            row["actual_exec_date"] = row["exec_date"]
    result = run(rows)
    assert result["completed"] == 0
    assert "skip_conflicts_with_execution" in first_reason(result)


@pytest.mark.parametrize("action", ["KEEP", "SKIPPED_UNIT", "DROP_SELL", "HEADWIND_SELL"])
def test_execution_skip_reason_is_not_a_substitute_for_other_actions(action):
    rows = data(action=action)
    rows[2][0]["execution_skip_reason"] = "CORPORATE_EXCLUSION"
    assert run(rows)["completed"] == 1
    assert "execution_skip_reason_on_non_new_buy" in first_reason(run(rows))


def test_evidenced_skip_still_requires_prior_seal_and_cutoff():
    rows = data(filled="0", status="MISSED_LIMIT")
    rows[1].clear()
    for row in rows[2]:
        row["execution_skip_reason"] = "CORPORATE_EXCLUSION"
    rows[2][0]["disclosure_cutoff_ok"] = "False"
    assert run(rows)["completed"] == 1
    rows[0][1]["v_quarter_sealed"] = "False"
    assert run(rows)["completed"] == 0
