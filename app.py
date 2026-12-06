"""
AML/KYC Compliance Flagging Agent
==================================
HBF2212 - Artificial Intelligence in Finance, Project 2

An AI agent for AML/KYC transaction monitoring, orchestrated as a
LangGraph state graph (see agent_graph.py):

  START -> normalize -> analyse -> human_review (interrupt) -> output -> END

  1. READ       -> user uploads a transaction CSV (USD, ZAR, and/or ZiG)
  2. NORMALIZE  -> every transaction is converted to its USD equivalent
                    (fx_normalize.py) - USD is the fixed AML baseline
                    currency; original amount/currency are always preserved
  3. ANALYSE    -> rules_engine.py scores every USD-normalized transaction
                    across four risk categories: Customer, Transaction,
                    Geographic (per the institution's own country risk
                    classifications), and Behavioural
  4. DECIDE     -> transactions are bucketed into Low / Medium / High risk,
                    with every triggered rule shown and explained
  5. HUMAN OVERSIGHT CHECKPOINT -> the graph genuinely pauses execution
                    (via LangGraph's interrupt()) until a compliance
                    officer supplies a timestamped decision for every
                    Medium/High risk transaction
  6. OUTPUT     -> the graph resumes and produces a reviewed, exportable
                    compliance report (CSV + Excel + PDF) plus a
                    timestamped audit trail and SAR case reference numbers

This agent flags transactions and provides reasons/evidence for human
compliance review - it never autonomously determines that a transaction
is illegal, and no transaction is ever auto-reported.

Run locally with:  streamlit run app.py
"""

import streamlit as st
import pandas as pd
from pathlib import Path
from tz_utils import zim_now_str
import uuid
import tempfile
import os
from io import BytesIO

from agent_graph import build_agent_graph, run_pipeline, resume_pipeline
from rules_engine import SEVERITY_ICON, CATEGORIES, DEFAULT_CONFIG
from pdf_report import build_pdf
from fx_normalize import (SUPPORTED_CURRENCIES, CURRENCY_LABELS, FALLBACK_STARTING_RATE_TO_USD,
                          fetch_live_rate, normalize_currency_code)
import input_validation
from countries_list import ALL_COUNTRIES
import fatf_reference
import regulatory_watch
import auth_db
import case_store
import sar_narrative
import sar_filing_report
import escalation_report
import audio_alert

st.set_page_config(page_title="AML/KYC Compliance Agent", page_icon="\U0001F6E1\uFE0F", layout="wide")


def _senior_invite_code():
    """Administrator-held invite code that unlocks senior-role registration.
    Set SENIOR_INVITE_CODE in .streamlit/secrets.toml (or the Streamlit Cloud
    Secrets panel), or the AML_SENIOR_INVITE_CODE environment variable. If
    neither is set, senior accounts cannot be created through the app."""
    try:
        code = st.secrets.get("SENIOR_INVITE_CODE")
    except Exception:
        code = None
    return code or os.environ.get("AML_SENIOR_INVITE_CODE") or None

auth_db.init_auth_db()
case_store.init_case_db()

# ---------------------------------------------------------------------------
# LOGIN / REGISTRATION GATE - nothing below this renders until an officer
# authenticates. There is no code path anywhere else in this file that
# accepts a typed-in reviewer name as an identity - only auth_db.verify_login()
# establishes who is signed in.
# ---------------------------------------------------------------------------
if "authenticated_officer" not in st.session_state:
    st.session_state.authenticated_officer = None

if st.session_state.authenticated_officer is None:
    st.title("\U0001F6E1\uFE0F AML/KYC Compliance Agent \u2014 Officer Sign-In")
    tab_login, tab_register, tab_reset = st.tabs(["Sign In", "Register New Account", "Forgot Password?"])

    with tab_login:
        with st.form("login_form", clear_on_submit=True):
            login_id = st.text_input("Officer ID or Email")
            login_pw = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign In", type="primary")
        if submitted:
            wait = auth_db.lockout_remaining(login_id)
            if wait:
                st.error(f"Too many failed sign-in attempts. Try again in {wait // 60 + 1} minute(s).")
            else:
                officer = auth_db.verify_login(login_id, login_pw)
                if officer:
                    st.session_state.authenticated_officer = officer
                    st.rerun()
                else:
                    wait = auth_db.lockout_remaining(login_id)
                    if wait:
                        st.error(f"Too many failed sign-in attempts. This account is locked for {wait // 60 + 1} minute(s).")
                    else:
                        st.error("Invalid credentials.")

    with tab_register:
        with st.form("register_form", clear_on_submit=True):
            full_name = st.text_input("Full Name")
            officer_id_input = st.text_input("Employee / Officer ID")
            email = st.text_input("Official Email")
            role = st.selectbox("Role", auth_db.ALL_ROLES)
            invite_code = st.text_input(
                "Administrator invite code (required for Senior Compliance Officer / Compliance Manager only)",
                type="password",
            )
            pw1 = st.text_input("Password", type="password")
            pw2 = st.text_input("Confirm Password", type="password")
            st.caption("Set a security question now so you can reset your password yourself later if you forget it.")
            sec_question = st.selectbox("Security question", auth_db.SECURITY_QUESTIONS)
            sec_answer = st.text_input("Your answer")
            reg_submitted = st.form_submit_button("Create Account", type="primary")
        if reg_submitted:
            if pw1 != pw2:
                st.error("Passwords do not match.")
            elif not sec_answer.strip():
                st.error("A security answer is required so you can reset your password later.")
            else:
                ok, msg = auth_db.register_officer(
                    full_name, officer_id_input, email, pw1, role, sec_question, sec_answer,
                    invite_code=invite_code, expected_invite_code=_senior_invite_code(),
                )
                (st.success if ok else st.error)(msg)

    with tab_reset:
        st.caption("Reset your password using the security question you set at registration \u2014 no email required.")
        reset_id = st.text_input("Officer ID or Email", key="reset_id_lookup")
        if reset_id:
            # Always shows a question (a decoy for unknown accounts) so this
            # screen cannot be used to discover which accounts exist.
            question = auth_db.get_security_question(reset_id)
            with st.form("reset_form", clear_on_submit=True):
                st.markdown(f"**Security question:** {question}")
                reset_answer = st.text_input("Your answer")
                new_pw1 = st.text_input("New password", type="password")
                new_pw2 = st.text_input("Confirm new password", type="password")
                reset_submitted = st.form_submit_button("Reset Password", type="primary")
            if reset_submitted:
                if new_pw1 != new_pw2:
                    st.error("New passwords do not match.")
                else:
                    ok, msg = auth_db.reset_password(reset_id, reset_answer, new_pw1)
                    (st.success if ok else st.error)(msg)

    st.stop()

# ---------------------------------------------------------------------------
# Session state initialisation
# ---------------------------------------------------------------------------
defaults = {
    "raw_df": None,
    "thread_id": str(uuid.uuid4()),
    "pipeline_status": None,          # None | "awaiting_review" | "complete"
    "pending_transactions": [],
    "final_report": None,
    "rules_config": dict(DEFAULT_CONFIG),
    "audit_trail": [],                # list of {transaction_id, status, reviewer, notes, reviewed_at}
    # FX state: rate/source per currency, resolved via live fetch or manual override
    "fx_rates": {"USD": 1.0},
    "fx_sources": {"USD": {"source": "Fixed", "timestamp": ""}},
    # Country risk classification: {country_lower: "Low"|"Medium"|"High"|"Critical"|"Prohibited/Restricted"}
    # Pre-seeded with the three FATF Call-for-Action jurisdictions at
    # "Critical" (institution can edit/remove), plus the three default
    # institution-selected watchlist jurisdictions at "High" (matching the
    # worked example) - the officer can change any of these.
    "country_classifications": {
        "north korea": "Critical", "iran": "Critical", "myanmar": "Critical",
        "syria": "High", "south sudan": "High", "yemen": "High",
    },
    # Up to 3 FATF Increased Monitoring jurisdictions the institution has
    # chosen to add to the curated High Geographic Alert Watchlist (see
    # fatf_reference.FATF_INCREASED_MONITORING for the full eligible list).
    "watchlist_selected": ["Syria", "South Sudan", "Yemen"],
    "fatf_check_result": None,
    "pending_sound_alert": None,  # list of transaction_ids to alert on, consumed once on next render
}
for k, v in defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v


@st.cache_resource
def get_graph():
    return build_agent_graph()

graph = get_graph()


@st.cache_data
def _alert_tone_html():
    """The 5-second tone is synthesised sample-by-sample in pure Python; build it once."""
    return audio_alert.alert_audio_html(audio_alert.generate_alert_tone())


officer = st.session_state.authenticated_officer

if "case_id" not in st.session_state:
    st.session_state.case_id = None

