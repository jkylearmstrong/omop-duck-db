# OMCP threat model

**Status: Proposed. The server is experimental**: it is outside the stable API and may change in any release; do not put it in
front of a real database without the site's own access decision (section 3).

What the read-only OMOP query server (`omop_etl.omcp_server`, the OMCP tools) protects against, how, what it
does not protect against, and which tests show each control. Update it in the pull request that changes a control.

## 1. What the server is for

A site lets an assistant (an LLM through the Model Context Protocol, or a person through the Python toolkit) explore its own OMOP
CDM in DuckDB: list tables, describe columns, run read-only `SELECT` queries, and get missingness summaries. It is an exploration
aid inside the site. It is not an export path: what leaves the site goes through the package's suppressed tables (minimum cell 11).

## 2. Assets

| Asset | Why it matters |
| --- | --- |
| Patient-level records in the CDM | Health information; may be individual-level even without names |
| Small counts | A count of 1 to 4 can single out a person when combined with other facts |
| Source values and free text (`*_source_value`, notes, `value_as_string`) | Can hold identifiers or text typed by staff |
| Files and network reachable from the host | Other data, credentials |
| The database file | Must not be changed |

## 3. Actors and trust

| Actor | Trust | Notes |
| --- | --- | --- |
| Site analyst running the server | Trusted, allowed to see the data | Chooses which model connects |
| The connected model and its provider | Sees every result returned | The site's data use agreement must allow it |
| A prompt or document fed to the model | Untrusted | May try to make the model run probing queries |
| Anyone the results are passed to | Outside the site | Must receive only suppressed, aggregate outputs |
| Anyone else who can reach the machine's network | Untrusted | Kept off by C9 (loopback unless `allow_remote`, which needs a token) and C10 |
| Other accounts or processes on the same machine | Untrusted | Not kept out of a loopback HTTP listener that has no token: only stdio or a token (C10) keeps them out (R10) |

## 4. Controls

| # | Threat | Control | Evidence (tests) |
| --- | --- | --- | --- |
| C1 | Changing the database or loading code | Only `SELECT`; DDL, DML, `ATTACH`, `COPY`, `PRAGMA`, `SET`, `INSTALL`, `LOAD` refused; database opened read-only | `tests/test_dl_federation_leakage_omcp.py` (`DROP` refused), `tests/test_omcp_demo.py` (safe defaults) |
| C2 | Reading files or the network | File and network table functions refused; external access disabled on the connection, so a query that slips past the text checks still fails | `tests/test_sweep_0490.py::test_omcp_cannot_reach_a_file_even_past_the_text_checks` |
| C3 | Returning source values, identifiers, free text | Blocked columns (`*_source_value`, provider and location ids, address, coordinates, birth month/day/time, death date, note text, `value_as_string`); `SELECT *`, whole-row references, positional columns and value-collecting functions refused; `describe_omop_table` hides blocked columns | `tests/test_p1_fixes.py::test_omcp_blocks_select_star_and_file_from`, `tests/test_review_0490.py` (identifying columns, blocked columns reached without their name) |
| C4 | Small counts | Counts below `min_cell_count` (default 5) shown as `<5` under any alias, type, `COALESCE`, `SUM`, CTE or subquery | `tests/test_sweep_0490.py`, `tests/test_omcp_cast_suppression.py` |
| C5 | Counts disguised as text, arithmetic, comparisons, `CASE` | Refused in any select list | `tests/test_omcp_cast_suppression.py` (PR-01) |
| C6 | Small counts inside a share | A share is a count over a count in the outermost `SELECT`; both checked as hidden columns, the share suppressed if either is small; other divisions refused | `tests/test_omcp_rate_classification.py` (PR-02) |
| C7 | Values and counts in error messages | A run-time error (conversion, overflow, invalid input, `error()`) shows only its kind; errors found before any row is read keep their message | `tests/test_omcp_error_messages.py` (PR-03) |
| C8 | Very large results | At most 1000 rows, with a note when rows were left out | `tests/test_review_0490.py::test_omcp_caps_the_rows_and_says_so` |
| C9 | Someone other than the analyst connecting | `serve_omcp()` / `python -m omop_etl.omcp_server`: stdio by default (the client starts the server on the same machine, no listener); an HTTP transport binds to 127.0.0.1 unless `allow_remote=True`, which refuses to start without a token. `omcp_http_app()` follows the same rules, so it is not a way around them | `tests/test_omcp_access.py` (PR-05, PR-06) |
| C10 | Unauthenticated HTTP requests | Opt-in shared secret (`$OMCP_AUTH_TOKEN`, at least 32 characters): every HTTP request needs `Authorization: Bearer <token>`, compared with `hmac.compare_digest`; otherwise 401 before any tool runs. The token is read from the environment, never the command line, and never printed, logged or put in `repr`; a token that is set but too short stops the server instead of being ignored; an explicit empty `auth_token` is refused (it would otherwise switch the check off over a set `$OMCP_AUTH_TOKEN`); a request with more than one `Authorization` header gets 401 | `tests/test_omcp_access.py` (PR-05, PR-06) |

## 5. Residual risks (not prevented)

| # | Risk | Why it is not prevented | Mitigation |
| --- | --- | --- | --- |
| R1 | Differencing: two allowed counts subtracted | The server looks at one query at a time | Exploration only; exported tables use minimum cell 11 and the package's complementary suppression |
| R2 | Probing with `HAVING COUNT(*) = k` | Filtering on a count is allowed so that useful queries work | As R1 |
| R3 | Mean of a 0/1 indicator (`AVG(CASE ...)`) times a known group size | Not a count | As R1 |
| R4 | Individual-level rows (`GROUP BY person_id`, event lists) | Allowed by design, for analysis inside the site | The model and its provider must be allowed to see individual-level data |
| R5 | Free-text columns that are not blocked (for example `drug_exposure.sig`, `stop_reason`, `lot_number`, `device_exposure.unique_device_id`, `specimen.specimen_source_id`) | Kept open so the tool does not block insight; at the study sites these fields hold no patient names | A site whose data hold identifiers there should block them or empty them in the analysis copy |
| R6 | Column names in compile-time errors (DuckDB suggests similar column names, blocked ones included) | Names only, no values | None needed |
| R7 | No audit log | The server keeps none | Keep the assistant's transcript where a record is needed |
| R8 | One shared token, not per-user identity; no TLS of its own | A token is a shared secret; HTTPS needs a certificate the site controls | For more than one person, or any network beyond the machine, put the server behind the site's authenticating gateway with TLS. Rotate or revoke: set a new `OMCP_AUTH_TOKEN` and restart the server (the token is read once at start; the old one stops working at the restart); give clients the new token |
| R9 | `build_fastmcp_server()` started by other means (for example the caller's own `.run("sse")`) | The returned object has no access control of its own | Start it with `serve_omcp()`; the docstring says so |
| R10 | Other accounts on the same machine reaching a loopback HTTP listener with no token | Loopback stops the network, not other local users; the token is opt in | Use stdio (the default), or set a token even on loopback, on any machine that other people can log in to |

Small-cell suppression is not differential privacy and must not be described as such.

## 6. Review

Reviewed only by the package maintainer so far. An independent security review has not been done.
