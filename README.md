# AML/KYC Compliance Flagging Agent

**Course:** HBF2212 - Artificial Intelligence in Finance
**Project:** Project 2 - AI Agent for a finance business problem

## 1. Business problem

Financial institutions (banks, mobile money operators, remittance firms) are
legally required to monitor customer transactions for money-laundering red
flags under AML/CFT regulation (e.g. RBZ's AML/CFT guidelines in Zimbabwe,
FATF recommendations globally). Manual review of every transaction does not
scale, and compliance teams are often left triaging thousands of transactions
against a checklist of red flags under time pressure. Under-detection risks
regulatory sanction; over-flagging wastes scarce compliance officer time.

This agent automates the **first-pass detection and triage** of suspicious
transactions, while keeping a human compliance officer as the final decision
maker - it is a decision-support agent, not an autonomous reporting system.

## 2. Agent architecture

The agent is orchestrated as an explicit **LangGraph state graph**
(`agent_graph.py`), not a linear script:

```
START -> normalize -> analyse -> human_review (interrupt) -> output -> END
```

- **normalize** - converts every transaction to its USD equivalent
  (`fx_normalize.py`) before any rule runs. USD is the fixed AML baseline.
- **analyse** - runs the rules engine and produces a risk score per
  transaction, decomposed into four categories (see section 3).
- **human_review** - calls LangGraph's `interrupt()`, which pauses graph
  execution. The graph only continues when it is resumed with a
  `Command(resume=...)` holding a real decision for **every** Medium/High
  transaction: `resume_pipeline()` checks this before resuming, and the node
  itself raises `IncompleteReviewError` as a backstop. Resuming with missing
  or "Pending" decisions is refused - this is enforced in the graph, not only
  by a disabled button in the UI.
- **output** - merges the decisions into the final, exportable report and
  assigns a SAR reference per escalated transaction (unique per case, e.g.
  `SAR-2026-00003-01`).

No LLM call is required for the graph to run - "agent" here refers to the
autonomous, stateful, multi-step orchestration of the compliance workflow.

**Surviving a restart:** the LangGraph checkpointer is in-memory, but each case
is also persisted in SQLite (`case_store.py`). If the server restarts mid-review,
`resume_pipeline(..., restore=...)` re-runs the pipeline from the saved case to
rebuild the paused state and then resumes it, so the officer's saved decisions
are not lost.

## 3. Risk scoring model

Every transaction receives an **Overall Risk Score** that is the sum of
four category scores, mirroring how a real banking AML system decomposes
risk:

```
Overall Risk Score = Customer Risk + Transaction Risk
                      + Geographic Risk + Behavioural Risk
```

| Category | What it captures | Rules in this category |
|---|---|---|
| **Customer Risk** | Existing KYC classification | Elevated KYC risk profile |
| **Transaction Risk** | Characteristics of this transaction | Structuring (just under the threshold), round-number amount |
| **Geographic Risk** | Counterparty jurisdiction | Institution-classified high-risk country (FATF status shown alongside, never auto-applied) |
| **Behavioural Risk** | Deviation from the customer's own pattern | Rapid fund movement, velocity deviation |

Each triggered rule is shown in the UI with a severity indicator
(High / Medium / Low) and a plain-English reason.

## 4. What the agent does (pipeline)

1. **Read** - ingest a CSV (uploaded, or the bundled sample). The upload is
   validated first (`input_validation.py`): duplicate/blank transaction IDs,
   non-numeric or non-positive amounts, bad dates and unsupported currencies
   block the run with a clear message.
2. **Normalize** - every amount is converted to USD with a live or manually
   overridden rate. The original amount/currency are always preserved. A manual
   override requires a reason and is written to the case audit trail.
3. **Analyse** - six explainable rules across the four risk categories.
4. **Decide/flag** - buckets: None / Low / Medium / High.
5. **Human oversight checkpoint** - every Medium/High transaction needs a
   decision (Approve as false positive / Escalate to SAR filing / Dismiss).
   **No transaction is ever auto-reported by the agent.**