# ---------------------------------------------------------------------------
# UNFINISHED-CASE RECOVERY - shown once per login, before Step 1. Restores
# the exact pending transactions, officer notes, and workflow stage from
# SQLite (case_store.py) rather than Streamlit session_state, so a crash,
# closed tab, or server restart never loses an in-progress investigation.
# ---------------------------------------------------------------------------
if st.session_state.case_id is None:
    unfinished = case_store.list_unfinished_cases(officer["officer_id"])
    if unfinished:
        st.warning("\u26A0\uFE0F **UNFINISHED INVESTIGATION FOUND**")
        for c in unfinished:
            with st.container(border=True):
                st.markdown(
                    f"**Case ID:** {c['case_id']}  \n"
                    f"**Officer:** {officer['full_name']}  \n"
                    f"**Last activity:** {c['updated_at']}  \n"
                    f"**Status:** {c['risk_summary'] or c['workflow_node']}"
                )
                if st.button("\u25B6 RESUME INVESTIGATION", key=f"resume_{c['case_id']}"):
                    if not case_store.case_belongs_to_officer(c["case_id"], officer["officer_id"]):
                        st.error("Access denied \u2014 this case does not belong to your account.")
                    else:
                        restored = case_store.load_case(c["case_id"])
                        st.session_state.case_id = restored["case_id"]
                        st.session_state.thread_id = restored["thread_id"] or str(uuid.uuid4())
                        st.session_state.raw_df = pd.DataFrame(restored["transactions"]) if restored["transactions"] else None
                        st.session_state.fx_rates = (restored["fx_state"] or {}).get("rates", {"USD": 1.0})
                        st.session_state.fx_sources = (restored["fx_state"] or {}).get("sources", {"USD": {"source": "Fixed", "timestamp": ""}})
                        st.session_state.rules_config = restored["rules_config"] or dict(DEFAULT_CONFIG)
                        st.session_state.country_classifications = st.session_state.rules_config.get("country_classifications", {})
                        st.session_state.pending_transactions = restored["pending"] or []
                        st.session_state.final_report = restored["final_report"]
                        st.session_state.audit_trail = case_store.get_audit_trail(c["case_id"])
                        st.session_state.pipeline_status = restored["workflow_node"]
                        # Re-seed each transaction's decision/notes widget
                        # state BEFORE those widgets are instantiated below,
                        # so a resumed review shows exactly what was saved -
                        # not a reset "Pending" default for everything.
                        prior_review_state = restored.get("review_state") or {}
                        for tid, d in prior_review_state.items():
                            st.session_state[f"decision_{tid}"] = d.get("status", "Pending")
                            st.session_state[f"notes_{tid}"] = d.get("notes", "")
                        st.success(f"Case {c['case_id']} restored \u2014 {sum(1 for d in prior_review_state.values() if d.get('status') != 'Pending')} prior decision(s) recovered.")
                        st.rerun()

                confirm_key = f"confirm_delete_{c['case_id']}"
                if not st.session_state.get(confirm_key):
                    if st.button("\U0001F5D1\uFE0F Delete this case", key=f"delete_{c['case_id']}"):
                        st.session_state[confirm_key] = True
                        st.rerun()
                else:
                    st.error(f"Permanently delete case {c['case_id']}? This cannot be undone \u2014 all saved progress and notes will be lost (the fact that it existed and was deleted stays in the audit log).")
                    dcol1, dcol2 = st.columns(2)
                    with dcol1:
                        if st.button("\u2705 Yes, delete permanently", key=f"confirm_yes_{c['case_id']}"):
                            ok, msg = case_store.delete_case(c["case_id"], officer["officer_id"], officer["full_name"])
                            st.session_state.pop(confirm_key, None)
                            (st.success if ok else st.error)(msg)
                            st.rerun()
                    with dcol2:
                        if st.button("Cancel", key=f"confirm_no_{c['case_id']}"):
                            st.session_state.pop(confirm_key, None)
                            st.rerun()
        st.caption("Or start a new case below \u2014 your unfinished investigation(s) above remain saved.")
        st.divider()

# ---------------------------------------------------------------------------
# TWO-PERSON SIGN-OFF (maker-checker) - shown alongside the resume screen.
#
# a) If THIS officer has any of their own High-risk escalations awaiting a
#    second officer's signature, show that read-only, so they know it's
#    in flight (they cannot act on it further themselves).
# b) If this officer's role qualifies as a second signer (Senior
#    Compliance Officer / Compliance Manager), show the queue of OTHER
#    officers' escalations awaiting their co-signature, with the ability
#    to review and co-sign each one.
# ---------------------------------------------------------------------------
SECOND_SIGNER_ROLES = {"Senior Compliance Officer", "Compliance Manager"}

own_pending_cosign = case_store.list_own_pending_cosign_cases(officer["officer_id"])
if own_pending_cosign:
    with st.expander(f"\U0001F58A\uFE0F Your escalation(s) awaiting a second sign-off ({len(own_pending_cosign)})"):
        st.caption("A different, senior officer must co-sign these before they close. No action needed from you, unless you want to withdraw a request.")
        for c in own_pending_cosign:
            pending_txns = {tid: e for tid, e in c["cosign"].items() if not e.get("second_officer_id")}
            st.markdown(f"**{c['case_id']}** \u2014 {len(pending_txns)} transaction(s) still awaiting co-signature (updated {c['updated_at']})")
            for tid, e in pending_txns.items():
                routed = e.get("assigned_officer_name")
                st.caption(f"  {tid} \u2014 {'routed to ' + routed if routed else 'open to any qualifying officer'}")

                cancel_key = f"show_cancel_{c['case_id']}_{tid}"
                if not st.session_state.get(cancel_key):
                    if st.button(f"\u2716 Cancel this request", key=f"cancelbtn_{c['case_id']}_{tid}"):
                        st.session_state[cancel_key] = True
                        st.rerun()
                else:
                    with st.form(key=f"cancelform_{c['case_id']}_{tid}"):
                        st.caption(f"Withdraw the co-signature request for {tid} and record a new decision instead:")
                        new_status = st.selectbox(
                            "New decision", ["Approve (false positive)", "Dismiss - insufficient grounds"],
                            key=f"newstatus_{c['case_id']}_{tid}",
                        )
                        cancel_notes = st.text_input("Notes (optional)", key=f"cancelnotes_{c['case_id']}_{tid}")
                        confirm_col, back_col = st.columns(2)
                        with confirm_col:
                            confirmed = st.form_submit_button("\u2705 Confirm withdrawal")
                        with back_col:
                            cancelled_back = st.form_submit_button("Back")
                    if confirmed:
                        ok, msg = case_store.cancel_cosign_request(
                            c["case_id"], tid, officer["officer_id"], officer["full_name"], new_status, cancel_notes
                        )
                        st.session_state.pop(cancel_key, None)
                        (st.success if ok else st.error)(msg)
                        if ok:
                            st.rerun()
                    if cancelled_back:
                        st.session_state.pop(cancel_key, None)
                        st.rerun()

recently_completed = case_store.list_recently_completed_cases(officer["officer_id"])
if recently_completed:
    with st.expander(f"\u2705 Your recently completed case(s) ({len(recently_completed)})"):
        st.caption("A co-signer has finished signing off on these. Click one to view its final report and generate any reports for it.")
        for c in recently_completed:
            rcol1, rcol2, rcol3 = st.columns([4, 1, 1])
            with rcol1:
                st.markdown(f"**{c['case_id']}** \u2014 {c['risk_summary'] or 'completed'} (closed {c['updated_at']})")
            with rcol2:
                if st.button("View", key=f"view_completed_{c['case_id']}"):
                    restored = case_store.load_case(c["case_id"])
                    st.session_state.case_id = restored["case_id"]
                    st.session_state.thread_id = restored["thread_id"] or str(uuid.uuid4())
                    st.session_state.raw_df = pd.DataFrame(restored["transactions"]) if restored["transactions"] else None
                    st.session_state.final_report = restored["final_report"]
                    st.session_state.pipeline_status = "complete"
                    st.rerun()
            with rcol3:
                if st.button("Remove", key=f"archive_completed_{c['case_id']}", help="Removes it from this list only - the signed case record and audit trail are never deleted."):
                    ok, msg = case_store.archive_completed_case(c["case_id"], officer["officer_id"], officer["full_name"])
                    (st.success if ok else st.error)(msg)
                    if ok:
                        st.rerun()

