"""
test_workflow.py
----------------
Tests for the parts of the app the original test_agent.py did not cover:
case storage (ownership, ID reuse, maker-checker), authentication (lockout,
senior-role invite, secret leakage), FATF refresh logic, upload validation
and - when langgraph is installed - the human-review interrupt/resume flow.

Run:  python3 test_workflow.py      (or: pytest test_workflow.py -v)
"""
import os
import sys
import tempfile
import time

_tmp = tempfile.mkdtemp()
os.environ["AML_AGENT_DB_PATH"] = os.path.join(_tmp, "test.db")

import pandas as pd  # noqa: E402
import auth_db  # noqa: E402
import case_store  # noqa: E402
import fatf_reference  # noqa: E402
import input_validation  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    assert cond, f"{name} {detail}"
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" - {detail}" if detail and not cond else ""))


auth_db.init_auth_db()
case_store.init_case_db()


# ------------------------------- case_store --------------------------------
def test_case_id_not_reused_and_no_overwrite():
    ids = []
    for off in ["A", "B", "A"]:
        cid = case_store.generate_case_id()
        ok, _ = case_store.save_case(cid, off, transactions_json=[{"who": off}], status="in_progress")
        ids.append((cid, off, ok))
    check("case ids: three cases created", all(x[2] for x in ids))
    case_store.delete_case(ids[0][0], "A", "A")
    new_id = case_store.generate_case_id()
    check("case ids: a deleted case's ID is never reissued", new_id not in [i[0] for i in ids])
    ok, _ = case_store.save_case(ids[2][0], "B", transactions_json=[{"who": "B-evil"}])
    check("case ids: another officer cannot overwrite an existing case", not ok)
    check("case ids: original data intact", case_store.load_case(ids[2][0])["transactions"] == [{"who": "A"}])


def test_cosign_rules():
    cid = case_store.generate_case_id()
    case_store.save_case(cid, "maker", transactions_json=[], final_report_json=[{"transaction_id": "T1"}],
                         status="in_progress")
    case_store.submit_for_cosign(cid, "maker", "Maker", "Compliance Officer",
                                {"T1": {"decision": "Escalate to SAR filing", "risk_bucket": "High"}})
    ok, _ = case_store.save_case(cid, "maker", status="in_progress", workflow_node="awaiting_review")
    check("cosign: pending case cannot be reverted to in_progress", not ok)
    ok, _ = case_store.record_second_signature(cid, "T1", "maker", "Maker", "Compliance Manager")
    check("cosign: escalating officer cannot co-sign own case", not ok)
    ok, _ = case_store.record_second_signature(cid, "T1", "junior", "Junior", "Compliance Officer")
    check("cosign: non-senior role cannot co-sign", not ok)
    ok, _ = case_store.record_second_signature(cid, "T1", "boss", "Boss", "Compliance Manager")
    check("cosign: a different senior officer can co-sign", ok)
    check("cosign: case completes", case_store.load_case(cid)["status"] == "completed")
    ok, _ = case_store.save_case(cid, "maker", transactions_json=[{"x": 1}])
    check("cosign: completed case is locked", not ok)


# -------------------------------- auth_db ----------------------------------
def test_auth():
    ok, _ = auth_db.register_officer("Jun Ior", "junior1", "j@x.com", "password123", "Compliance Officer",
                                     "What city were you born in?", "Harare")
    check("auth: junior registration works", ok)
    ok, _ = auth_db.register_officer("Sen Ior", "senior1", "s@x.com", "password123", "Compliance Manager",
                                     expected_invite_code="SECRET")
    check("auth: senior role refused without invite code", not ok)
    ok, _ = auth_db.register_officer("Sen Ior", "senior1", "s@x.com", "password123", "Compliance Manager",
                                     invite_code="SECRET", expected_invite_code=None)
    check("auth: senior role refused when no admin code is configured", not ok)
    ok, _ = auth_db.register_officer("Sen Ior", "senior1", "s@x.com", "password123", "Compliance Manager",
                                     invite_code="SECRET", expected_invite_code="SECRET")
    check("auth: senior role accepted with the right invite code", ok)
    ok, _ = auth_db.register_officer("Bad Id", "x@y.com", "b@x.com", "password123", "Compliance Officer")
    check("auth: officer_id containing '@' is rejected", not ok)

    officer = auth_db.verify_login("junior1", "password123")
    check("auth: valid login works", officer is not None)
    leaked = {"password_hash", "salt", "security_answer_hash", "security_answer_salt"} & set(officer or {})
    check("auth: session officer dict has no hashes/salts", not leaked, str(leaked))

    q = auth_db.get_security_question("does-not-exist")
    check("auth: reset shows a decoy question for unknown accounts", q in auth_db.SECURITY_QUESTIONS)
    ok, msg_unknown = auth_db.reset_password("does-not-exist", "x", "newpassword1")
    ok2, msg_wrong = auth_db.reset_password("junior1", "wrong", "newpassword1")
    check("auth: unknown/wrong-answer reset failures look identical", (not ok) and (not ok2) and msg_unknown == msg_wrong)

    for _ in range(auth_db.MAX_FAILED_ATTEMPTS):
        auth_db.verify_login("senior1", "wrong-password")
    check("auth: account locks after repeated failures", auth_db.lockout_remaining("senior1") > 0)
    check("auth: correct password refused while locked", auth_db.verify_login("senior1", "password123") is None)