6. **Two-person sign-off (maker-checker)** - a High-risk transaction escalated
   to SAR filing needs a second, different, senior officer to co-sign (or
   override) before the case completes.
7. **Output** - reviewed compliance report (CSV/PDF), escalation hand-off (Word)
   and, once co-signed, the SAR filing package (Word) using the narrative
   exactly as the reviewing officer left it.

## 5. Repository structure

```
aml-agent/
├── app.py                          # Streamlit UI - drives the agent graph
├── agent_graph.py                  # LangGraph orchestration (normalize -> analyse -> human_review -> output)
├── rules_engine.py                 # Rules + risk-category scoring
├── fx_normalize.py                 # USD normalization (live rate or manual override)
├── input_validation.py             # Upload checks run before the agent starts
├── fatf_reference.py               # FATF Call-for-Action / Increased-Monitoring lists + country aliases
├── countries_list.py               # Selectable jurisdictions
├── regulatory_watch.py             # Zimbabwe AML/CFT framework + live RBZ guideline check
├── auth_db.py                      # Officer accounts (PBKDF2, lockout, senior-role invite)
├── case_store.py                   # SQLite case storage, audit log, two-person sign-off
├── pdf_report.py                   # PDF compliance report
├── sar_narrative.py                # Draft SAR narrative (local template, no API)
├── sar_filing_report.py            # SAR filing package (Word)
├── escalation_report.py            # Escalation hand-off (Word)
├── audio_alert.py                  # Optional audible alert tone
├── tz_utils.py                     # Africa/Harare timestamps
├── sample_transactions.csv         # Simulated dataset
├── test_agent.py                   # FX / geography / rules tests
├── test_workflow.py                # Case store, auth, FATF, validation, graph tests
├── AML_KYC_Agent_Walkthrough.ipynb # Colab walkthrough
├── requirements.txt
├── .streamlit/secrets.toml.example # Template (incl. SENIOR_INVITE_CODE)
├── .gitignore
└── README.md
```

## 6. Zimbabwe AML/CFT regulatory grounding

The rules engine's design is grounded in Zimbabwe's actual AML/CFT
framework (see `regulatory_watch.py` for full detail and source links):

- **Money Laundering and Proceeds of Crime Act [Chapter 9:24]** - the
  primary legislation.
- **AML/CFT/CPF Guideline No: 01-2025/BSSFS (June 2025)** - the RBZ's
  current governing guideline for banks, requiring a risk-based approach,
  at-least-annual enterprise-wide risk assessment, and ongoing
  transaction monitoring - the same principles this agent implements.
- **Financial Intelligence Unit (FIU) Zimbabwe** - issues binding sector
  guidelines and receives Suspicious Transaction Reports (STRs).
- **Statutory Instrument 99 of 2026** - extended AML/CFT oversight to
  virtual asset service providers (VASPs).
- **FATF Recommendations** - inform the risk-based approach and
  high-risk-jurisdiction concept used in this agent's Geographic Risk
  category.

The app includes an **"AML/CFT Regulatory Guidelines (Zimbabwe)"**
expander summarising this framework, plus an optional, user-triggered
**live check** against the RBZ's public Bank Supervision Guidelines page
(`regulatory_watch.check_for_updates()`). This is a genuine live fetch -
not a simulation - that compares the guideline titles currently published
on the RBZ site against a bundled snapshot, flagging anything new or
renamed for manual review. It never runs automatically, never blocks the
core agent pipeline, and fails gracefully (with a clear message rather
than a crash) if the RBZ site is unreachable or its structure changes.
**This check is informational only** - it detects title changes, it does
not read, summarise, or interpret legal text, and it is not a substitute
for the compliance officer's own regulatory monitoring obligations or for
consulting the source documents directly.

## 7. Running locally

```bash
git clone <your-repo-url>
cd aml-agent
python -m venv .venv
source .venv/bin/activate        # Windows (Git Bash): source .venv/Scripts/activate
pip install -r requirements.txt
cp .streamlit/secrets.toml.example .streamlit/secrets.toml   # then edit SENIOR_INVITE_CODE
streamlit run app.py
```

