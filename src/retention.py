"""Data retention job for the payments warehouse.

Policy lives in config/retention_policy.json:
  * hot storage: fact_order rows older than `keep_months` (and their fact_payment rows) are archived to Parquet,
    partitioned by purchase year, and then deleted from the hot DuckDB tables;
  * personal data: customers with no order in `inactive_months` have their identifying columns nulled
    (unique customer id, zip prefix, city); state is kept for aggregate reporting.

Safety:
  * runs on a copy of the warehouse (data/payments_retained.duckdb) so the published analysis keeps full history;
  * --dry-run reports what would change and writes nothing;
  * everything happens in one transaction, and the job refuses to commit unless hot + archive row counts and
    payment totals reconcile exactly with the pre-run snapshot;
  * re-running is a no-op (idempotent), and every run appends an audit record to results/retention_report.json.
"""
import argparse
import datetime as dt
import json
import pathlib
import shutil

import duckdb

ROOT = pathlib.Path(__file__).resolve().parents[1]
POLICY = ROOT / "config" / "retention_policy.json"
SRC_DB = ROOT / "data" / "payments.duckdb"
DB = ROOT / "data" / "payments_retained.duckdb"
ARCHIVE = ROOT / "data" / "archive"
REPORT = ROOT / "results" / "retention_report.json"


class ReconciliationError(RuntimeError):
    pass


def totals(con):
    return {
        "orders": con.execute("select count(*) from fact_order").fetchone()[0],
        "payments": con.execute("select count(*) from fact_payment").fetchone()[0],
        "payment_value": round(con.execute("select coalesce(sum(payment_value),0) from fact_payment").fetchone()[0], 2),
    }


def archive_totals(archive_dir):
    o, p = archive_dir / "fact_order", archive_dir / "fact_payment"
    if not o.exists():
        return {"orders": 0, "payments": 0, "payment_value": 0.0}
    c = duckdb.connect()
    r = {
        "orders": c.execute("select count(*) from read_parquet(?, hive_partitioning=true)", [f"{o}/*/*.parquet"]).fetchone()[0],
        "payments": c.execute("select count(*) from read_parquet(?, hive_partitioning=true)", [f"{p}/*/*.parquet"]).fetchone()[0],
        "payment_value": round(c.execute("select coalesce(sum(payment_value),0) from read_parquet(?, hive_partitioning=true)",
                                         [f"{p}/*/*.parquet"]).fetchone()[0], 2),
    }
    c.close()
    return r


