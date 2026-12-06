"""
input_validation.py
-------------------
Upload checks run BEFORE the agent graph starts, so bad data is rejected
with a clear message instead of crashing the pipeline or - worse - silently
corrupting the audit trail.

Why each check matters:
- Duplicate transaction_ids: human decisions are keyed by transaction_id, so
  two rows with the same ID would share (and overwrite) one decision.
- Missing/non-numeric/non-positive amounts: every AML threshold is
  evaluated on the USD amount; NaN or negative values give meaningless flags.
- Unparseable dates: the rapid-movement and velocity rules depend on time order.
- Unsupported currencies: there is no FX rate path for them.
"""

import pandas as pd

from fx_normalize import SUPPORTED_CURRENCIES, normalize_currency_code

REQUIRED_COLUMNS = {
    "transaction_id", "customer_id", "date", "amount",
    "counterparty_country", "transaction_type", "customer_risk_profile",
}


def validate_transactions(df: pd.DataFrame):
    """
    Returns (errors: list[str], warnings: list[str]). Any error means the
    analysis must not run; warnings are shown but do not block it.
    """
    errors, warnings = [], []

    missing_cols = REQUIRED_COLUMNS - set(df.columns)
    if missing_cols:
        return [f"Missing required columns: {', '.join(sorted(missing_cols))}"], warnings
    if df.empty:
        return ["The file contains no transactions."], warnings

    ids = df["transaction_id"]
    blank_ids = ids.isna() | (ids.astype(str).str.strip() == "")
    if blank_ids.any():
        errors.append(f"{int(blank_ids.sum())} row(s) have a blank transaction_id.")
    dupes = ids[ids.duplicated(keep=False) & ~blank_ids].astype(str).unique().tolist()
    if dupes:
        shown = ", ".join(dupes[:8]) + (" ..." if len(dupes) > 8 else "")
        errors.append(f"Duplicate transaction_id value(s): {shown}. Each transaction needs a unique ID.")

    amounts = pd.to_numeric(df["amount"], errors="coerce")
    bad_amount = amounts.isna()
    if bad_amount.any():
        errors.append(f"{int(bad_amount.sum())} row(s) have a missing or non-numeric amount.")
    non_positive = (amounts <= 0) & ~bad_amount
    if non_positive.any():
        errors.append(f"{int(non_positive.sum())} row(s) have an amount that is zero or negative.")

    dates = pd.to_datetime(df["date"], errors="coerce")
    if dates.isna().any():
        errors.append(f"{int(dates.isna().sum())} row(s) have a missing or unparseable date.")

    if "currency" in df.columns:
        codes = df["currency"].fillna("USD").apply(normalize_currency_code)
        unsupported = sorted(set(codes) - set(SUPPORTED_CURRENCIES))
        if unsupported:
            errors.append(f"Unsupported currency code(s): {', '.join(unsupported)}. "
                          f"Supported: {', '.join(SUPPORTED_CURRENCIES)} (ZiG is accepted as ZWG).")
        if df["currency"].isna().any():
            warnings.append("Some rows have a blank currency - they will be treated as USD.")

    blank_country = df["counterparty_country"].isna() | (df["counterparty_country"].astype(str).str.strip() == "")
    if blank_country.any():
        warnings.append(f"{int(blank_country.sum())} row(s) have no counterparty_country - "
                        f"the geographic rule cannot evaluate them.")

    profiles = df["customer_risk_profile"].astype(str).str.strip().str.lower()
    odd = sorted(set(profiles) - {"low", "medium", "high"})
    if odd:
        warnings.append(f"Unrecognised customer_risk_profile value(s): {', '.join(odd[:6])}. "
                        f"Expected Low / Medium / High.")
    return errors, warnings
