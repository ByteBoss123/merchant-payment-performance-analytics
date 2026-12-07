# Security scanning and findings

## What runs
| Tool | What it checks | Where |
|---|---|---|
| Bandit 1.9 | Python static analysis (SQL built from strings, asserts, subprocess, etc.) on `src/` and `genai/` | local + `.github/workflows/security.yml`, fails on any finding |
| pip-audit 2 | Known CVEs (PyPI advisory DB / OSV) in the pinned dependency set `requirements.lock` | local + CI, `--strict` |
| detect-secrets 1.5 | Hard-coded credentials and keys in every tracked file, against a reviewed baseline `.secrets.baseline` | local + CI |
| CodeQL (`security-extended`) | Data-flow analysis for injection and other vulnerability classes | `.github/workflows/codeql.yml` (GitHub only) |
| Dependabot | Weekly update PRs for pip and GitHub Actions | `.github/dependabot.yml` |

CI also re-runs the full pipeline and test suite (`run_all.sh`) on the pinned dependencies, and the
security workflow re-scans weekly so new CVEs are caught even when the code has not changed.

## Findings from the first scan (Dec 2026) and what was done

Baseline: Bandit reported 29 issues (10 medium, 19 low); detect-secrets reported 7 hits; pip-audit reported none.

| # | Finding | Verdict | Fix |
|---|---|---|---|
| 1 | B608, `genai/assistant.py`: row cap added by pasting the LLM's SQL into an f-string | **Real bug.** The guardrail checked one string, but a different string ran. A valid query with a trailing `-- comment` passed the guardrail, then the comment swallowed `) as q limit 1000` and the query crashed at execution. | The capped query is now built from the parsed, validated AST with sqlglot, so the SQL that runs is the SQL that was checked. Regression tests: trailing-comment query runs, and the 1,000-row cap holds even when the inner query asks for 5,000,000 rows. |
| 2 | B608 ×3, `src/build_warehouse.py`: file paths and table names interpolated into SQL | Low risk (repo-controlled values) but unsafe pattern: a path containing `'` would break or alter the statement. | File paths are bound as DuckDB query parameters. Table names come from a fixed allow-list and must match `[a-z_][a-z0-9_]*` before use. Tested with injection-style names. |
| 3 | B101, `src/analysis.py`: `assert` used to check that the logit model converged | Real. Under `python -O` the check disappears and a non-converged model would be reported silently. | Replaced with an explicit `RuntimeError`. |
| 4 | B608 ×6, `genai/golden_set.py` | False positive: trusted golden SQL built from a module constant, no external input. | Marked `# nosec B608` with the reason inline. |
| 5 | B101 ×18, `tests/` | Expected: pytest uses `assert`. | Tests are excluded from the Bandit scope. |
| 6 | detect-secrets ×7 in `genai/runs/*.json` | False positives: 10-character result hashes and a prompt SHA prefix. | Reviewed and recorded in `.secrets.baseline` as not secret. New hits still fail CI. |
| 7 | Manual review while triaging #6: committed eval-run logs contained an S3 URI with the author's 12-digit AWS account ID | Information disclosure. An account ID is not a credential, but it should not ship in a public repo. | Bucket name redacted in all run logs. A test now fails if an S3 URI or ARN containing an account ID appears in `genai/runs/` or `results/`. The ID remains in earlier git history; history was not rewritten. |
| 8 | Unpinned `>=` requirements meant `pip-audit` could only audit "latest", not what actually runs | Process gap | Added `requirements.lock` (exact pins). pip-audit runs on it, and CI installs from it. 29 packages, 0 known vulnerabilities at the time of the scan. |

After the fixes: Bandit 0 issues on `src/` and `genai/`, pip-audit 0 known vulnerabilities, detect-secrets 0 new
secrets, and 23 of 23 tests pass (19 original + 4 security regression tests). Re-running the full pipeline reproduces the published results; the only differences are float rounding in the last digits from newer library versions.

## Reproduce
```
pip install bandit pip-audit detect-secrets
bandit -r src genai
pip-audit -r requirements.lock --strict
git ls-files -z | xargs -0 detect-secrets-hook --baseline .secrets.baseline
```