def run(db_path=DB, archive_dir=ARCHIVE, policy_path=POLICY, dry_run=False, fresh_copy=True, report_path=REPORT):
    policy = json.loads(pathlib.Path(policy_path).read_text())
    keep_m = int(policy["hot_storage"]["fact_order"]["keep_months"])
    pd_pol = policy["personal_data"]["raw_customers"]
    inactive_m = int(pd_pol["inactive_months"])
    null_cols = pd_pol["null_columns"]
    for col in null_cols:  # column names come from the policy file: allow-list them before use
        if col not in {"customer_unique_id", "customer_zip_code_prefix", "customer_city"}:
            raise ValueError(f"column {col!r} is not an allowed personal-data column")

    if fresh_copy and not dry_run:
        shutil.copyfile(SRC_DB, db_path)
        if archive_dir.exists():
            shutil.rmtree(archive_dir)
    con = duckdb.connect(str(db_path if not dry_run else (db_path if db_path.exists() else SRC_DB)), read_only=dry_run)
    as_of = con.execute("select max(purchased_at) from fact_order").fetchone()[0]
    cutoff_hot = con.execute("select ?::timestamp - to_months(?)", [as_of, keep_m]).fetchone()[0]
    cutoff_pd = con.execute("select ?::timestamp - to_months(?)", [as_of, inactive_m]).fetchone()[0]

    expired_orders = con.execute("select count(*) from fact_order where purchased_at < ?", [cutoff_hot]).fetchone()[0]
    inactive = con.execute(
        """select count(*) from raw_customers c
           where customer_unique_id is not null
             and not exists (select 1 from raw_orders o join raw_customers c2 using (customer_id)
                             where c2.customer_unique_id = c.customer_unique_id
                               and o.order_purchase_timestamp >= ?)""", [cutoff_pd]).fetchone()[0]
    before = totals(con)
    rec = {"run_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "dry_run": dry_run,
           "as_of": str(as_of), "hot_cutoff": str(cutoff_hot), "personal_data_cutoff": str(cutoff_pd),
           "orders_to_archive": expired_orders, "customers_to_anonymize": inactive, "hot_before": before}
    if dry_run:
        con.close()
        return rec

    arch_before = archive_totals(archive_dir)
    files_before = set(archive_dir.rglob("*.parquet")) if archive_dir.exists() else set()
    con.execute("begin transaction")
    try:
        con.execute("create temp table expired as select order_id from fact_order where purchased_at < ?", [cutoff_hot])
        if expired_orders:
            for t, src in (("fact_order", "select o.*, year(o.purchased_at) as purchase_year from fact_order o "
                                          "join expired using (order_id)"),
                           ("fact_payment", "select p.*, year(o.purchased_at) as purchase_year from fact_payment p "
                                            "join expired using (order_id) join fact_order o using (order_id)")):
                out = archive_dir / t
                out.mkdir(parents=True, exist_ok=True)
                con.execute(f"copy ({src}) to '{out.as_posix()}' "  # nosec B608 (fixed table names, repo-owned path)
                            "(format parquet, partition_by (purchase_year), overwrite_or_ignore, filename_pattern 'run_{uuid}')")
            con.execute("delete from fact_payment where order_id in (select order_id from expired)")
            con.execute("delete from fact_order where order_id in (select order_id from expired)")
        sets = ", ".join(f"{c} = null" for c in null_cols)
        con.execute(
            f"""update raw_customers set {sets}
                where customer_unique_id is not null and customer_unique_id not in (
                  select c2.customer_unique_id from raw_orders o join raw_customers c2 using (customer_id)
                  where o.order_purchase_timestamp >= ? and c2.customer_unique_id is not null)""",  # nosec B608 (allow-listed columns)
            [cutoff_pd])
        after, arch_after = totals(con), archive_totals(archive_dir)
        moved = {k: round(arch_after[k] - arch_before[k], 2) for k in after}
        for k in after:
            if round(after[k] + moved[k], 2) != round(before[k], 2):
                raise ReconciliationError(f"{k}: hot {after[k]} + archived {moved[k]} != before {before[k]}")
        if moved["orders"] != expired_orders:
            raise ReconciliationError(f"archived {moved['orders']} orders, expected {expired_orders}")
        con.execute("commit")
    except Exception:
        con.execute("rollback")
        # Parquet writes are outside the DuckDB transaction: remove this run's archive files too
        for f in (set(archive_dir.rglob("*.parquet")) if archive_dir.exists() else set()) - files_before:
            f.unlink()
        raise
    finally:
        left = con.execute("select count(*) from raw_customers where customer_unique_id is null").fetchone()[0]
        con.close()
    rec.update({"hot_after": after, "archived_this_run": moved, "customers_anonymized_total": left, "reconciled": True})
    log = json.loads(report_path.read_text()) if report_path.exists() else []
    log.append(rec)
    report_path.parent.mkdir(exist_ok=True)
    report_path.write_text(json.dumps(log, indent=2))
    return rec


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if REPORT.exists() and not a.dry_run:
        REPORT.unlink()  # a full pipeline run starts the audit log fresh, since it rebuilds the copy
    first = run(dry_run=a.dry_run)
    print(json.dumps(first, indent=2, default=str))
    if not a.dry_run:
        second = run(fresh_copy=False)  # idempotency check: a second pass must change nothing
        if second["orders_to_archive"] or second["customers_to_anonymize"]:
            raise SystemExit(f"retention is not idempotent: {second}")
        print("second run (idempotency):", second["archived_this_run"])
