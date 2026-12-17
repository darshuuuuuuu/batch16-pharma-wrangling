# ######################################################################
# #  Program     : wrangle_pharma_sales.py                             #
# #  Task        : Batch 16 - Python Task 3                            #
# #  Purpose     : Wrangle ERP orders, field adjustments and drug      #
# #                pricing into clean sales, quarantine and territory  #
# #                summary tables                                      #
# #  Author      : <YOUR NAME>                                         #
# #  Mentor      : MadhanPrasad Mathivanan                             #
# #  Date        : 17-12-2026                                          #
# #  Input       : data/incoming/*.csv, config/settings.ini            #
# #  Output      : 3 PostgreSQL tables, logs/wrangling_run.log         #
# #  Run         : python src/wrangle_pharma_sales.py                  #
# ######################################################################
#
# PSEUDOCODE
# ----------
# BEGIN
#   LOG "script started"
#   step_1: read settings.ini, connect to database, run SQL schema file
#   step_2: read the 3 CSV files as text
#   step_3: trim spaces, fix upper case, turn blanks into NULL,
#           remove duplicate orders (keep last)
#   step_4: FOR each order, apply in this order:
#               IF hcp_id is NULL            -> quarantine
#               ELSE IF vials_qty <= 0/NULL  -> quarantine
#               ELSE IF drug_code unknown    -> quarantine
#               ELSE                         -> valid
#   step_5: LEFT JOIN valid orders with pricing and adjustments
#           status = override_status, else erp_status
#           remove CANCELLED orders
#           convert dates to one format
#   step_6: rebate = override, else erp, else 0; cap at 25
#           gross, rebate amount, cold chain fee, net revenue, tier
#   step_7: group by territory and total the figures
#   step_8: in ONE transaction: empty the 3 tables, insert new rows
#   LOG "script completed"
# END

import configparser
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

BASE_DIR = Path(__file__).resolve().parents[1]
CONFIG_FILE = BASE_DIR / "config" / "settings.ini"
log = logging.getLogger("wrangle")


# ######################################################################
# #  Function : load_config                                            #
# #  Purpose  : Read database, path and business rule settings         #
# ######################################################################
def load_config():
    config = configparser.ConfigParser()
    if not config.read(CONFIG_FILE):
        raise FileNotFoundError(f"Config file not found: {CONFIG_FILE}")
    return config


# ######################################################################
# #  Function : setup_logging                                          #
# #  Purpose  : Send log messages to the screen and the log file       #
# ######################################################################
def setup_logging(log_file):
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


# ######################################################################
# #  Function : init_database                                          #
# #  Purpose  : Create the engine and make sure the tables exist       #
# ######################################################################
def init_database(config):
    db = config["database"]
    url = URL.create(
        "postgresql+psycopg2",
        username=db["user"],
        password=db["password"],
        host=db["host"],
        port=db.getint("port"),
        database=db["dbname"],
    )
    engine = create_engine(url)
    script = (BASE_DIR / config["paths"]["sql_init_file"]).read_text(encoding="utf-8")
    with engine.begin() as conn:
        for statement in script.split(";"):
            if statement.strip():
                conn.execute(text(statement))
    return engine


# ######################################################################
# #  Function : read_inputs                                            #
# #  Purpose  : Read the 3 CSV files, keeping every value as text      #
# ######################################################################
def read_inputs(incoming_dir):
    names = ("erp_pharmacy_orders", "field_sales_adjustments", "drug_pricing_master")
    return [pd.read_csv(incoming_dir / f"{name}.csv", dtype=str) for name in names]


# ######################################################################
# #  Function : standardize                                            #
# #  Purpose  : Trim spaces, fix case and mark blank values as NULL    #
# ######################################################################
def standardize(df):
    df = df.copy()
    df.columns = df.columns.str.strip()
    for col in df.columns:
        df[col] = df[col].str.strip().replace("", np.nan)

    upper_cols = ["order_id", "hcp_id", "hcp_name", "drug_code",
                  "territory", "erp_status", "override_status"]
    for col in df.columns.intersection(upper_cols):
        df[col] = df[col].str.upper()
    return df


# ######################################################################
# #  Function : quarantine_gate                                        #
# #  Purpose  : Separate bad orders from good orders                   #
# ######################################################################
def quarantine_gate(orders, pricing):
    qty = pd.to_numeric(orders["vials_qty"], errors="coerce")

    # np.select takes the first matching rule, so the order matters
    reason = np.select(
        [
            orders["hcp_id"].isna(),
            qty.isna() | (qty <= 0),
            ~orders["drug_code"].isin(pricing["drug_code"]),
        ],
        [
            "Missing mandatory HCP ID",
            "Invalid non-positive vial quantity",
            "Unknown or missing drug code",
        ],
        default="",
    )
    bad = reason != ""

    rejected = orders.loc[bad, ["order_id", "hcp_id", "drug_code", "vials_qty"]].copy()
    rejected.columns = ["raw_order_id", "raw_hcp_id", "raw_drug_code", "raw_vials_qty"]
    rejected["rejection_reason"] = reason[bad]
    return orders.loc[~bad].copy(), rejected