if officer["role"] in SECOND_SIGNER_ROLES:
    cosign_queue = case_store.list_pending_cosign(officer["officer_id"])
    # Filter each case down to the transactions THIS officer may actually
    # act on: unsigned, and either open (no assigned_officer_id) or
    # specifically routed to them. A case with no such transactions after
    # filtering is not shown at all - it belongs to someone else's queue.
    visible_queue = []
    for c in cosign_queue:
        actionable = {
            tid: e for tid, e in c["cosign"].items()
            if not e.get("second_officer_id")
            and (not e.get("assigned_officer_id") or e["assigned_officer_id"] == officer["officer_id"])
        }
        if actionable:
            visible_queue.append((c, actionable))

    if visible_queue:
        st.warning(f"\U0001F58A\uFE0F **{len(visible_queue)} CASE(S) AWAITING YOUR SECOND SIGN-OFF**")
        st.caption("This list reflects the database the instant a decision is submitted \u2014 reload this page to see the very latest.")
        for c, actionable in visible_queue:
            txn_by_id = {t["transaction_id"]: t for t in c.get("final_report", [])}
            review_state = c.get("review_state") or {}
            with st.container(border=True):
                st.markdown(f"**Case ID:** {c['case_id']}  \n**Last activity:** {c['updated_at']}")
                for tid, entry in actionable.items():
                    txn = txn_by_id.get(tid, {})
                    routed_note = " \u2014 routed specifically to you" if entry.get("assigned_officer_id") else " \u2014 open request"
                    oc = txn.get("original_currency", "USD")
                    oa = txn.get("original_amount", entry.get("amount_usd", 0))
                    st.markdown(
                        f"##### {tid}{routed_note}\n"
                        f"**Original amount:** {oc} {oa:,.2f}  \u2014  **USD equivalent:** ${entry.get('amount_usd', 0):,.2f}  \n"
                        f"**Counterparty jurisdiction:** {txn.get('counterparty_country', 'N/A')}  \n"
                        f"**Customer:** {txn.get('customer_id', 'N/A')}  \u2014  **Overall risk score:** {txn.get('risk_score', 'N/A')} ({entry.get('risk_bucket', 'High')})"
                    )
                    triggered = txn.get("triggered_rules", [])
                    if triggered:
                        st.markdown("**AML rules triggered:**")
                        for r in triggered:
                            st.caption(f"\u2022 {r.get('label', '')}: {r.get('reason', '')}")
                    first_notes = review_state.get(tid, {}).get("notes", "")
                    st.markdown(
                        f"**First officer's judgement:** {entry.get('decision', 'Escalate to SAR filing')} \u2014 "
                        f"by **{entry['first_officer_name']}** ({entry.get('first_officer_role', '')}) at {entry['first_signed_at']}"
                    )
                    if first_notes:
                        st.caption(f"Their notes: {first_notes}")

                    action_col1, action_col2 = st.columns(2)
                    with action_col1:
                        if st.button(f"\u2705 Agree & CO-SIGN", key=f"cosign_{c['case_id']}_{tid}"):
                            ok, msg = case_store.record_second_signature(
                                c["case_id"], tid, officer["officer_id"], officer["full_name"], officer["role"]
                            )
                            (st.success if ok else st.error)(msg)
                            if ok:
                                st.rerun()
                    with action_col2:
                        override_key = f"show_override_{c['case_id']}_{tid}"
                        if st.button("\U0001F500 Disagree - give different judgement", key=f"overridebtn_{c['case_id']}_{tid}"):
                            st.session_state[override_key] = True
                            st.rerun()
                    if st.session_state.get(override_key):
                        with st.form(key=f"overrideform_{c['case_id']}_{tid}"):
                            st.caption(f"Record your own judgement for {tid} instead of co-signing the escalation:")
                            override_status = st.selectbox(
                                "Your judgement", ["Approve (false positive)", "Dismiss - insufficient grounds"],
                                key=f"overridestatus_{c['case_id']}_{tid}",
                            )
                            override_notes = st.text_area("Reasoning (recorded in the audit trail)", key=f"overridenotes_{c['case_id']}_{tid}")
                            oconfirm_col, oback_col = st.columns(2)
                            with oconfirm_col:
                                oconfirmed = st.form_submit_button("\u2705 Confirm my judgement")
                            with oback_col:
                                oback = st.form_submit_button("Back")
                        if oconfirmed:
                            ok, msg = case_store.override_cosign_decision(
                                c["case_id"], tid, officer["officer_id"], officer["full_name"], officer["role"],
                                override_status, override_notes,
                            )
                            st.session_state.pop(override_key, None)
                            (st.success if ok else st.error)(msg)
                            if ok:
                                st.rerun()
                        if oback:
                            st.session_state.pop(override_key, None)
                            st.rerun()
                    st.divider()
        st.divider()

# ---------------------------------------------------------------------------
# SAR FILING - FOR THE CO-SIGNER, NOT THE ESCALATING OFFICER
#
# A co-signer typically never runs the pipeline themselves, so Step 5
# (gated behind st.session_state.pipeline_status == "complete") would
# never render for them - they'd have no way to reach the SAR filing
# button at all. This shows it directly here instead, for every completed
# case where THIS officer provided the second signature.
# ---------------------------------------------------------------------------
my_cosigned_cases = case_store.list_cases_cosigned_by(officer["officer_id"])
if my_cosigned_cases:
    with st.expander(f"\U0001F4C4 SAR filing reports ready for you to generate ({len(my_cosigned_cases)})", expanded=True):
        st.caption("You co-signed these High-risk escalations - only you can generate their SAR filing package.")
        for mc in my_cosigned_cases:
            st.markdown(f"**{mc['case_id']}** \u2014 {len(mc['cosign'])} transaction(s) you co-signed (updated {mc['updated_at']})")
            if st.button("\U0001F4C4 Generate SAR Filing Report (Word, for FIU)", key=f"gen_sar_{mc['case_id']}"):
                with st.spinner("Building SAR filing package..."):
                    sar_tmp_path = os.path.join(tempfile.gettempdir(), f"sar_filing_{mc['case_id']}.docx")
                    case_for_filing = {"case_id": mc["case_id"], "final_report": mc["final_report"], "cosign": mc["cosign"]}
                    result_path, sar_err = sar_filing_report.build_sar_filing_docx(case_for_filing, sar_tmp_path)
                if sar_err:
                    st.error(sar_err)
                else:
                    case_store.mark_sar_generated(mc["case_id"], officer["officer_id"])
                    with open(result_path, "rb") as f:
                        sar_docx_bytes = f.read()
                    st.download_button(
                        "\u2B07 Download SAR Filing Report (Word)",
                        data=sar_docx_bytes,
                        file_name=f"SAR_filing_{mc['case_id']}_{zim_now_str('%Y%m%d_%H%M')}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        key=f"dl_sar_{mc['case_id']}",
                    )
                    st.caption("This option will no longer appear on your next visit \u2014 the file above is your only chance to download it from this screen. Re-download from your own records if needed.")
        st.divider()


