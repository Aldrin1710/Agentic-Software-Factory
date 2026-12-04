# CampusFlow + Agentic Software Factory — Starter Repository

Starter repository for the UADY course **Ingeniería de Software asistida por IA**.

This repository deliberately separates two systems:

1. **`campusflow/`** — the software product the factory must evolve.
2. **`factory_app/`** — an initial Google ADK skeleton for the software factory.

The goal is not to build the fanciest application. The goal is to engineer a repeatable **Human + AI Software Factory** that can transform a Change Request into verifiable software evidence.

## Team & Human Roles

Humans act as explicit, auditable decision gates (`scripts/approve_gate.py`). Automated agents never self-approve or merge automatically (`READY FOR HUMAN MERGE` is the maximum automated state).

| Role | Team Member | Gate | Responsibilities |
|---|---|---|---|
| **Product Owner (PO)** | Giuseph Alexis Chan Torres | `requirements` | Validates functional scope against `docs/REQUIREMENTS.md` and resolves ambiguous Change Requests (e.g., `CR-005`). |
| **Tech Lead (TL)** | Aldrin Enrique Novelo Góngora | `plan` | Reviews `02-plan.md` for architecture compliance (`API -> Service -> Repository`) and approves before `CoderAgent` runs. |
| **Human Reviewer (HR)** | Erick Ricardo Vega Nolasco | `review` | Triages findings from `ReviewerAgent` and `SecurityAgent` (accept `MUST FIX`, defer, or reject). |
| **Release Manager (RM)** | Aldrin Enrique Novelo Góngora *(rotates with Giuseph & Erick)* | `release` | Audits traceability (`traceability.md`, `factory-run.json`) and records the final release decision (`READY FOR HUMAN MERGE`). |

## Reference stack

- Python 3.11+
- Google ADK
- Gemini Developer API via Google AI Studio
- Google Agents CLI
- Git + GitHub
- pytest + ruff
- Semgrep / dependency audit / secret scan (students add/configure)
- GitHub Actions

No Google Cloud billing is required for the starter.

## Setup

```bash
uvx google-agents-cli setup
uv sync
cp .env.example .env
```

Set the Google AI Studio key in `.env`:

```bash
GOOGLE_API_KEY="..."
```

Baseline:

```bash
uv run pytest -q
uv run ruff check campusflow tests factory_app scripts
```

## Run the ADK starter

```bash
uv run adk run factory_app
```

or:

```bash
uv run adk web --port 8000
```

The root ADK workflow currently executes only **Intake -> Planner**. This is intentional: the factory must stop for a human plan approval before implementation.

Run the starter eval dataset with:

```bash
agents-cli eval run
```

## Local Control Panel Web UI

Operate and inspect the step-by-step factory pipeline, human gates, run artifacts (`00`..`12`, `traceability.md`, `factory-run.json`), state timeline/metrics, and read-only Git diffs from a local browser interface:

```bash
uv run python scripts/run_ui.py
# Or choose a custom port:
uv run python scripts/run_ui.py --port 8080
```

Open `http://127.0.0.1:8080`. Every agent stage and human gate (`Product Owner`, `Tech Lead`, `Human Reviewer`, `Release Manager`) executes strictly one step at a time over the existing `factory_app/` functions; `READY_FOR_HUMAN_MERGE` remains the maximum automated state (merges are never automatic).

## Step-by-Step Factory Execution Flow

Each stage runs as an isolated command backed by `runs/<CR-ID>/factory-state.json` (which records explicit state, `history[]` timeline, and `metrics`):