def test_legacy_hash_upgrade():
    import hashlib, secrets, sqlite3
    salt = secrets.token_bytes(16)
    legacy = hashlib.pbkdf2_hmac("sha256", b"oldpassword1", salt, 200_000).hex()
    with auth_db.get_conn() as conn:
        conn.execute("INSERT INTO officers (officer_id, full_name, email, password_hash, salt, role, created_at) "
                     "VALUES ('legacy1','Leg Acy','l@x.com',?,?, 'Compliance Officer','2026-01-01')", (legacy, salt.hex()))
    check("auth: legacy 200k hash still verifies", auth_db.verify_login("legacy1", "oldpassword1") is not None)
    with auth_db.get_conn() as conn:
        stored = conn.execute("SELECT password_hash FROM officers WHERE officer_id='legacy1'").fetchone()[0]
    check("auth: legacy hash upgraded to current work factor", stored.startswith(f"pbkdf2_sha256${auth_db.PBKDF2_ITERATIONS}$"))


# ----------------------------- fatf / validation ---------------------------
def test_fatf_and_validation():
    check("fatf: publication date recognised in FATF's wording",
          fatf_reference._publication_date_present("<h1>Outcomes ... 30 October 2026</h1>"))
    check("fatf: stale date is not recognised", not fatf_reference._publication_date_present("19 June 2026"))
    check("fatf: USA resolves to united states", fatf_reference.normalize_country("USA") == "united states")
    check("fatf: normalize_country is NaN-safe", fatf_reference.normalize_country(float("nan")) == "")
    removed = {"Bulgaria", "Ivory Coast", "DR Congo", "Monaco"}
    check("fatf: October 2026 removals applied", not (removed & set(fatf_reference.FATF_INCREASED_MONITORING)))
    check("fatf: grey list has 18 entries", len(fatf_reference.FATF_INCREASED_MONITORING) == 18)

    good = pd.DataFrame([{"transaction_id": "A", "customer_id": "C", "date": "2026-01-01", "amount": 5,
                          "currency": "USD", "counterparty_country": "Kenya", "transaction_type": "wire",
                          "customer_risk_profile": "Low"}])
    check("validation: clean file passes", input_validation.validate_transactions(good)[0] == [])
    bad = pd.concat([good, good.assign(amount=-1)], ignore_index=True)
    errs, _ = input_validation.validate_transactions(bad)
    check("validation: duplicate IDs and negative amount are errors", len(errs) == 2, str(errs))


# --------------------------------- agent graph -----------------------------
def test_agent_graph():
    try:
        import langgraph  # noqa: F401
    except ImportError:
        print("[SKIP] agent_graph tests need langgraph (pip install -r requirements.txt)")
        return
    import agent_graph
    df = pd.read_csv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_transactions.csv"))
    rates = {"USD": 1.0, "ZWG": 1 / 27, "ZAR": 1 / 18}
    src = {k: {"source": "Manual Override", "timestamp": ""} for k in rates}
    kw = dict(rules_config={}, fx_rates=rates, fx_sources=src, case_id="AML-2026-00007")
    g = agent_graph.build_agent_graph()
    r = agent_graph.run_pipeline(g, df.to_dict("records"), "t1", **kw)
    check("graph: pauses for human review", r["status"] == "awaiting_review")
    r2 = agent_graph.resume_pipeline(g, {}, "t1")
    check("graph: resume with no decisions is refused", r2["status"] == "incomplete_reviews")
    decisions = {t["transaction_id"]: {"status": "Escalate to SAR filing", "reviewer": "x", "notes": ""}
                 for t in r["pending_transactions"]}
    # Simulate an app restart: brand-new graph, empty in-memory checkpointer
    g2 = agent_graph.build_agent_graph()
    check("graph: no checkpoint without restore data", agent_graph.resume_pipeline(g2, decisions, "t1")["status"] == "no_checkpoint")
    done = agent_graph.resume_pipeline(g2, decisions, "t1", restore=dict(transactions=df.to_dict("records"), **kw))
    check("graph: resumes after a restart via restore", done["status"] == "complete")
    refs = [t["case_reference"] for t in done["final_report"] if t["case_reference"]]
    check("graph: SAR references are unique and tied to the case",
          len(refs) == len(set(refs)) and all(x.startswith("SAR-2026-00007-") for x in refs), str(refs))


if __name__ == "__main__":
    for fn in [test_case_id_not_reused_and_no_overwrite, test_cosign_rules, test_auth,
               test_legacy_hash_upgrade, test_fatf_and_validation, test_agent_graph]:
        fn()
    print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed")
    sys.exit(0 if all(results) else 1)