# ---------------------------------------------------------------------------
with st.sidebar:
    st.caption(f"Signed in as **{officer['full_name']}** ({officer['officer_id']}) \u2014 {officer['role']}")
    if st.button("Sign out"):
        # Clear EVERYTHING (uploaded data, results, decisions, FX state) so the
        # next officer on this browser session cannot see or act on this
        # officer's cases.
        st.session_state.clear()
        st.rerun()
    st.divider()
    st.header("\u2699\uFE0F Agent Configuration")

    # -------------------- Sound alert toggle --------------------
    if "sound_alerts_enabled" not in st.session_state:
        st.session_state.sound_alerts_enabled = True
    st.session_state.sound_alerts_enabled = st.checkbox(
        "\U0001F50A Play a sound alert when any transaction triggers an AML rule",
        value=st.session_state.sound_alerts_enabled,
    )
    st.caption("A UX convenience only - every transaction still goes through the full human review checkpoint regardless of this setting.")
    st.divider()

    # -------------------- Institutional monitoring thresholds --------------------
    st.subheader("Institutional Monitoring Thresholds")
    st.caption(
        "This is an institution-configured transaction-monitoring threshold based on the "
        "institution's risk appetite. It is not presented as a universal RBZ suspicious "
        "transaction reporting threshold."
    )

    structuring_threshold = st.number_input(
        "Institutional Structuring Alert Threshold (USD)", min_value=1000, max_value=100000,
        value=st.session_state.rules_config["structuring_threshold"], step=500
    )
    structuring_margin = st.slider(
        "Structuring margin (% below threshold)", 1, 30,
        int(st.session_state.rules_config["structuring_margin"] * 100)
    ) / 100
    rapid_hours = st.slider("Rapid movement window (hours)", 1, 72, st.session_state.rules_config["rapid_movement_hours"])
    rapid_min_txns = st.slider("Rapid movement min. transactions", 2, 10, st.session_state.rules_config["rapid_movement_min_txns"])
    velocity_mult = st.slider("Velocity deviation (std. deviations)", 1, 6, st.session_state.rules_config["velocity_std_multiplier"])

    st.session_state.rules_config = {
        "structuring_threshold": structuring_threshold,
        "structuring_margin": structuring_margin,
        "country_classifications": st.session_state.country_classifications,
        "rapid_movement_hours": rapid_hours,
        "rapid_movement_min_txns": rapid_min_txns,
        "round_number_multiple": DEFAULT_CONFIG["round_number_multiple"],
        "round_number_min_amount": DEFAULT_CONFIG["round_number_min_amount"],
        "velocity_std_multiplier": velocity_mult,
        "high_risk_profile_min_amount": DEFAULT_CONFIG["high_risk_profile_min_amount"],
    }
    st.caption("Changes apply the next time you click **Run compliance analysis**.")

    # -------------------- Currency & FX Normalization --------------------
    st.divider()
    st.header("\U0001F4B1 Currency & FX Normalization")
    st.info(
        "All uploaded transaction currencies are normalized to USD before AML compliance "
        "evaluation. Original transaction amounts and currencies are preserved for auditability."
    )
    st.markdown(f"**Accepted transaction currencies:** {', '.join(SUPPORTED_CURRENCIES)}")
    st.markdown("**AML baseline currency:** `USD` \U0001F512 *(locked - not user-changeable)*")

    for code in SUPPORTED_CURRENCIES:
        if code == "USD":
            continue
        with st.expander(f"{code} \u2014 {CURRENCY_LABELS[code]}", expanded=(code == "ZWG")):
            col_a, col_b = st.columns([1, 1])
            with col_a:
                if st.button(f"\U0001F504 Fetch live rate", key=f"live_{code}"):
                    rate, info = fetch_live_rate(code)
                    if rate is not None:
                        st.session_state.fx_rates[code] = rate
                        st.session_state.fx_sources[code] = {"source": "Live", "timestamp": info.get("timestamp", "")}
                        st.success(info["message"])
                    else:
                        st.warning(f"\u26A0\uFE0F Live FX unavailable: {info['message']}")
            with col_b:
                current_rate = st.session_state.fx_rates.get(code, FALLBACK_STARTING_RATE_TO_USD[code])
                manual_rate = st.number_input(
                    f"Manual override (1 {code} = ? USD)", min_value=0.0000001,
                    value=float(current_rate), step=0.0001, format="%.6f", key=f"manual_{code}"
                )
                override_reason = st.text_input(
                    "Reason for override (required)", key=f"reason_{code}",
                    help="Recorded in the case audit trail - a rate change can change which transactions are flagged.",
                )
                if st.button(f"Apply manual override", key=f"apply_{code}"):
                    if not override_reason.strip():
                        st.error("Enter a reason for the override first.")
                    else:
                        st.session_state.fx_rates[code] = manual_rate
                        st.session_state.fx_sources[code] = {
                            "source": "Manual Override",
                            "timestamp": zim_now_str("%Y-%m-%d %H:%M:%S"),
                            "set_by": officer["officer_id"],
                            "reason": override_reason.strip(),
                        }
                        st.success(f"Manual override recorded for {code}. This does not modify any original transaction data.")

            src = st.session_state.fx_sources.get(code)
            if src:
                rate_val = st.session_state.fx_rates.get(code)
                inverse = (1 / rate_val) if rate_val else 0
                st.caption(
                    f"FX Source: **{src['source']}**  |  FX Rate: 1 {code} = {rate_val:.6f} USD "
                    f"(i.e. 1 USD = {inverse:,.4f} {code})  |  Last Updated: {src['timestamp'] or 'not yet set'}"
                )
            else:
                st.caption("\u26A0\uFE0F No rate set yet for this currency \u2014 required before analysis if present in your data.")

    resolved = [c for c in SUPPORTED_CURRENCIES if c in st.session_state.fx_rates]
    if len(resolved) == len(SUPPORTED_CURRENCIES):
        st.success("\u2705 All supported currencies have a resolved USD rate.")
    else:
        missing = [c for c in SUPPORTED_CURRENCIES if c not in resolved]
        st.warning(f"\u26A0\uFE0F No rate set yet for: {', '.join(missing)}. Required only if your uploaded data contains these currencies.")

    # -------------------- High Geographic Alert Watchlist --------------------
    st.divider()
    st.header("\U0001F30D High Geographic Alert Watchlist")
    st.caption(
        "Three jurisdictions are currently subject to a FATF Call for Action. Up to three "
        "additional FATF-monitored jurisdictions may be selected by the institution according "
        "to its documented risk assessment and risk appetite."
    )

    st.markdown("**FATF Call for Action** *(automatically the highest geographic-risk category)*")
    for country in ["North Korea", "Iran", "Myanmar"]:
        current = st.session_state.country_classifications.get(country.lower(), "Critical")
        col_a, col_b = st.columns([3, 2])
        with col_a:
            st.markdown(f"\U0001F534 **{country}** *(FATF: Call for Action)*")
        with col_b:
            new_level = st.selectbox(
                "Level", ["Low", "Medium", "High", "Critical", "Prohibited/Restricted"],
                index=["Low", "Medium", "High", "Critical", "Prohibited/Restricted"].index(current) if current in ["Low", "Medium", "High", "Critical", "Prohibited/Restricted"] else 2,
                key=f"watchlist_level_{country}", label_visibility="collapsed",
            )
        st.session_state.country_classifications[country.lower()] = new_level

    st.markdown("**Institution-selected FATF monitored jurisdictions** *(up to 3, from the Increased Monitoring list)*")
    for i, country in enumerate(list(st.session_state.watchlist_selected)):
        col_a, col_b, col_c = st.columns([3, 2, 1])
        current = st.session_state.country_classifications.get(country.lower(), "High")
        with col_a:
            st.markdown(f"\U0001F7E0 **{country}** *(FATF: Increased Monitoring)*")
        with col_b:
            new_level = st.selectbox(
                "Level", ["Low", "Medium", "High", "Critical"],
                index=["Low", "Medium", "High", "Critical"].index(current) if current in ["Low", "Medium", "High", "Critical"] else 2,
                key=f"watchlist_extra_level_{country}", label_visibility="collapsed",
            )
            st.session_state.country_classifications[country.lower()] = new_level
        with col_c:
            if st.button("\u2715", key=f"remove_watchlist_{country}"):
                st.session_state.watchlist_selected.remove(country)
                del st.session_state.country_classifications[country.lower()]
                st.rerun()

    if len(st.session_state.watchlist_selected) < 3:
        eligible = [c for c in fatf_reference.FATF_INCREASED_MONITORING if c not in st.session_state.watchlist_selected]
        replacement = st.selectbox("Add a jurisdiction (from FATF Increased Monitoring)", options=[""] + eligible, key="watchlist_add")
        if st.button("+ Add to watchlist") and replacement:
            st.session_state.watchlist_selected.append(replacement)
            st.session_state.country_classifications[replacement.lower()] = "High"
            st.rerun()
    else:
        st.caption("3 of 3 slots used. Remove one above to select a different jurisdiction.")

    with st.expander("\u2699\uFE0F Manage broader Geographic Risk (any jurisdiction)"):
        st.caption(
            "Beyond the curated watchlist above, the institution may classify ANY jurisdiction "
            "according to its own documented risk assessment. FATF status is shown for reference "
            "only and never auto-assigns a classification."
        )
        search = st.text_input("\U0001F50D Search country/jurisdiction", key="country_search")
        filtered = [c for c in ALL_COUNTRIES if search.lower() in c.lower()] if search else ALL_COUNTRIES
        add_country = st.selectbox("Select a country to classify", options=[""] + filtered, key="country_to_add")
        classification_choice = st.selectbox(
            "Institution classification", ["Low", "Medium", "High", "Critical", "Prohibited/Restricted"], key="classification_choice"
        )
        if st.button("+ Add / update classification") and add_country:
            st.session_state.country_classifications[add_country.lower()] = classification_choice
            st.rerun()

        other_classified = {
            k: v for k, v in st.session_state.country_classifications.items()
            if k not in ["north korea", "iran", "myanmar"] and k.title() not in st.session_state.watchlist_selected
        }
        if other_classified:
            st.markdown("**Additionally classified jurisdictions:**")
            for country_lower, classification in list(other_classified.items()):
                display_name = country_lower.title()
                fatf_status = fatf_reference.get_fatf_status(display_name)
                col_a, col_b = st.columns([5, 1])
                with col_a:
                    st.markdown(f"`{display_name}` \u2014 **{classification}** *(FATF: {fatf_status})*")
                with col_b:
                    if st.button("\u2715", key=f"remove_other_{country_lower}"):
                        del st.session_state.country_classifications[country_lower]
                        st.rerun()

    st.session_state.rules_config["country_classifications"] = st.session_state.country_classifications

    with st.expander("FATF June 2026 reference data"):
        st.caption(
            "Regulatory reference information only \u2014 FATF status never automatically determines "
            "this institution's classification (see panels above)."
        )
        st.markdown(f"**FATF Data:** June 2026")
        st.markdown(f"**Source:** FATF (fatf-gafi.org)")
        st.markdown(f"**Call for Action (\"black list\"):** {', '.join(fatf_reference.FATF_CALL_FOR_ACTION)}")
        st.markdown(f"**Increased Monitoring (\"grey list\", {len(fatf_reference.FATF_INCREASED_MONITORING)} jurisdictions):**")
        st.caption(", ".join(fatf_reference.FATF_INCREASED_MONITORING))
        st.caption(f"Last successful update: {fatf_reference.FATF_VERIFIED_AT} (verified against FATF's {fatf_reference.FATF_PUBLICATION_DATE} publication)")

        if st.button("\U0001F504 Refresh FATF Data"):
            with st.spinner("Checking FATF's site..."):
                result = fatf_reference.refresh_fatf_data()
            st.session_state.fatf_check_result = result

        if st.session_state.fatf_check_result:
            r = st.session_state.fatf_check_result
            if r["status"] == "current":
                st.success(f"\u2705 Current \u2014 {r['message']}")
            else:
                st.warning(f"\u26A0\uFE0F FATF update unavailable. Last successfully cached FATF data is being used. {r['message']}")
            st.caption(f"Last check attempt: {r.get('checked_at', 'n/a')}")

st.title("\U0001F6E1\uFE0F AML/KYC Compliance Flagging Agent")
st.caption(
    "A LangGraph-orchestrated agent that normalizes multi-currency transactions to a USD "
    "baseline, scores them across four risk categories, and pauses at a human oversight "
    "checkpoint before any compliance report is produced."
)

