"""U.S. card payment market trends, 2015-2024, from the Federal Reserve Payments Study (FRPS).

Source: Federal Reserve Board, "National Payment Volumes, Detailed Data, NPIPS (CY 2015-24) - Tables"
(released Dec 2026), Tables 1, 3, 4, 5 and 8. Transcribed to data/fed/frps_cards_2015_2024.csv.
The FRPS has no 2023 estimate, so the latest 3-year window is 2021-2024.

Steps:
  1. validate the transcription: every parent row equals the sum of its child rows (within rounding),
     credit + non-prepaid debit + prepaid debit equals the general-purpose total, and CAGRs recomputed from
     the levels match the CAGRs the Fed publishes;
  2. measure the shifts that matter to a merchant or acquirer: card mix (credit vs debit), channel
     (card-not-present vs in person), authentication (contactless, PIN), ticket size, and mobile wallets;
  3. write results/market_trends.json and a long-format CSV for Tableau.
"""
import json
import math
import pathlib

import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "fed" / "frps_cards_2015_2024.csv"
OUT = ROOT / "results"
CARD_TYPES = ["CREDIT", "DEBIT_NONPREPAID", "DEBIT_PREPAID"]

# parent = sum(children), per the FRPS table hierarchy
HIERARCHY = {
    "total": ["in_person", "remote"],
    "in_person": ["chip", "nochip"],
    "chip": ["chip_contact", "chip_contactless"],
    "remote": ["remote_moto", "remote_internet", "remote_billpay_recurring", "remote_other"],
}
# chip_pin + chip_nopin = chip is a second split of the same parent
ALT_SPLITS = {"chip": ["chip_pin", "chip_nopin"], "nochip": ["nochip_pin", "nochip_nopin"]}

# CAGRs printed in FRPS Table 1 (percent): (number, value)
PUBLISHED_CAGR_GP = {
    ("total", 2015, 2018): (9.2, 8.7), ("total", 2018, 2021): (6.5, 10.3), ("total", 2021, 2024): (6.7, 7.4),
    ("in_person", 2021, 2024): (5.5, 5.4), ("remote", 2021, 2024): (8.6, 9.0),
    ("chip_contactless", 2021, 2024): (67.0, 77.3), ("remote_billpay_recurring", 2021, 2024): (9.1, 13.0),
}


def load(path=SRC):
    df = pd.read_csv(path, dtype=str)
    for col in ("number_bn", "value_tn_usd"):
        raw = df[col]
        df[col + "_suppressed"] = raw.str.startswith("<")      # Fed prints "<0.1" below its display threshold
        df[col] = pd.to_numeric(raw.where(~raw.isin(["ND"]) & ~raw.str.startswith("<")), errors="coerce")
    df["year"] = df["year"].astype(int)
    return df


def _wide(df, segment, measure):
    d = df[df.segment == segment].pivot(index="series", columns="year", values=measure)
    sup = df[df.segment == segment].pivot(index="series", columns="year", values=measure + "_suppressed")
    return d, sup


def validate(df):
    checks, fails = 0, []
    for seg in ["GP_TOTAL"] + CARD_TYPES:
        for measure, step in (("number_bn", 0.1), ("value_tn_usd", 0.01)):
            w, sup = _wide(df, seg, measure)
            for parent, kids in list(HIERARCHY.items()) + list(ALT_SPLITS.items()):
                for y in w.columns:
                    vals = [w.at[k, y] for k in kids]
                    if pd.isna(w.at[parent, y]) or any(pd.isna(v) for v in vals) or sup.loc[kids, y].any():
                        continue
                    tol = step * (len(kids) + 1) / 2 + 1e-9          # each printed figure is rounded to `step`
                    checks += 1
                    if abs(sum(vals) - w.at[parent, y]) > tol:
                        fails.append((seg, measure, parent, int(y), round(sum(vals), 3), w.at[parent, y]))
    # cross-table: credit + debit (non-prepaid + prepaid) = general-purpose total
    for measure, step in (("number_bn", 0.1), ("value_tn_usd", 0.01)):
        tot = df[(df.segment == "GP_TOTAL") & (df.series == "total")].set_index("year")[measure]
        parts = df[df.segment.isin(CARD_TYPES) & (df.series == "total")].groupby("year")[measure].sum()
        for y in tot.index:
            checks += 1
            if abs(parts[y] - tot[y]) > step * 2 + 1e-9:
                fails.append(("CROSS", measure, "total", int(y), round(parts[y], 3), tot[y]))
    # recomputed CAGR vs the Fed's published CAGR (levels are rounded, so allow 0.6 pp)
    cagr_diffs = []
    for (series, y0, y1), (pub_n, pub_v) in PUBLISHED_CAGR_GP.items():
        for measure, pub in (("number_bn", pub_n), ("value_tn_usd", pub_v)):
            mine = cagr(df, "GP_TOTAL", series, measure, y0, y1)
            checks += 1
            cagr_diffs.append(abs(mine - pub))
            if abs(mine - pub) > 0.6:
                fails.append(("CAGR", measure, series, f"{y0}-{y1}", mine, pub))
    return {"checks": checks, "failures": fails, "pass": not fails,
            "max_cagr_gap_pp": round(max(cagr_diffs), 2)}


def level(df, seg, series, measure, year):
    s = df[(df.segment == seg) & (df.series == series) & (df.year == year)][measure]
    return float(s.iloc[0])