```bash
# 0. Create an isolated branch for the Change Request
git checkout -b cr/CR-001-waitlist

# 1. Initialize run folder under runs/<CR-ID>/
uv run python scripts/start_run.py CR-001

# 2. Intake Agent (read-only -> 01-intake-report.md; stops on ambiguity)
uv run python scripts/run_intake.py CR-001

# 3. Planner Agent (read-only -> 02-plan.md)
uv run python scripts/run_planner.py CR-001

# 4. HUMAN GATE 1 — Tech Lead approves plan (03-human-plan-decision.json)
uv run python scripts/approve_gate.py CR-001 plan APPROVED "Plan reviewed by Tech Lead"

# 5. Coder Agent (bounded strictly to campusflow/ and tests/product/ -> 04-coder-report.md)
uv run python scripts/run_coder.py CR-001

# 6. Deterministic Verification (pytest + ruff -> 05-verification.txt) + TestAnalyst
#    If VERIFICATION_FAILED -> re-run step 5 (`run_coder.py`) and repeat step 6.
uv run python scripts/run_verification.py CR-001

# 7. Independent Reviewer (read-only -> 06-review-report.md)
uv run python scripts/run_review.py CR-001

# 8. Security Gate (Semgrep + pip-audit + Gitleaks + SecurityAgent -> 07-security-report.md)
uv run python scripts/run_security.py CR-001

# 9. HUMAN GATE 2 — Human Reviewer triages findings (08-human-review-decisions.md/.json)
uv run python scripts/record_review_decisions.py CR-001 --approve-clean --reason "No blocking MUST FIX findings"

# 10. (Only if MUST FIX findings were ACCEPTED/MODIFIED in step 9)
#     Runs Fix (09) -> Re-verification (10) -> Re-review (11), then returns to step 9:
# uv run python scripts/run_fix_cycle.py CR-001

# 11. Evidence Consolidation (factory-run.json + traceability.md + timeline)
uv run python scripts/run_evidence.py CR-001

# 12. HUMAN GATE 3 — Release Manager (12-release-decision.json -> READY_FOR_HUMAN_MERGE)
uv run python scripts/run_release_gate.py CR-001 APPROVED "All gates, verification, security, and traceability verified"

# Inspect current state at any time:
uv run python scripts/show_run.py CR-001
```

> **Tip:** `run_verification.py`, `run_security.py`, and `run_evidence.py` accept `--deterministic-only` (skips LLM calls to save Free Tier quota) and `--verbose` (prints full raw JSON instead of the compact summary).

### Ambiguous Change Request Flow (`CR-005`)

```bash
uv run python scripts/start_run.py CR-005
uv run python scripts/run_intake.py CR-005
# Stops automatically in CLARIFICATION_REQUIRED (no 02-plan.md generated)

# Product Owner records deterministic policy:
uv run python scripts/approve_gate.py CR-005 requirements APPROVED "<Product Owner policy>"

# Planner resumes incorporating human-requirements-decision.json:
uv run python scripts/run_planner.py CR-005
```

### Local Security Scanners Setup (Windows / Linux / macOS)

```bash
uv tool install semgrep          # SAST
uv pip install pip-audit         # SCA
winget install Gitleaks.Gitleaks # Secret scanning (Windows; or brew install gitleaks on macOS)
```

### Gemini Free Tier (`429`) Safeguards

Configure in `.env` (see `.env.example`):
- `GEMINI_MIN_REQUEST_INTERVAL_SEC="5.0"` — proactive spacing between sequential CLI calls (~12 RPM max).
- `GEMINI_RETRY_ATTEMPTS="3"` & `GEMINI_RETRY_BASE_DELAY="2.0"` — backoff honoring `retryDelay`; saves a resumable `checkpoint` in `factory-state.json` if retries are exhausted.

## Student mission

Extend the starter until the factory supports:

```text
Change Request
    |
Intake Agent
    |
Planner Agent
    |
HUMAN GATE: Product Owner / Tech Lead
    |
Coder Agent
    |
Deterministic Verification
    |
+-------------------+
|                   |
Reviewer Agent   Security Agent
|                   |
+---------+---------+
          |
HUMAN REVIEW
          |
Fix (if required)
          |
Re-verification
          |
Re-review
          |
HUMAN RELEASE GATE
          |
PR Evidence
```

### Mandatory principles

- Coder and Reviewer must not share the same review context.
- Reviewer and Security are read-only during first-pass review.
- Requirements are the source of truth.
- Never weaken tests to obtain PASS.
- LLM output is not verification.
- Deterministic checks belong in deterministic tools.
- Important transitions must produce evidence.
- Human decisions must be explicit and auditable.
- Never send secrets or real personal data to the Gemini Free Tier.

## Initial Change Requests

1. `CR-001-waitlist.md`
2. `CR-002-authorization.md`
3. `CR-003-duplicate-registration.md`
4. `CR-004-csv-export.md`
5. `CR-005-ambiguous-priority.md`

CR-005 is intentionally ambiguous. A good factory must stop for clarification rather than inventing policy.

## Remaining Milestones Before Final Defense

- Complete end-to-end runs in `runs/` for `CR-002` and `CR-003` (`CR-001` complete; `CR-005` stop/clarification/resume).
- Complete remaining agent eval cases (`E03`, `E04`, `E05`) and `agents-cli eval compare` baseline vs. improved report.