# ######################################################################
# #  Function : transform_sales                                        #
# #  Purpose  : Join the data and apply the business rules             #
# ######################################################################
def transform_sales(valid, adjustments, pricing, rules):
    adjustments = adjustments.drop_duplicates("order_id", keep="last")
    df = valid.merge(pricing, on="drug_code", how="left")
    df = df.merge(adjustments, on="order_id", how="left")

    df["order_status"] = df["override_status"].combine_first(df["erp_status"])
    df = df[df["order_status"] != "CANCELLED"].copy()

    # Each format is parsed explicitly: format="mixed" with dayfirst=True
    # can read 2026-12-01 as 12 January (day and month swapped)
    iso = pd.to_datetime(df["order_date"], format="%Y-%m-%d", errors="coerce")
    dmy = pd.to_datetime(df["order_date"], format="%d/%m/%Y", errors="coerce")
    dates = iso.fillna(dmy)
    if dates.isna().any():
        raise ValueError("Unrecognised order_date format in input")
    df["order_date"] = dates.dt.date

    df["vials_qty"] = pd.to_numeric(df["vials_qty"]).astype(int)
    df["wac_unit_price"] = pd.to_numeric(df["wac_unit_price"])
    df["requires_cold_chain"] = df["requires_cold_chain"].str.upper() == "TRUE"

    base_rebate = (
        pd.to_numeric(df["override_rebate_pct"])
        .combine_first(pd.to_numeric(df["erp_rebate_pct"]))
        .fillna(0.0)
    )
    df["applied_rebate_pct"] = np.minimum(
        base_rebate, rules.getfloat("max_allowed_rebate_pct")
    )

    df["gross_amount"] = (df["vials_qty"] * df["wac_unit_price"]).round(2)
    df["rebate_amount"] = (df["gross_amount"] * df["applied_rebate_pct"] / 100).round(2)
    surcharge = rules.getfloat("cold_chain_surcharge_per_vial")
    df["cold_chain_fee"] = np.where(
        df["requires_cold_chain"], df["vials_qty"] * surcharge, 0.0
    ).round(2)
    df["final_net_revenue"] = (
        df["gross_amount"] - df["rebate_amount"] + df["cold_chain_fee"]
    ).round(2)

    df["revenue_tier"] = np.select(
        [
            df["final_net_revenue"] >= rules.getfloat("platinum_order_threshold"),
            df["final_net_revenue"] >= rules.getfloat("gold_order_threshold"),
        ],
        ["PLATINUM", "GOLD"],
        default="STANDARD",
    )

    columns = [
        "order_id", "hcp_id", "hcp_name", "territory", "drug_code",
        "brand_name", "therapeutic_area", "requires_cold_chain", "vials_qty",
        "wac_unit_price", "applied_rebate_pct", "gross_amount",
        "rebate_amount", "cold_chain_fee", "final_net_revenue",
        "order_date", "order_status", "revenue_tier",
    ]
    return df[columns].sort_values("order_id")


# ######################################################################
# #  Function : summarize_territory                                    #
# #  Purpose  : Roll up the billable orders by territory               #
# ######################################################################
def summarize_territory(sales):
    data = sales.assign(
        is_delivered=sales["order_status"] == "DELIVERED",
        cold_vials=sales["vials_qty"].where(sales["requires_cold_chain"], 0),
    )
    summary = data.groupby("territory", as_index=False).agg(
        total_valid_orders=("order_id", "count"),
        delivered_orders=("is_delivered", "sum"),
        total_vials_sold=("vials_qty", "sum"),
        cold_chain_vials=("cold_vials", "sum"),
        total_net_revenue=("final_net_revenue", "sum"),
    )
    summary["total_net_revenue"] = summary["total_net_revenue"].round(2)
    summary["avg_order_revenue"] = (
        summary["total_net_revenue"] / summary["total_valid_orders"]
    ).round(2)
    return summary.sort_values("territory")


# ######################################################################
# #  Function : save_tables                                            #
# #  Purpose  : Reload all 3 tables in one transaction (safe re-run)   #
# ######################################################################
def save_tables(engine, tables):
    with engine.begin() as conn:
        # RESTART IDENTITY makes quarantine_id start from 1 on every run
        conn.execute(text(
            f"TRUNCATE TABLE {', '.join(tables)} RESTART IDENTITY"
        ))
        for name, frame in tables.items():
            frame.to_sql(name, con=conn, if_exists="append", index=False)
            log.info("Loaded %d rows into %s", len(frame), name)


# ######################################################################
# #  Function : main                                                   #
# #  Purpose  : Run all the steps in order                             #
# ######################################################################
def main():
    step = "setup"
    try:
        config = load_config()
        paths = config["paths"]
        setup_logging(BASE_DIR / paths["log_file"])
        log.info("Script started")

        step = "step_1"
        engine = init_database(config)
        log.info("step_1 completed: configuration loaded and tables ready")

        step = "step_2"
        orders, adjustments, pricing = read_inputs(BASE_DIR / paths["incoming_dir"])
        log.info("step_2 completed: read %d orders, %d adjustments, %d drugs",
                 len(orders), len(adjustments), len(pricing))

        step = "step_3"
        orders, adjustments, pricing = map(standardize, (orders, adjustments, pricing))
        orders = orders.drop_duplicates("order_id", keep="last")
        log.info("step_3 completed: %d unique orders", len(orders))

        step = "step_4"
        valid, rejected = quarantine_gate(orders, pricing)
        log.info("step_4 completed: %d valid, %d quarantined", len(valid), len(rejected))

        step = "step_5"
        sales = transform_sales(valid, adjustments, pricing, config["business_rules"])
        log.info("step_5 completed: joins, status and date rules applied")
        log.info("step_6 completed: revenue calculated for %d billable orders", len(sales))

        step = "step_7"
        summary = summarize_territory(sales)
        log.info("step_7 completed: %d territories summarised", len(summary))

        step = "step_8"
        save_tables(engine, {
            "wrangled_specialty_sales": sales,
            "quarantine_rejected_orders": rejected,
            "territory_performance_summary": summary,
        })
        log.info("step_8 completed: data saved to database")
        log.info("Script completed")
        return 0
    except Exception:
        log.exception("Script failed at %s", step)
        return 1


if __name__ == "__main__":
    sys.exit(main())