with st.expander("\u2139\uFE0F Agent architecture (click to expand)"):
    st.markdown("""
    This agent is orchestrated as an explicit **LangGraph state graph**, not a
    linear script:

    ```
    START -> normalize -> analyse -> human_review (interrupt) -> output -> END
    ```

    - **normalize**: converts every transaction to its USD equivalent (the
      fixed AML baseline currency) using the FX rates configured in the
      sidebar. Original amount/currency are always preserved.
    - **analyse**: runs the AML rules engine (with your sidebar-configured
      thresholds and country classifications) and produces a risk score per
      transaction, broken into Customer / Transaction / Geographic / Behavioural risk.
    - **human_review**: calls LangGraph's `interrupt()`. Execution genuinely
      **pauses** here - the graph will not proceed to `output` until a
      compliance officer supplies a decision for every flagged transaction.
    - **output**: resumes once decisions are supplied, merges them into the
      final report and timestamped audit trail.

    No transaction is ever auto-reported - the graph structurally cannot
    reach `output` for a flagged transaction without a human decision, and
    the AI never autonomously determines a transaction is illegal.
    """)

with st.expander("\U0001F4DC AML/CFT Regulatory Guidelines (Zimbabwe)"):
    st.caption(
        "The rules in this agent are grounded in Zimbabwe's AML/CFT regulatory "
        "framework, summarised below - the REGULATORY BASELINE. Institutional "
        "thresholds configured in the sidebar are separate, institution-specific "
        "risk parameters, not a restatement of this baseline."
    )
    for item in regulatory_watch.STATIC_FRAMEWORK:
        with st.container(border=True):
            title_line = f"**{item['title']}**  \u2014  *{item['role']}*"
            st.markdown(title_line)
            st.caption(item["note"])
            if item.get("url"):
                st.markdown(f"[Source document]({item['url']})")

    st.divider()
    st.markdown("**FIU Zimbabwe sector-specific guidelines**")
    st.caption(
        f"Catalogued manually as of {regulatory_watch.FIU_SECTOR_GUIDELINES_DATE} "
        "(FIU's site has shown intermittent availability, so this list is not "
        "live-checked - confirm directly at fiu.co.zw/index.php/guidelines/ before filing)."
    )
    for title in regulatory_watch.FIU_SECTOR_GUIDELINES:
        st.markdown(f"- {title}")

    st.divider()
    st.markdown("**Live check: Reserve Bank of Zimbabwe guideline list**")
    st.caption(
        f"Bundled snapshot last taken {regulatory_watch.SNAPSHOT_DATE}. "
        "This checks whether the RBZ has published new/renamed guidelines since then - "
        "it does not read or summarise their content, and it only covers the RBZ's own "
        "guideline page (not FIU's, above)."
    )
    if st.button("\U0001F504 Check RBZ site for updates now"):
        with st.spinner("Fetching the live RBZ guidelines page..."):
            result = regulatory_watch.check_for_updates()
        if result["status"] == "error":
            st.warning(f"\u26A0\uFE0F Live check failed: {result['message']} Falling back to the bundled snapshot above.")
        else:
            st.success(f"Checked at {result['checked_at']} \u2014 {result['total_found']} guideline documents found on the live RBZ page.")
            if result["new_or_changed"]:
                st.warning("\U0001F195 Possibly new or renamed since the bundled snapshot \u2014 review manually:")
                for title in result["new_or_changed"]:
                    st.markdown(f"- {title}")
            else:
                st.info("No new guideline titles detected since the bundled snapshot.")

# ---------------------------------------------------------------------------
# STEP 1: READ INPUT
# ---------------------------------------------------------------------------
st.header("Step 1: Load transaction data")
st.caption("Optional `currency` column accepted (USD/ZAR/ZiG) - if absent, all transactions are treated as USD.")

col1, col2 = st.columns([2, 1])
with col1:
    uploaded_file = st.file_uploader("Upload transaction CSV", type=["csv"])
with col2:
    use_sample = st.button("Use sample data instead", use_container_width=True)

required_cols = {
    "transaction_id", "customer_id", "date", "amount",
    "counterparty_country", "transaction_type", "customer_risk_profile"
}

if uploaded_file is not None:
    # Detect a genuinely NEW upload (not just this same file persisting
    # across an unrelated Streamlit rerun, e.g. typing a review note) by
    # tracking its unique file_id. Without this, every rerun would either
    # wrongly wipe state on unrelated interactions, or - the bug this is
    # fixing - a real new upload would silently keep showing stale
    # results (including a stale "case fully closed" message) from
    # whatever the PREVIOUS uploaded file's analysis produced.
    is_new_upload = st.session_state.get("last_loaded_file_id") != uploaded_file.file_id
    st.session_state.raw_df = pd.read_csv(uploaded_file)
    if is_new_upload:
        st.session_state.last_loaded_file_id = uploaded_file.file_id
        st.session_state.pipeline_status = None
        st.session_state.case_id = None
        st.session_state.final_report = None
        st.session_state.pending_transactions = []
        st.session_state.audit_trail = []
elif use_sample:
    st.session_state.raw_df = pd.read_csv(Path(__file__).parent / "sample_transactions.csv")
    st.session_state.last_loaded_file_id = "__sample__"
    st.session_state.pipeline_status = None
    st.session_state.case_id = None
    st.session_state.final_report = None
    st.session_state.pending_transactions = []
    st.session_state.audit_trail = []

raw_df = st.session_state.raw_df

if raw_df is not None:
    missing = required_cols - set(raw_df.columns)
    if missing:
        st.error(f"Uploaded file is missing required columns: {', '.join(missing)}")
    else:
        st.success(f"Loaded {len(raw_df)} transactions.")
        st.dataframe(raw_df.head(10), use_container_width=True)

        # Determine which currencies are present and whether all have a resolved rate
        present_currencies = (
            sorted({normalize_currency_code(c) for c in raw_df["currency"].fillna("USD")})
            if "currency" in raw_df.columns else ["USD"]
        )
        validation_errors, validation_warnings = input_validation.validate_transactions(raw_df)
        for _msg in validation_errors:
            st.error(f"\u26D4 {_msg}")
        for _msg in validation_warnings:
            st.warning(f"\u26A0\uFE0F {_msg}")
        missing_rates = [c for c in present_currencies if c not in st.session_state.fx_rates]

        if missing_rates:
            st.error(
                f"\u26A0\uFE0F Missing FX rate for: {', '.join(missing_rates)}. "
                f"Set a live or manual rate in the sidebar's Currency & FX Normalization panel before running analysis."
            )

        if st.button("\u25B6 Run compliance analysis", type="primary", disabled=bool(missing_rates) or bool(validation_errors)):
            with st.spinner("Agent normalizing currencies and analysing transactions..."):
                st.session_state.thread_id = str(uuid.uuid4())  # fresh run each time
                st.session_state.audit_trail = []
                st.session_state.case_id = case_store.generate_case_id()
                result = run_pipeline(
                    graph, raw_df.to_dict("records"), st.session_state.thread_id,
                    rules_config=st.session_state.rules_config,
                    fx_rates=st.session_state.fx_rates, fx_sources=st.session_state.fx_sources,
                    case_id=st.session_state.case_id,
                )
            if result["status"] == "fx_error":
                st.error(f"\u26A0\uFE0F Missing FX rate for: {', '.join(result['missing_currencies'])}. No transaction was evaluated - fix rates in the sidebar and retry.")
                st.session_state.case_id = None
            elif result["status"] == "awaiting_review":
                st.session_state.pipeline_status = "awaiting_review"
                st.session_state.pending_transactions = result["pending_transactions"]
                st.session_state.final_report = None
                case_store.save_case(
                    st.session_state.case_id, officer["officer_id"],
                    thread_id=st.session_state.thread_id,
                    transactions_json=raw_df.to_dict("records"),
                    fx_state_json={"rates": st.session_state.fx_rates, "sources": st.session_state.fx_sources},
                    rules_config_json=st.session_state.rules_config,
                    pending_json=result["pending_transactions"],
                    workflow_node="awaiting_review",
                    status="in_progress",
                    risk_summary=f"{len(result['pending_transactions'])} transaction(s) awaiting review",
                )
                case_store.append_audit(st.session_state.case_id, officer["officer_id"], officer["full_name"],
                                         "ANALYSIS COMPLETE", previous_status=None, new_status="in_progress")
                # Any manual FX override used for this run goes into the audit trail with who/why.
                for _code, _src in st.session_state.fx_sources.items():
                    if _src.get("source") == "Manual Override":
                        case_store.append_audit(
                            st.session_state.case_id, officer["officer_id"], officer["full_name"],
                            f"FX MANUAL OVERRIDE USED ({_code} = {st.session_state.fx_rates.get(_code)} USD)",
                            previous_status="in_progress", new_status="in_progress",
                            decision=f"reason: {_src.get('reason', 'not recorded')} (set {_src.get('timestamp', '')} by {_src.get('set_by', officer['officer_id'])})",
                        )

                # Sound alert - the button click that got us here is about
                # to trigger st.rerun() below, which would discard any
                # widget (including st.audio) rendered in THIS pass before
                # the browser ever sees it. So we only record which
                # transactions triggered an AML rule here, and actually
                # render+autoplay the tone on the very next render pass
                # (see the top of the Step 2-3 section), where it's
                # consumed and cleared immediately so it never replays on
                # a later rerun (e.g. typing a review note).
                breaching = [t for t in result["pending_transactions"] if audio_alert.transaction_triggered_any_rule(t)]
                if breaching and st.session_state.sound_alerts_enabled:
                    st.session_state.pending_sound_alert = [t["transaction_id"] for t in breaching]
            else:
                st.session_state.pipeline_status = "complete"
                st.session_state.final_report = result["final_report"]
            st.rerun()

