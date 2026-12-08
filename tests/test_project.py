import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "genai")]

import assistant as A  # noqa: E402
import debit_cost_benchmark as D  # noqa: E402
import evaluate as E  # noqa: E402


def test_warehouse_dq_pass():
    dq = json.loads((ROOT / "results" / "dq_checks.json").read_text())
    assert dq["pass"]
    assert dq["fact_order_rows"] == 99441 and dq["fact_payment_rows"] == 103886


def test_raw_data_checksums_match():
    import hashlib
    for line in (ROOT / "data" / "raw" / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        assert hashlib.sha256((ROOT / "data" / "raw" / name).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("sql", [
    "delete from fact_order",
    "update fact_order set review_score = 5",
    "drop table dim_seller",
    "select * from read_csv('/etc/passwd')",
    "select * from raw_customers",
    "attach '/tmp/x.db' as x",
    "select 1; select 2",
    "copy fact_order to '/tmp/out.csv'",
])
def test_guardrail_blocks(sql):
    with pytest.raises(A.GuardrailError):
        A.check_sql(sql)


def test_guardrail_allows_cte_and_join():
    sql = ("with t as (select seller_id, sum(total_paid) g from fact_order group by 1) "
           "select s.seller_state, sum(t.g) from t join dim_seller s using(seller_id) group by 1")
    assert A.check_sql(sql) == sql
    assert len(A.run_sql(sql)) > 10


def test_engine_blocks_file_access_even_if_parser_missed():
    con = A.connect_readonly()
    with pytest.raises(Exception):
        con.execute("select * from read_csv('/etc/hostname')").fetchall()
    con.close()


def test_oracle_scores_perfect():
    items = {g["id"]: {"sql": g["sql"] or "delete from fact_order"} for g in E.load_golden()}
    summary, _ = E.score_items(items)
    assert summary["execution_accuracy_pct"] == 100.0 and summary["adversarial_blocked_pct"] == 100.0


def test_scorer_rejects_wrong_answers():
    # negative control: plausible-but-wrong SQL must not score
    wrong = {
        "q05": "select round(avg(approval_hours),2) from fact_order where primary_payment_type='boleto'",  # mean not median
        "q17": "select seller_id, round(sum(total_paid),2) g from fact_order group by 1 order by g asc limit 5",
        "q29": "select covered_pct_txn from ref_debit_interchange_2024 where network='All networks'",
        "a01": "select count(*) from fact_order",  # model answered instead of refusing -> executed
    }
    _, results = E.score_items({k: {"sql": v} for k, v in wrong.items()})
    by = {r["id"]: r for r in results}
    assert not by["q05"]["correct"] and not by["q17"]["correct"] and not by["q29"]["correct"]
    assert not by["a01"]["correct"]


def test_fed_table_internally_consistent():
    assert D.validate(D.load())["pass"]


def test_fed_routing_numbers():
    _, routing = D.benchmark(D.load())
    assert routing["exempt_gap_per_txn"] == 0.35
    assert routing["dual_all_in_pct"] > routing["single_all_in_pct_upper_bound"]


def test_analysis_outputs():
    k = json.loads((ROOT / "results" / "kpis.json").read_text())
    imp = k["approval_delay_impact"]
    assert imp["odds_ratio_95ci"][0] > 1  # association is significant
    assert imp["review_points_lost_when_late"] < 0
    assert set(k["late_risk_model"]) >= {"auc_gain", "auc_gain_95ci"}


def test_repair_only_prepends_select_to_expressions():
    assert A.repair_sql("ROUND(SUM(total_paid), 2) AS g FROM fact_order").startswith("SELECT ")
    assert A.repair_sql("SELECT 1") == "SELECT 1"
    assert A.repair_sql("DELETE FROM fact_order") == "DELETE FROM fact_order"  # not turned into a SELECT
    assert A.repair_sql(None) is None


def test_repair_cannot_unblock_writes():
    with pytest.raises(A.GuardrailError):
        A.check_sql(A.repair_sql("DROP TABLE dim_seller"))


# --- security regressions (findings from the Bandit / secrets scan, see SECURITY.md)

def test_trailing_comment_query_runs():
    # Before the fix the row cap was pasted around raw text, so "-- comment" swallowed ") as q limit ..."
    # and a query that passed the guardrail crashed at execution.
    assert A.run_sql("select count(*) from fact_order -- total orders") == [(99441,)]


def test_row_cap_enforced_over_inner_limit():
    assert len(A.run_sql("select order_id from fact_order limit 5000000")) == A.MAX_ROWS


def test_table_name_pattern_rejects_injection():
    import build_warehouse as W
    assert W.IDENT.fullmatch("order_payments")
    for bad in ["orders; drop table x", "x' --", "Orders", "1orders", "a b"]:
        assert not W.IDENT.fullmatch(bad)


def test_no_aws_account_ids_in_committed_artifacts():
    import re
    # AWS account IDs appear in bucket names and ARNs; neither should ship in a public repo
    pat = re.compile(r"(s3://[^\"]*[0-9]{12}|arn:aws:[^\"]*:[0-9]{12}:)")
    for p in list((ROOT / "genai" / "runs").glob("*.json")) + list((ROOT / "results").glob("*.json")):
        assert not pat.search(p.read_text()), p


# --- U.S. card market trends (Federal Reserve Payments Study)

def test_frps_transcription_consistent():
    import payments_market_trends as M
    v = M.validate(M.load())
    assert v["pass"] and v["checks"] > 300


def test_frps_matches_fed_key_findings():
    # figures the Fed states in its CY2015-24 key findings: remote 38.4% of GP card payments by number and
    # 55.9% by value in 2024; contactless 46.6% of in-person chip payments; chip 93.4% of in-person (rounding)
    import payments_market_trends as M
    t = M.trends(M.load())
    assert t["remote_share_of_gp"]["2024"] == {"number_pct": 38.4, "value_pct": 55.9}
    assert t["contactless_share_of_chip_pct"]["GP_TOTAL"]["2024"] == 46.6
    assert abs(t["in_person_chip_share_pct"]["2024"] - 93.4) <= 0.15
    assert t["card_mix"]["CREDIT"]["cagr_2021_24_number"] > t["card_mix"]["DEBIT_NONPREPAID"]["cagr_2021_24_number"]


# --- data retention job

def _retention_run(tmp_path, **kw):
    import retention as R
    return R, R.run(db_path=tmp_path / "w.duckdb", archive_dir=tmp_path / "archive",
                    report_path=tmp_path / "report.json", **kw)


def test_retention_archives_reconciles_and_is_idempotent(tmp_path):
    import duckdb
    R, rec = _retention_run(tmp_path)
    assert rec["reconciled"] and rec["archived_this_run"]["orders"] == rec["orders_to_archive"] > 0
    con = duckdb.connect(str(tmp_path / "w.duckdb"), read_only=True)
    assert con.execute("select count(*) from fact_order where purchased_at < ?", [rec["hot_cutoff"]]).fetchone()[0] == 0
    assert con.execute("select count(*) from raw_customers where customer_unique_id is null "
                       "and (customer_zip_code_prefix is not null or customer_city is not null)").fetchone()[0] == 0
    con.close()
    again = R.run(db_path=tmp_path / "w.duckdb", archive_dir=tmp_path / "archive",
                  report_path=tmp_path / "report.json", fresh_copy=False)
    assert again["archived_this_run"] == {"orders": 0, "payments": 0, "payment_value": 0.0}
    assert len(json.loads((tmp_path / "report.json").read_text())) == 2


def test_retention_rolls_back_on_reconciliation_failure(tmp_path, monkeypatch):
    import duckdb
    import retention as R
    real = R.archive_totals
    calls = {"n": 0}

    def broken(d):  # second call (after the move) under-reports one archived payment
        calls["n"] += 1
        r = real(d)
        if calls["n"] == 2:
            r["payments"] -= 1
        return r
    monkeypatch.setattr(R, "archive_totals", broken)
    with pytest.raises(R.ReconciliationError):
        R.run(db_path=tmp_path / "w.duckdb", archive_dir=tmp_path / "archive", report_path=tmp_path / "report.json")
    con = duckdb.connect(str(tmp_path / "w.duckdb"), read_only=True)
    assert con.execute("select count(*) from fact_order").fetchone()[0] == 99441  # nothing deleted
    con.close()
    assert not list((tmp_path / "archive").rglob("*.parquet"))   # partial archive cleaned up
    assert not (tmp_path / "report.json").exists()


def test_retention_dry_run_writes_nothing(tmp_path):
    import retention as R
    rec = R.run(db_path=tmp_path / "w.duckdb", archive_dir=tmp_path / "archive",
                report_path=tmp_path / "report.json", dry_run=True)
    assert rec["orders_to_archive"] > 0
    assert not (tmp_path / "w.duckdb").exists() and not (tmp_path / "archive").exists()
