import os

from dotenv import load_dotenv
from google.adk.agents.llm_agent import LlmAgent

from .prompts import (
    CODER_INSTRUCTION,
    EVIDENCE_INSTRUCTION,
    INTAKE_INSTRUCTION,
    PLANNER_INSTRUCTION,
    REVIEWER_INSTRUCTION,
    SECURITY_INSTRUCTION,
    TEST_ANALYST_INSTRUCTION,
)
from .tools import (
    edit_product_file,
    list_repo_files,
    read_repo_file,
    run_baseline_verification,
    run_gitleaks_scan,
    run_pip_audit_scan,
    run_semgrep_scan,
    write_product_file,
)

load_dotenv()

if os.getenv("GEMINI_API_KEY") and not os.getenv("GOOGLE_API_KEY"):
    os.environ["GOOGLE_API_KEY"] = os.environ["GEMINI_API_KEY"]

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
READ_TOOLS = [list_repo_files, read_repo_file]
CODER_WRITE_TOOLS = [write_product_file, edit_product_file]
SECURITY_SCAN_TOOLS = [run_semgrep_scan, run_pip_audit_scan, run_gitleaks_scan]

intake_agent = LlmAgent(
    name="IntakeAgent",
    model=GEMINI_MODEL,
    description="Analyzes a Change Request and determines whether it is ready for planning.",
    instruction=INTAKE_INSTRUCTION,
    tools=READ_TOOLS,
    output_key="intake_report",
)

planner_agent = LlmAgent(
    name="PlannerAgent",
    model=GEMINI_MODEL,
    description="Creates an implementation plan without changing code.",
    instruction=PLANNER_INSTRUCTION + "\n\nIntake report:\n{intake_report}",
    tools=READ_TOOLS,
    output_key="implementation_plan",
)

coder_agent = LlmAgent(
    name="CoderAgent",
    model=GEMINI_MODEL,
    description=(
        "Implements a human-approved plan with write tools bounded to campusflow/ "
        "and tests/product/."
    ),
    instruction=CODER_INSTRUCTION,
    tools=[*READ_TOOLS, *CODER_WRITE_TOOLS],
    output_key="coder_report",
)

test_analyst_agent = LlmAgent(
    name="TestAnalystAgent",
    model=GEMINI_MODEL,
    description="Finds test gaps and interprets deterministic verification evidence.",
    instruction=TEST_ANALYST_INSTRUCTION,
    tools=[*READ_TOOLS, run_baseline_verification],
    output_key="test_analysis",
)

reviewer_agent = LlmAgent(
    name="ReviewerAgent",
    model=GEMINI_MODEL,
    description="Independent read-only software reviewer.",
    instruction=REVIEWER_INSTRUCTION,
    tools=READ_TOOLS,
    output_key="review_report",
)

security_agent = LlmAgent(
    name="SecurityAgent",
    model=GEMINI_MODEL,
    description="Independent read-only security reviewer.",
    instruction=SECURITY_INSTRUCTION,
    tools=[*READ_TOOLS, *SECURITY_SCAN_TOOLS],
    output_key="security_report",
)

evidence_agent = LlmAgent(
    name="EvidenceAgent",
    model=GEMINI_MODEL,
    description=(
        "Read-only evidence consolidator that summarizes run artifacts without "
        "fabricating evidence or making the final release decision."
    ),
    instruction=EVIDENCE_INSTRUCTION,
    tools=READ_TOOLS,
    output_key="evidence_summary",
)