RISK_LEVEL_MAP = {"Low": 1, "Medium": 2, "High": 3}


def risk_level_label(bucket: str) -> str:
    """Numbered risk level alongside the existing text label - Low=1,
    Medium=2, High=3. 'None' (no risk detected) has no numbered level."""
    level = RISK_LEVEL_MAP.get(bucket)
    return f"Level {level} \u2013 {bucket}" if level else bucket


# ---------------------------------------------------------------------------
# STEP 2-3: RISK ANALYSIS SUMMARY + DASHBOARD
# ---------------------------------------------------------------------------
def render_risk_breakdown(txn):
    """Render the Customer/Transaction/Geographic/Behavioural score bars + rule list + full audit fields."""
    cat_scores = txn.get("category_scores", {})
    st.caption("Overall Risk Score = Customer Risk + Transaction Risk + Geographic Risk + Behavioural Risk")
    cols = st.columns(4)
    for i, cat in enumerate(CATEGORIES):
        with cols[i]:
            st.metric(cat, cat_scores.get(cat, 0))

    with st.container(border=True):
        st.markdown("**Currency & Jurisdiction Audit Trail**")
        oc = txn.get("original_currency", "USD")
        oa = txn.get("original_amount", txn.get("amount"))
        st.markdown(
            f"Original Amount: **{oc} {oa:,.2f}**  |  USD Equivalent: **${txn.get('usd_equivalent', txn.get('amount')):,.2f}**  \n"
            f"FX Rate: 1 {oc} = {txn.get('usd_exchange_rate', 1.0):.6f} USD "
            f"({txn.get('fx_rate_source', 'Fixed')}, {txn.get('fx_rate_timestamp', '') or 'n/a'})  \n"
            f"AML Baseline: **USD**  |  Conversion Status: {txn.get('fx_conversion_status', 'n/a')}"
        )
        country = txn.get("counterparty_country", "")
        classification = st.session_state.country_classifications.get(fatf_reference.normalize_country(country), "Not classified")
        fatf_status = fatf_reference.get_fatf_status(country)
        st.markdown(
            f"Jurisdiction: **{country}**  |  FATF Status: **{fatf_status}**  |  "
            f"Institutional Classification: **{classification}**"
        )

    st.markdown("**AML Rules Triggered**")
    triggered = txn.get("triggered_rules", [])
    if not triggered:
        st.markdown(f"{SEVERITY_ICON['Low']} Customer normally has low-risk activity \u2014 no rules triggered")
    else:
        for r in triggered:
            icon = SEVERITY_ICON.get(r["severity"], "")
            st.markdown(f"{icon} **{r['label']}** ({r['category']}) \u2014 {r['reason']}")


def render_call_for_action_banner(txn):
    """Prominent warning when a transaction involves an active FATF Call for
    Action jurisdiction. Never claims the transaction is illegal - flags it
    for human compliance review per the agent's risk-based-approach design."""
    geo_triggers = [r for r in txn.get("triggered_rules", []) if r["label"] == "FATF High-Risk Jurisdiction \u2014 Call for Action"]
    if not geo_triggers:
        return
    oc = txn.get("original_currency", "USD")
    oa = txn.get("original_amount", txn.get("amount"))
    st.error(
        f"\u26A0\uFE0F **HIGH GEOGRAPHIC RISK \u2014 FATF CALL FOR ACTION**\n\n"
        f"**Country:** {txn.get('counterparty_country', '')}  \n"
        f"**FATF Status:** Call for Action  \n"
        f"**Transaction:** {txn['transaction_id']}  \n"
        f"**Original Amount:** {oc} {oa:,.2f}  \n"
        f"**Original Currency:** {oc}  \n"
        f"**USD Equivalent:** ${txn.get('usd_equivalent', txn.get('amount')):,.2f}  \n"
        f"**Customer Risk Profile:** {txn.get('customer_risk_profile', 'n/a')}  \n"
        f"**AML Rules Triggered:** {'; '.join(r['label'] for r in txn.get('triggered_rules', []))}  \n\n"
        f"**Recommended action:** Enhanced compliance review required according to institutional policy. "
        f"This agent flags the transaction for human compliance review and does not determine that it is illegal."
    )


def render_dashboard(all_txns):
    """Executive KPI cards + charts summarising the whole flagged population (all in USD)."""
    flagged = [t for t in all_txns if t["risk_bucket"] in ("High", "Medium")]
    flagged_amount_usd = sum(t["amount"] for t in flagged)
    avg_score = (sum(t["risk_score"] for t in flagged) / len(flagged)) if flagged else 0
    pct_review = (len(flagged) / len(all_txns) * 100) if all_txns else 0

    k1, k2, k3 = st.columns(3)
    k1.metric("Total value flagged (USD)", f"${flagged_amount_usd:,.0f}")
    k2.metric("Avg. score (flagged)", f"{avg_score:.0f}")
    k3.metric("% requiring review", f"{pct_review:.0f}%")

    st.caption("Risk distribution")
    bucket_counts = pd.Series([t["risk_bucket"] for t in all_txns]).value_counts()
    st.bar_chart(bucket_counts)

    st.caption("Most frequently triggered AML rules (flagged transactions)")
    rule_labels = [r["label"] for t in flagged for r in t.get("triggered_rules", []) if r["weight"] > 0]
    if rule_labels:
        rule_counts = pd.Series(rule_labels).value_counts()
        st.bar_chart(rule_counts)
    else:
        st.caption("No rules triggered.")

    if any(t.get("original_currency", "USD") != "USD" for t in all_txns):
        st.caption("Currency mix in this batch:")
        cur_counts = pd.Series([t.get("original_currency", "USD") for t in all_txns]).value_counts()
        st.bar_chart(cur_counts)