Then open the local URL Streamlit prints (usually http://localhost:8501).

Run the tests:

```bash
python3 test_agent.py
python3 test_workflow.py
```

**First-time setup of accounts:** anyone can register a plain *Compliance
Officer*. *Senior Compliance Officer* and *Compliance Manager* (the only roles
that can co-sign High-risk escalations) need the administrator invite code from
`SENIOR_INVITE_CODE`. To demo the maker-checker flow, register one officer, then
register a second account with a senior role using the invite code.

Click **"Use sample data instead"** to try it immediately, or upload your own
CSV with these columns:

| column | description |
|---|---|
| transaction_id | unique transaction reference (duplicates are rejected) |
| customer_id | unique customer reference |
| date | transaction date/time |
| amount | transaction amount in `currency` (must be > 0) |
| currency | optional: USD / ZAR / ZWG (ZiG accepted); blank or missing = USD |
| counterparty_country | country of the receiving/sending party |
| transaction_type | e.g. wire_transfer, cash_deposit, mobile_money |
| customer_risk_profile | Low / Medium / High (from existing KYC records) |

## 8. Deploying to Streamlit Community Cloud

1. Push this repository to GitHub (public or accessible to your grader). Check
   that no `*.db` file or `secrets.toml` is committed (`.gitignore` covers both).
2. Go to [share.streamlit.io](https://share.streamlit.io), sign in, and click
   "New app". Select this repository, branch `main`, file `app.py`.
3. In **Advanced settings**, choose a Python version you have tested on, and
   paste your secrets (see `.streamlit/secrets.toml.example`) - at minimum
   `SENIOR_INVITE_CODE`.
4. Deploy. Note the SQLite files live on the container's disk and can be reset
   by a redeploy/recycle on the free tier (see Limitations).

## 9. Data and security notes

- All data used for testing/demo is **synthetically generated**; no real
  customer or client data is used. The app does not connect to any banking system.
- Passwords and security answers are hashed with PBKDF2-HMAC-SHA256 (600,000
  iterations, per-user salt). Accounts lock for 15 minutes after 5 failed
  sign-in or reset attempts. Password reset does not reveal whether an account
  exists. Officer records held in the session never include hashes.
- Signing out clears the entire session, so the next officer cannot see the
  previous officer's data.
- The database files are git-ignored; no API keys or credentials are committed.

## 10. Limitations

- Rules are threshold-based and illustrative, not calibrated against a real
  institution's history or a regulator-approved policy.
- The structuring rule looks at **single** transactions just under the
  threshold. It does not yet aggregate several smaller transactions by the same
  customer over a window (classic smurfing); the rapid-movement rule only
  partially covers that.
- No entity-resolution/network analysis across related accounts.
- SQLite on Streamlit Community Cloud is not guaranteed to survive a redeploy;
  production would use a persistent database. The security-question reset is a
  convenience for a prototype, not a production-grade recovery mechanism.
- The audit log is append-only by convention (the app never edits or deletes
  rows) but is not cryptographically tamper-evident.
- The FATF lists are a bundled snapshot (verified 3 Dec 2026 against the 30
  October 2026 Plenary). FATF publishes updates around February, June and
  October; update `fatf_reference.py` after each one.
- The live RBZ regulatory check depends on the RBZ website's structure and
  availability and may be blocked from a cloud host; a failed check must not be
  read as "no regulatory changes" - always verify at the official RBZ/FIU sites.
- Intended as an educational prototype, not a production compliance system.

## 11. Human oversight checkpoint

This is the core control built into the agent's architecture. The rules engine
only ever *proposes* a risk classification; LangGraph's `interrupt()` pauses
execution at `human_review` until a compliance officer supplies a decision for
every Medium/High risk transaction. The app warns while any decision is
pending and keeps **CONFIRM & SIGN DECISION** disabled; independently of the UI,
the graph refuses to resume with missing decisions. High-risk SAR escalations
additionally need a second, different, senior officer's signature.