def cagr(df, seg, series, measure, y0, y1):
    a, b = level(df, seg, series, measure, y0), level(df, seg, series, measure, y1)
    return round((math.pow(b / a, 1 / (y1 - y0)) - 1) * 100, 1)


def share(df, seg, num, den, measure, year):
    r = level(df, seg, num, measure, year) / level(df, seg, den, measure, year) * 100
    return None if math.isnan(r) else round(r, 1)   # None where the Fed suppressed a figure ("<0.1")


def trends(df):
    n, v = "number_bn", "value_tn_usd"
    out = {}
    # 1. card mix: credit is outgrowing debit
    out["card_mix"] = {
        ct: {"cagr_2018_21_number": cagr(df, ct, "total", n, 2018, 2021),
             "cagr_2021_24_number": cagr(df, ct, "total", n, 2021, 2024),
             "cagr_2021_24_value": cagr(df, ct, "total", v, 2021, 2024),
             "avg_ticket_2021_usd": round(level(df, ct, "total", v, 2021) / level(df, ct, "total", n, 2021) * 1000, 2),
             "avg_ticket_2024_usd": round(level(df, ct, "total", v, 2024) / level(df, ct, "total", n, 2024) * 1000, 2)}
        for ct in CARD_TYPES}
    gp = lambda s, m, y: level(df, "GP_TOTAL", s, m, y)
    out["credit_share_of_gp"] = {str(y): {"number_pct": round(level(df, "CREDIT", "total", n, y) / gp("total", n, y) * 100, 1),
                                          "value_pct": round(level(df, "CREDIT", "total", v, y) / gp("total", v, y) * 100, 1)}
                                 for y in (2015, 2018, 2021, 2024)}
    # 2. channel: card-not-present keeps gaining share; recurring/bill-pay is the fastest-growing CNP use
    out["remote_share_of_gp"] = {str(y): {"number_pct": share(df, "GP_TOTAL", "remote", "total", n, y),
                                          "value_pct": share(df, "GP_TOTAL", "remote", "total", v, y)}
                                 for y in (2015, 2018, 2021, 2022, 2024)}
    out["remote_subchannel_cagr_2021_24_number"] = {
        s: cagr(df, "GP_TOTAL", s, n, 2021, 2024)
        for s in ["remote_internet", "remote_billpay_recurring", "remote_moto", "remote_other"]}
    out["in_person_vs_remote_cagr_2021_24_number"] = {"in_person": cagr(df, "GP_TOTAL", "in_person", n, 2021, 2024),
                                                      "remote": cagr(df, "GP_TOTAL", "remote", n, 2021, 2024)}
    out["covid_2019_20_change_pct_number"] = {
        s: round((gp(s, n, 2020) / gp(s, n, 2019) - 1) * 100, 1) for s in ("in_person", "remote")}
    # 3. authentication: contactless takes over chip, PIN declines
    out["in_person_chip_share_pct"] = {str(y): share(df, "GP_TOTAL", "chip", "in_person", n, y) for y in (2018, 2021, 2022, 2024)}
    out["contactless_share_of_chip_pct"] = {
        ct: {str(y): share(df, ct, "chip_contactless", "chip", n, y) for y in (2018, 2021, 2022, 2024)}
        for ct in ["GP_TOTAL"] + CARD_TYPES}
    pin = {}
    for y in (2018, 2020, 2022, 2024):
        p = level(df, "DEBIT_NONPREPAID", "chip_pin", n, y) + level(df, "DEBIT_NONPREPAID", "nochip_pin", n, y)
        pin[str(y)] = round(p / level(df, "DEBIT_NONPREPAID", "in_person", n, y) * 100, 1)
    out["nonprepaid_debit_in_person_pin_share_pct"] = pin
    out["gp_chip_pin_share_of_chip_pct"] = {str(y): share(df, "GP_TOTAL", "chip_pin", "chip", n, y) for y in (2018, 2020, 2022, 2024)}
    # 4. mobile wallets: NFC in-person wallet payments, relative to all in-person GP card payments
    mw = lambda s, y: level(df, "MOBILE_WALLET", s, n, y)
    out["mobile_wallet"] = {
        "in_person_nfc_bn": {str(y): mw("purchase_in_person_nfc", y) for y in (2020, 2021, 2022, 2024)},
        "in_person_nfc_cagr_2021_24": cagr(df, "MOBILE_WALLET", "purchase_in_person_nfc", n, 2021, 2024),
        "in_person_wallet_vs_gp_in_person_pct_2024": round(mw("purchase_in_person", 2024) / gp("in_person", n, 2024) * 100, 1),
        "note": "wallet payments mostly ride on GP cards, so this is an overlap ratio, not an additive share",
    }
    return out


def long_csv(df):
    d = df[["segment", "series", "year", "number_bn", "value_tn_usd"]].copy()
    d["avg_ticket_usd"] = (d.value_tn_usd / d.number_bn * 1000).round(2)
    return d


def main():
    df = load()
    val = validate(df)
    if not val["pass"]:
        raise SystemExit(f"transcription check failed: {val['failures']}")
    res = {"source": "Federal Reserve Payments Study, NPIPS detailed data CY2015-24 (Tables 1, 3, 4, 5, 8)",
           "validation": val, **trends(df)}
    OUT.mkdir(exist_ok=True)
    (OUT / "market_trends.json").write_text(json.dumps(res, indent=2))
    long_csv(df).to_csv(OUT / "market_trends_long.csv", index=False)
    return res


if __name__ == "__main__":
    print(json.dumps(main(), indent=2))