if st.session_state.pipeline_status in ("awaiting_review", "complete"):
    all_txns = (
        st.session_state.pending_transactions
        if st.session_state.pipeline_status == "awaiting_review"
        else st.session_state.final_report
    )
    if not all_txns:
        st.error(
            "\u26A0\uFE0F This case has no transaction data available to display \u2014 it may have been "
            "completed before final report data was being saved. Try re-running the analysis, or if "
            "this is an older case, its report cannot be recovered."
        )
        st.stop()
    total = len(st.session_state.raw_df) if st.session_state.raw_df is not None else len(all_txns)
    # Defensive: all_txns should always be a list of transaction dicts, but
    # never let a malformed entry (e.g. from an unexpected upstream shape)
    # crash the whole page - skip anything that isn't a proper dict rather
    # than raising, and surface a clear warning so it's visible, not silent.
    malformed = [t for t in all_txns if not isinstance(t, dict)]
    if malformed:
        st.error(
            f"\u26A0\uFE0F {len(malformed)} of {len(all_txns)} transaction(s) came back in an unexpected format "
            f"and were skipped from this summary - this points to a bug upstream in the pipeline, not just here."
        )
    valid_txns = [t for t in all_txns if isinstance(t, dict)]
    all_txns = valid_txns  # every downstream use in this block (dashboard, tables, exports) now sees only well-formed entries
    high = sum(1 for t in valid_txns if t.get("risk_bucket") == "High")
    med = sum(1 for t in valid_txns if t.get("risk_bucket") == "Medium")

    st.header("Step 2-3: Agent risk analysis")
    st.caption("All figures below are USD equivalents - the fixed AML baseline currency.")

    if st.session_state.pending_sound_alert:
        alert_ids = st.session_state.pending_sound_alert
        st.session_state.pending_sound_alert = None  # consume immediately - never replays on a later rerun
        st.warning(f"\U0001F6A8 {len(alert_ids)} transaction(s) triggered an AML rule and require review: {', '.join(alert_ids)}")

        high_risk_ids = [t["transaction_id"] for t in valid_txns if t.get("transaction_id") in alert_ids and t.get("risk_bucket") == "High"]
        if high_risk_ids:
            st.error(f"\u26A0\uFE0F **HIGH RISK: {len(high_risk_ids)} transaction(s) require immediate attention: {', '.join(high_risk_ids)}**")

        st.markdown(_alert_tone_html(), unsafe_allow_html=True)

    m1, m2, m3 = st.columns(3)
    m1.metric("Total transactions", total)
    m2.metric(f"\U0001F534 {risk_level_label('High')} risk", high)
    m3.metric(f"\U0001F7E0 {risk_level_label('Medium')} risk", med)

    with st.expander("\U0001F4CA Executive dashboard", expanded=True):
        render_dashboard(all_txns)

    # -----------------------------------------------------------------
    # STEP 4: HUMAN OVERSIGHT CHECKPOINT (graph is paused via interrupt)
    # -----------------------------------------------------------------
    if st.session_state.pipeline_status == "awaiting_review":
        st.header("Step 4: Human Oversight Checkpoint")
        st.info(
            "\u23F8\uFE0F The agent graph is **paused** at the human_review node. It will not "
            "produce Step 5 output until you record a decision for every transaction below. "
            "This agent flags transactions and provides evidence for review - it does not "
            "determine that any transaction is illegal."
        )

        decisions = {}
        for txn in st.session_state.pending_transactions:
            badge = "\u26A0\uFE0F\U0001F534" if txn["risk_bucket"] == "High" else "\U0001F7E0"
            oc = txn.get("original_currency", "USD")
            oa = txn.get("original_amount", txn.get("amount"))
            with st.container(border=True):
                st.markdown(
                    f"{badge} **{txn['transaction_id']}** \u2014 Customer `{txn['customer_id']}` \u2014 "
                    f"{oc} {oa:,.2f} (USD equivalent: ${txn['amount']:,.2f}) "
                    f"\u2014 {txn['date']} \u2014 **Overall risk score: {txn['risk_score']} ({risk_level_label(txn['risk_bucket'])})**"
                )
                render_call_for_action_banner(txn)
                render_risk_breakdown(txn)

                with st.expander("\U0001F4DD Draft SAR narrative"):
                    st.caption("System-composed first draft from this transaction's own facts - no external AI service, no API key. Review and edit before use.")
                    narrative_key = f"sar_narrative_{txn['transaction_id']}"
                    if st.button("Generate draft narrative", key=f"gen_{narrative_key}"):
                        narrative, err = sar_narrative.generate_sar_narrative(txn)
                        st.session_state[narrative_key] = narrative
                    if st.session_state.get(narrative_key):
                        st.text_area("Draft (editable)", value=st.session_state[narrative_key], height=180, key=f"edit_{narrative_key}")

                assigned_officer_id, assigned_officer_name = None, None
                if txn["risk_bucket"] == "High":
                    st.caption("\u2139\uFE0F If escalated to SAR filing, this High-risk transaction will require a second, senior officer's co-signature before the case closes.")
                    eligible = [
                        o for o in auth_db.list_officers_by_roles(list(SECOND_SIGNER_ROLES))
                        if o["officer_id"] != officer["officer_id"]
                    ]
                    route_options = ["(open to any qualifying officer)"] + [f"{o['full_name']} ({o['role']})" for o in eligible]
                    route_choice = st.selectbox(
                        "Route co-signature request to", route_options,
                        key=f"route_{txn['transaction_id']}"
                    )
                    if route_choice != route_options[0]:
                        chosen = eligible[route_options.index(route_choice) - 1]
                        assigned_officer_id, assigned_officer_name = chosen["officer_id"], chosen["full_name"]

                col_a, col_b, col_c = st.columns([1, 1, 2])
                with col_a:
                    status = st.selectbox(
                        "Decision",
                        ["Pending", "Approve (false positive)", "Escalate to SAR filing", "Dismiss - insufficient grounds"],
                        key=f"decision_{txn['transaction_id']}"
                    )
                with col_b:
                    reviewer = officer["full_name"]  # never manually typed - attached from the authenticated session
                    st.markdown(f"**Reviewer:**  \n{reviewer}")
                with col_c:
                    notes = st.text_input("Notes (optional)", key=f"notes_{txn['transaction_id']}")

                decisions[txn["transaction_id"]] = {
                    "status": status, "reviewer": reviewer, "notes": notes,
                    "assigned_officer_id": assigned_officer_id, "assigned_officer_name": assigned_officer_name,
                }

        still_pending = sum(1 for d in decisions.values() if d["status"] == "Pending")
        if still_pending > 0:
            st.warning(f"\u26A0\uFE0F {still_pending} transaction(s) still marked Pending. The agent will remain paused until every transaction has a decision.")

        # Autosave progress (every transaction's current decision + notes)
        # on every rerun - i.e. every time the officer changes a decision
        # dropdown for ANY transaction, the full current state of ALL
        # transactions is re-persisted, not just the one just touched. This
        # does NOT sign/complete the case, only checkpoints where the
        # officer currently stands.
        case_store.save_case(
            st.session_state.case_id, officer["officer_id"],
            officer_notes_json={tid: d["notes"] for tid, d in decisions.items()},
            review_state_json=decisions,
            workflow_node="awaiting_review", status="in_progress",
        )
        reviewed_count = sum(1 for d in decisions.values() if d["status"] != "Pending")
        save_col1, save_col2 = st.columns([3, 1])
        with save_col1:
            st.caption(f"\U0001F4BE Progress auto-saved \u2014 {reviewed_count}/{len(decisions)} transaction(s) have a recorded decision so far.")
        with save_col2:
            if st.button("\U0001F4BE Save progress now"):
                st.success("Saved.")

        if st.button("\u2705 CONFIRM & SIGN DECISION", type="primary", disabled=(still_pending > 0)):
            reviewed_at = zim_now_str("%Y-%m-%d %H:%M:%S")
            for txn_id, d in decisions.items():
                d["reviewed_at"] = reviewed_at
            with st.spinner("Resuming agent graph and generating final report..."):
                # `restore` lets this work even after an app restart wiped the in-memory
                # checkpoint: the paused review is rebuilt from the saved case first.
                result = resume_pipeline(
                    graph, decisions, st.session_state.thread_id,
                    restore={
                        "transactions": st.session_state.raw_df.to_dict("records") if st.session_state.raw_df is not None else [],
                        "rules_config": st.session_state.rules_config,
                        "fx_rates": st.session_state.fx_rates,
                        "fx_sources": st.session_state.fx_sources,
                        "case_id": st.session_state.case_id,
                    },
                )
            if result["status"] == "incomplete_reviews":
                st.error(f"Every flagged transaction needs a decision first. Still missing: {', '.join(result['missing'])}")
                st.stop()
            elif result["status"] != "complete":
                st.error(f"The agent could not be resumed ({result.get('status')}: {result.get('message', result.get('missing_currencies', ''))}). "
                         f"Your decisions are saved - re-open the case and try again.")
                st.stop()
            for txn_id, d in decisions.items():
                st.session_state.audit_trail.append({
                    "transaction_id": txn_id, "status": d["status"],
                    "reviewer": d["reviewer"], "notes": d["notes"], "reviewed_at": reviewed_at,
                })
            st.session_state.pipeline_status = "complete"
            st.session_state.final_report = result["final_report"]

            # Keep the SAR narrative exactly as the officer left it, so the SAR
            # filing package contains what was reviewed - not a fresh template.
            for _t in st.session_state.final_report:
                _nk = f"sar_narrative_{_t['transaction_id']}"
                _text = st.session_state.get(f"edit_{_nk}") or st.session_state.get(_nk)
                if _text:
                    _t["sar_narrative"] = _text

            # CRITICAL: persist the final report NOW, before any branch
            # below locks the case (mark_case_completed / submit_for_cosign
            # both eventually set status away from 'in_progress', after
            # which save_case() refuses further writes). Without this, the
            # database's final_report_json stays None forever for this
            # case - which is exactly what caused every "NoneType is not
            # iterable" / "KeyError: transaction_id" crash whenever this
            # case was later reloaded (e.g. via "recently completed" or a
            # co-signer's session) - the case's OWN session had the data
            # in memory, but nothing else ever would.
            case_store.save_case(st.session_state.case_id, officer["officer_id"], final_report_json=result["final_report"])

            # Two-person sign-off (maker-checker): a High-risk transaction
            # escalated to SAR filing does NOT complete the case on this
            # officer's signature alone - it requires a second, different,
            # senior officer to co-sign (see case_store.submit_for_cosign /
            # record_second_signature). Every other decision in this batch
            # still completes normally.
            txn_by_id = {t["transaction_id"]: t for t in st.session_state.pending_transactions if isinstance(t, dict)}
            needs_cosign = {
                tid: d for tid, d in decisions.items()
                if d["status"] == "Escalate to SAR filing" and txn_by_id.get(tid, {}).get("risk_bucket") == "High"
            }

            if needs_cosign:
                cosign_requirements = {
                    tid: {
                        "risk_bucket": "High",
                        "decision": decisions[tid]["status"],
                        "amount_usd": txn_by_id[tid]["amount"],
                        "assigned_officer_id": decisions[tid].get("assigned_officer_id"),
                        "assigned_officer_name": decisions[tid].get("assigned_officer_name"),
                    }
                    for tid in needs_cosign
                }
                case_store.submit_for_cosign(
                    st.session_state.case_id, officer["officer_id"], officer["full_name"], officer["role"],
                    cosign_requirements
                )
                st.warning(
                    f"\U0001F58A\uFE0F {len(needs_cosign)} High-risk transaction(s) escalated to SAR filing require "
                    f"a second, senior officer's co-signature. This case will remain open until that "
                    f"co-signature is recorded - your decision and notes are saved."
                )
            else:
                # No co-signature required - locks the case exactly as
                # before (case_store.save_case() refuses any further edit
                # once status='completed'), with one audit_log entry per
                # decision, each attributed to the authenticated officer.
                for txn_id, d in decisions.items():
                    case_store.mark_case_completed(
                        st.session_state.case_id, officer["officer_id"], officer["full_name"],
                        decision_summary=f"{txn_id}: {d['status']}"
                    )
            st.rerun()

    # -----------------------------------------------------------------
    # STEP 5: OUTPUT
    # -----------------------------------------------------------------
    if st.session_state.pipeline_status == "complete":
        st.header("Step 5: Output - Compliance report")
        st.success("\u2705 Agent graph reached the output node \u2014 all flagged transactions have a recorded human decision.")

        if st.session_state.case_id:
            case_status = case_store.load_case(st.session_state.case_id)
            if case_status and case_status["status"] == "pending_cosign":
                st.warning(
                    "\U0001F58A\uFE0F This case is NOT yet closed - one or more High-risk escalations here "
                    "require a second, senior officer's co-signature. The report below reflects the AML "
                    "pipeline's output; the case itself remains open in the audit trail until co-signed."
                )
            elif case_status and case_status["status"] == "completed":
                st.caption("\u2705 This case is fully closed - all required signature(s) have been recorded.")

                cosign = case_status.get("cosign") or {}
                fully_signed = {
                    tid: e for tid, e in cosign.items()
                    if e.get("decision") == "Escalate to SAR filing" and e.get("second_officer_id")
                }
                # Only the officer who actually provided the SECOND
                # signature (the co-signer) may generate the filing
                # package - not the original escalating officer, and not
                # any other officer who happens to view this report.
                my_cosigned = {
                    tid: e for tid, e in fully_signed.items()
                    if e.get("second_officer_id") == officer["officer_id"]
                }
                if fully_signed and not my_cosigned:
                    st.info(
                        f"\U0001F4C4 {len(fully_signed)} transaction(s) are fully signed off and ready for SAR "
                        f"filing. Only the co-signing officer ({', '.join(sorted({e['second_officer_name'] for e in fully_signed.values()}))}) "
                        f"can generate the filing report."
                    )
                elif my_cosigned:
                    st.markdown(f"**{len(my_cosigned)} transaction(s) you co-signed are ready for SAR filing.**")
                    if st.button("\U0001F4C4 Generate SAR Filing Report (Word, for FIU)"):
                        with st.spinner("Building SAR filing package..."):
                            sar_tmp_path = os.path.join(tempfile.gettempdir(), "sar_filing_report.docx")
                            # Only this officer's own co-signed transactions go into
                            # the package they generate - a case with transactions
                            # co-signed by different officers never lets one of them
                            # produce a filing package for someone else's signature.
                            case_for_filing = dict(case_status)
                            case_for_filing["cosign"] = my_cosigned
                            result_path, sar_err = sar_filing_report.build_sar_filing_docx(case_for_filing, sar_tmp_path)
                        if sar_err:
                            st.error(sar_err)
                        else:
                            with open(result_path, "rb") as f:
                                sar_docx_bytes = f.read()
                            st.download_button(
                                "\u2B07 Download SAR Filing Report (Word, for submission to FIU)",
                                data=sar_docx_bytes,
                                file_name=f"SAR_filing_{st.session_state.case_id}_{zim_now_str('%Y%m%d_%H%M')}.docx",
                                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            )

        report_df = pd.DataFrame(st.session_state.final_report)
        if "case_reference" not in report_df.columns:
            report_df["case_reference"] = ""
        # Defensive fallback: if this report came from a stale cached agent
        # graph (e.g. a hot-reload that didn't rebuild the compiled
        # LangGraph object) predating currency normalization, these columns
        # could be missing. Fill them rather than crash, and surface a clear
        # warning so the officer knows to reboot the app for a clean run.
        fx_audit_defaults = {
            "original_currency": "USD", "original_amount": report_df.get("amount", 0),
            "usd_exchange_rate": 1.0, "fx_rate_source": "Unknown", "fx_rate_timestamp": "",
        }
        missing_fx_cols = [c for c in fx_audit_defaults if c not in report_df.columns]
        if missing_fx_cols:
            st.warning(
                f"\u26A0\uFE0F This report is missing expected currency-audit fields ({', '.join(missing_fx_cols)}). "
                "This usually means the app is running a stale cached session - please reboot the app "
                "(Manage app \u2192 Reboot) and re-run the analysis for full auditability."
            )
            for col, default in fx_audit_defaults.items():
                if col not in report_df.columns:
                    report_df[col] = default

        if "risk_bucket" in report_df.columns:
            report_df["risk_level"] = report_df["risk_bucket"].map(RISK_LEVEL_MAP)

        display_cols = [
            "transaction_id", "customer_id", "original_currency", "original_amount",
            "amount", "usd_exchange_rate", "fx_rate_source", "date",
            "risk_level", "risk_bucket", "risk_score", "case_reference", "flag_reasons",
            "review_status", "reviewed_by", "reviewer_notes",
        ]
        # Final safety net: even after the fillna pass above, only ever
        # select columns that actually exist right now - this can never
        # raise a KeyError regardless of what produced report_df.
        display_cols = [c for c in display_cols if c in report_df.columns]
        st.dataframe(
            report_df[display_cols].rename(columns={"amount": "usd_equivalent"}),
            use_container_width=True
        )
        st.caption(
            "original_amount/original_currency are the values exactly as uploaded (never modified). "
            "usd_equivalent is what every AML rule and threshold was evaluated against."
        )

        with st.expander("View full risk breakdown for a transaction"):
            txn_id = st.selectbox("Select transaction", report_df["transaction_id"].tolist())
            selected = next(t for t in st.session_state.final_report if isinstance(t, dict) and t["transaction_id"] == txn_id)
            render_call_for_action_banner(selected)
            render_risk_breakdown(selected)

        with st.expander("\U0001F50D Customer transaction history"):
            customer_ids = sorted(report_df["customer_id"].unique().tolist())
            selected_customer = st.selectbox("Select customer", customer_ids)
            cust_df = report_df[report_df["customer_id"] == selected_customer].sort_values("date")
            st.dataframe(
                cust_df[["transaction_id", "date", "original_currency", "original_amount", "amount", "risk_bucket", "risk_score", "review_status"]].rename(columns={"amount": "usd_equivalent"}),
                use_container_width=True
            )
            if len(cust_df) > 1:
                chart_df = cust_df[["date", "amount", "risk_score"]].set_index("date")
                c1, c2 = st.columns(2)
                with c1:
                    st.caption("USD equivalent over time")
                    st.line_chart(chart_df["amount"])
                with c2:
                    st.caption("Risk score over time")
                    st.line_chart(chart_df["risk_score"])
            else:
                st.caption("Only one transaction on record for this customer.")

        audit_records = case_store.get_audit_trail(st.session_state.case_id) if st.session_state.case_id else []
        if audit_records:
            with st.expander("\U0001F4CB Timestamped audit trail (persistent)"):
                audit_df = pd.DataFrame(audit_records)
                st.dataframe(audit_df, use_container_width=True)
                st.caption("Sourced from persistent storage, not session memory \u2014 survives a crash or restart.")
                st.download_button(
                    "\u2B07 Download audit trail (CSV)",
                    data=audit_df.to_csv(index=False).encode("utf-8"),
                    file_name=f"aml_audit_trail_{zim_now_str('%Y%m%d_%H%M')}.csv",
                    mime="text/csv",
                )

        dl1, dl2, dl3 = st.columns(3)
        with dl1:
            if st.button("\U0001F4C4 Generate escalation report (Word)", type="primary"):
                with st.spinner("Building escalation report..."):
                    esc_tmp_path = os.path.join(tempfile.gettempdir(), "escalation_report.docx")
                    esc_path, esc_err = escalation_report.build_escalation_report_docx(
                        st.session_state.final_report, st.session_state.case_id or "N/A", esc_tmp_path
                    )
                if esc_err:
                    st.warning(esc_err)
                else:
                    with open(esc_path, "rb") as f:
                        esc_bytes = f.read()
                    st.download_button(
                        "\u2B07 Download escalation report (Word)",
                        data=esc_bytes,
                        file_name=f"escalated_transactions_{st.session_state.case_id or 'report'}_{zim_now_str('%Y%m%d_%H%M')}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
        with dl2:
            if st.button("\U0001F4CA Generate Excel report"):
                with st.spinner("Building Excel workbook..."):
                    excel_buf = BytesIO()
                    with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                        report_df[display_cols].rename(columns={"amount": "usd_equivalent"}).to_excel(
                            writer, sheet_name="Compliance Report", index=False
                        )
                        if st.session_state.audit_trail:
                            pd.DataFrame(st.session_state.audit_trail).to_excel(
                                writer, sheet_name="Audit Trail", index=False
                            )
                    excel_bytes = excel_buf.getvalue()
                st.download_button(
                    "\u2B07 Download report (Excel)",
                    data=excel_bytes,
                    file_name=f"aml_compliance_report_{zim_now_str('%Y%m%d_%H%M')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
        with dl3:
            if st.button("\U0001F4C4 Generate PDF report"):
                with st.spinner("Building PDF..."):
                    tmp_path = os.path.join(tempfile.gettempdir(), "aml_compliance_report.pdf")
                    build_pdf(st.session_state.final_report, st.session_state.rules_config, tmp_path)
                    with open(tmp_path, "rb") as f:
                        pdf_bytes = f.read()
                st.download_button(
                    "\u2B07 Download report (PDF)",
                    data=pdf_bytes,
                    file_name=f"aml_compliance_report_{zim_now_str('%Y%m%d_%H%M')}.pdf",
                    mime="application/pdf",
                )

st.divider()
st.caption(
    "Educational prototype using simulated data only. Not connected to any live "
    "banking system. Built for HBF2212 - Artificial Intelligence in Finance."
)
