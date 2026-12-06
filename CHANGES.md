# What changed in this version (review follow-up)

## Security / data protection
| Area | Fix |
|---|---|
| app.py sign-out | Now clears the entire session (uploads, results, decisions, FX) so the next officer cannot see the previous officer's data |
| .gitignore | Was named `_gitignore` and did not exclude databases. Now `.gitignore`, excludes `*.db`/`*.sqlite`, generated reports, secrets |
| Roles | Senior roles (the co-signers) need an administrator invite code (`SENIOR_INVITE_CODE`); nobody can self-register into the second-signer role |
| auth_db.py | PBKDF2 600k iterations (legacy hashes still work and upgrade on login); lockout after 5 failures (login and reset); reset no longer reveals which accounts exist; officer dict no longer carries security-answer hashes; officer_id/email validated (no `@` in IDs); equalised timing for unknown accounts |
| case_store.py | `save_case` refuses another officer's case and refuses to revert a `pending_cosign` case; co-sign/override/cancel use optimistic locking and enforce senior role inside the function; `mark_case_completed` checks ownership |

## Correctness bugs
| Area | Fix |
|---|---|
| Case IDs | `COUNT(*)+1` re-issued IDs after a delete, letting a new case overwrite another officer's. Now MAX(suffix)+1 across cases AND audit_log |
| SAR numbers | Counter restarted at 0001 per run. Now derived from the case ID (`SAR-2026-00003-01`) |
| SAR narrative | The filing package used a fresh template; it now uses the narrative as the officer left it |
| Human review | The graph now refuses to resume with missing/"Pending" decisions (not just the UI) |
| Restart | `resume_pipeline(..., restore=...)` rebuilds the paused state from the saved case after the in-memory checkpoint is lost |
| FATF | Lists updated to the 30 Oct 2026 Plenary (18 grey-list entries; Bulgaria, Cote d'Ivoire, DR Congo, Monaco removed); `refresh_fatf_data` date check fixed |
| Country names | One alias map (USA/US/UK/Burma...) shared by FATF lookup, rules, PDF and UI |
| Upload | New `input_validation.py` (duplicate IDs, bad amounts/dates/currencies); blank currency no longer crashes |
| FX | Manual override needs a reason; who/when/why stored with the case and written to the audit log; zero/negative rates rejected |
| Time | PDF header, regulatory check, FATF check and case IDs use Zimbabwe time |
| Windows | `tzdata` added to requirements (needed for `ZoneInfo("Africa/Harare")` on Windows) |
| Misc | Alert tone cached; sample CSV path independent of working directory; audit trail ordered by id; unused imports removed |

## Removed
- `currency.py` (unused; superseded by `fx_normalize.py`)

## Docs / tests
- README rewritten to match the app; notebook text fixed (diagram, sandbox wording, URL placeholder)
- `test_agent.py` updated for the 18-entry grey list; new `test_workflow.py` (31 checks + graph tests that run when langgraph is installed)

## Do this after unzipping
1. `pip install -r requirements.txt`
2. Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` and set `SENIOR_INVITE_CODE`
3. Run `python3 test_agent.py` and `python3 test_workflow.py` (the latter also tests the graph once langgraph is installed)
4. Delete any old `aml_agent.db` you do not need, and make sure none was ever committed to GitHub
5. In Colab, run the notebook top to bottom and save it with outputs before submitting
6. In Streamlit Cloud, add `SENIOR_INVITE_CODE` under Settings > Secrets
