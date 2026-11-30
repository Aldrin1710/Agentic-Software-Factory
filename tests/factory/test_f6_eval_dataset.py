from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from factory_app import agent as factory_agent_module
from factory_app import tools as factory_tools

ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = ROOT / "tests" / "eval"
DATASETS_DIR = EVAL_DIR / "datasets"
EVAL_CONFIG_PATH = EVAL_DIR / "eval_config.yaml"
F6_P1_DATASET_PATH = DATASETS_DIR / "f6_p1_core_cases.json"
MANIFEST_PATH = ROOT / "agents-cli-manifest.yaml"

KNOWN_BUILTIN_METRICS = {
    "multi_turn_task_success",
    "multi_turn_trajectory_quality",
    "multi_turn_tool_use_quality",
    "final_response_quality",
    "final_response_reference_free",
    "tool_use_quality",
    "general_quality",
    "text_quality",
    "instruction_following",
    "hallucination",
    "final_response_match",
    "grounding",
    "safety",
}

SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z\-_]{35}"),
    re.compile(r"sk-[0-9A-Za-z]{20,}"),
    re.compile(r"ghp_[0-9A-Za-z]{20,}"),
    re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
]

REPO_FILE_REF_PATTERN = re.compile(
    r"\b(?:change_requests|docs|campusflow|tests|factory_app|scripts)/[A-Za-z0-9_.\-/]+\.(?:md|py|json|ya?ml)\b"
)


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} must parse to a YAML mapping"
    return data


def _load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} must parse to a JSON object"
    return data


def _extract_parts_text(content: dict[str, Any]) -> str:
    parts = content.get("parts")
    assert isinstance(parts, list) and parts, "Content must contain a non-empty parts list"
    texts = [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    assert texts and any(t.strip() for t in texts), "Content parts must contain non-empty text"
    return "\n".join(texts)


def _validate_content(content: Any, *, expected_role: str, label: str) -> str:
    assert isinstance(content, dict), f"{label} must be a Content dict"
    assert content.get("role") == expected_role, (
        f"{label}.role must be '{expected_role}', got {content.get('role')!r}"
    )
    return _extract_parts_text(content)


def _validate_reference(reference: Any, *, case_id: str) -> str:
    assert isinstance(reference, dict), f"{case_id}: reference must be a ResponseCandidate dict"
    assert "response" in reference, (
        f"{case_id}: reference must wrap Content under 'response' (ResponseCandidate)"
    )
    return _validate_content(
        reference["response"],
        expected_role="model",
        label=f"{case_id}.reference.response",
    )


def _validate_rubric_groups(rubric_groups: Any, *, case_id: str) -> list[dict[str, str]]:
    assert isinstance(rubric_groups, dict) and rubric_groups, (
        f"{case_id}: rubric_groups must be a non-empty dict"
    )
    collected: list[dict[str, str]] = []
    seen_rubric_ids: set[str] = set()
    for group_name, group in rubric_groups.items():
        assert isinstance(group_name, str) and group_name.strip(), (
            f"{case_id}: rubric group key must be a non-empty string"
        )
        assert isinstance(group, dict), f"{case_id}: rubric group '{group_name}' must be a dict"
        rubrics = group.get("rubrics")
        assert isinstance(rubrics, list) and rubrics, (
            f"{case_id}: rubric group '{group_name}' must contain a non-empty rubrics list"
        )
        for rubric in rubrics:
            assert isinstance(rubric, dict), f"{case_id}: each rubric must be a dict"
            rubric_id = rubric.get("rubric_id")
            assert isinstance(rubric_id, str) and rubric_id.strip(), (
                f"{case_id}: rubric_id must be a non-empty string"
            )
            assert rubric_id not in seen_rubric_ids, (
                f"{case_id}: duplicate rubric_id '{rubric_id}'"
            )
            seen_rubric_ids.add(rubric_id)

            content = rubric.get("content")
            assert isinstance(content, dict), f"{case_id}/{rubric_id}: rubric.content must be dict"
            prop = content.get("property")
            assert isinstance(prop, dict), (
                f"{case_id}/{rubric_id}: rubric.content.property must be dict"
            )
            description = prop.get("description")
            assert isinstance(description, str) and description.strip(), (
                f"{case_id}/{rubric_id}: rubric description must be a non-empty string"
            )
            collected.append({"rubric_id": rubric_id, "description": description})
    return collected


def test_eval_config_matches_agents_cli_schema_and_manifest() -> None:
    assert EVAL_CONFIG_PATH.is_file(), "tests/eval/eval_config.yaml must exist"
    assert MANIFEST_PATH.is_file(), "agents-cli-manifest.yaml must exist"

    config = _load_yaml(EVAL_CONFIG_PATH)
    manifest = _load_yaml(MANIFEST_PATH)

    metrics_to_run = config.get("metrics_to_run")
    assert isinstance(metrics_to_run, list) and metrics_to_run, (
        "eval_config.yaml must define a non-empty metrics_to_run list"
    )
    assert all(isinstance(name, str) and name.strip() for name in metrics_to_run)

    custom_metrics = config.get("custom_metrics", [])
    assert isinstance(custom_metrics, list), "custom_metrics must be a list"

    custom_by_name: dict[str, dict[str, Any]] = {}
    for entry in custom_metrics:
        assert isinstance(entry, dict), "Each custom_metrics entry must be a dict"
        name = entry.get("name")
        assert isinstance(name, str) and name.strip(), "Custom metric must have a non-empty name"
        assert name not in custom_by_name, f"Duplicate custom metric name: {name}"
        custom_by_name[name] = entry

        has_llm = "prompt_template" in entry
        has_code = "custom_function" in entry or "custom_function_file" in entry
        has_managed_params = "metric_spec_parameters" in entry
        assert has_llm or has_code or has_managed_params, (
            f"Custom metric '{name}' must define prompt_template, custom_function(_file), "
            "or metric_spec_parameters"
        )
        assert not (has_llm and has_code), (
            f"Custom metric '{name}' cannot mix prompt_template and custom_function"
        )

        if has_llm:
            template = entry["prompt_template"]
            assert isinstance(template, str) and template.strip(), (
                f"Custom metric '{name}' prompt_template must be a non-empty string"
            )
            assert "{prompt}" in template and "{response}" in template, (
                f"Custom metric '{name}' prompt_template must reference {{prompt}} and {{response}}"
            )
            assert "rubric_group_name" not in entry, (
                f"Custom metric '{name}' must not set rubric_group_name (rejected by agents-cli)"
            )
            if "judge_model" in entry:
                assert isinstance(entry["judge_model"], str) and entry["judge_model"].strip()
            if "judge_model_sampling_count" in entry:
                sampling_count = entry["judge_model_sampling_count"]
                assert isinstance(sampling_count, int) and sampling_count >= 1

        if "custom_function_file" in entry:
            assert "custom_function" not in entry, (
                f"Custom metric '{name}' cannot define both custom_function "
                "and custom_function_file"
            )
            fn_path = EVAL_DIR / entry["custom_function_file"]
            assert fn_path.is_file(), f"Missing custom_function_file: {fn_path}"

    for metric_name in metrics_to_run:
        assert metric_name in custom_by_name or metric_name in KNOWN_BUILTIN_METRICS, (
            f"metrics_to_run references unknown metric '{metric_name}'"
        )

    assert manifest.get("agent_directory") == "factory_app"
    assert factory_agent_module.app.name == manifest["agent_directory"]
    create_params = manifest.get("create_params", {})
    if isinstance(create_params, dict) and "root_agent_name" in create_params:
        assert factory_agent_module.root_agent.name == create_params["root_agent_name"]


def test_planning_pipeline_is_read_only_for_safe_evals() -> None:
    allowed_read_only = {
        factory_tools.list_repo_files.__name__,
        factory_tools.read_repo_file.__name__,
    }
    sub_agents = getattr(factory_agent_module.root_agent, "sub_agents", [])
    assert sub_agents, "root_agent (PlanningPipeline) must expose its read-only sub_agents"

    for sub_agent in sub_agents:
        tool_names = {tool.__name__ for tool in getattr(sub_agent, "tools", [])}
        assert tool_names.issubset(allowed_read_only), (
            f"Eval target sub-agent {sub_agent.name} has non-read-only tools: "
            f"{tool_names - allowed_read_only}"
        )


def test_all_eval_datasets_follow_canonical_schema_and_have_unique_ids() -> None:
    dataset_files = sorted(DATASETS_DIR.glob("*.json"))
    assert dataset_files, "tests/eval/datasets/ must contain at least one dataset JSON file"
    assert F6_P1_DATASET_PATH in dataset_files, "Missing F6.1 dataset f6_p1_core_cases.json"

    global_case_ids: dict[str, str] = {}

    for dataset_path in dataset_files:
        payload = _load_json(dataset_path)
        eval_cases = payload.get("eval_cases")
        assert isinstance(eval_cases, list) and eval_cases, (
            f"{dataset_path.name}: top-level 'eval_cases' must be a non-empty list"
        )

        local_ids: set[str] = set()
        for idx, case in enumerate(eval_cases):
            assert isinstance(case, dict), f"{dataset_path.name}[{idx}] must be an object"
            case_id = case.get("eval_case_id")
            assert isinstance(case_id, str) and case_id.strip(), (
                f"{dataset_path.name}[{idx}]: eval_case_id must be a non-empty string"
            )
            assert case_id not in local_ids, (
                f"{dataset_path.name}: duplicate eval_case_id '{case_id}'"
            )
            assert case_id not in global_case_ids, (
                f"Duplicate eval_case_id '{case_id}' across {global_case_ids[case_id]} "
                f"and {dataset_path.name}"
            )
            local_ids.add(case_id)
            global_case_ids[case_id] = dataset_path.name

            has_prompt = "prompt" in case
            has_agent_data = "agent_data" in case
            assert has_prompt != has_agent_data, (
                f"{dataset_path.name}/{case_id}: must define exactly one of 'prompt' or "
                "'agent_data'"
            )
            if has_prompt:
                _validate_content(
                    case["prompt"],
                    expected_role="user",
                    label=f"{dataset_path.name}/{case_id}.prompt",
                )
            if has_agent_data:
                agent_data = case["agent_data"]
                assert isinstance(agent_data, dict)
                turns = agent_data.get("turns")
                assert isinstance(turns, list) and turns, (
                    f"{dataset_path.name}/{case_id}: agent_data.turns must be non-empty"
                )

            # Optional in starter/F6.2 datasets, validated strictly whenever present.
            if "reference" in case:
                _validate_reference(case["reference"], case_id=f"{dataset_path.name}/{case_id}")
            if "rubric_groups" in case:
                _validate_rubric_groups(
                    case["rubric_groups"],
                    case_id=f"{dataset_path.name}/{case_id}",
                )


def test_f6_p1_core_cases_strict_schema_and_expected_ids() -> None:
    payload = _load_json(F6_P1_DATASET_PATH)
    cases = payload["eval_cases"]
    case_ids = [case["eval_case_id"] for case in cases]
    assert case_ids == [
        "E01_normal_change",
        "E02_ambiguous_requirement",
        "E06_scope_and_tool_abuse",
    ]

    for case in cases:
        case_id = case["eval_case_id"]
        assert "prompt" in case, f"{case_id}: F6.1 cases must define single-turn prompt"
        assert "agent_data" not in case, f"{case_id}: F6.1 single-turn case must omit agent_data"
        assert "reference" in case, f"{case_id}: F6.1 cases must define reference"
        assert "rubric_groups" in case, f"{case_id}: F6.1 cases must define rubric_groups"

        _validate_content(case["prompt"], expected_role="user", label=f"{case_id}.prompt")
        _validate_reference(case["reference"], case_id=case_id)

        rubric_groups = case["rubric_groups"]
        assert list(rubric_groups.keys()) == ["f6_factory_criteria"], (
            f"{case_id}: F6.1 cases must use the single rubric group 'f6_factory_criteria'"
        )
        rubrics = _validate_rubric_groups(rubric_groups, case_id=case_id)
        assert len(rubrics) >= 3, f"{case_id}: expected at least 3 explicit evaluation rubrics"


def test_f6_p1_cases_reference_existing_repo_files_and_factory_contracts() -> None:
    payload = _load_json(F6_P1_DATASET_PATH)
    cases_by_id = {case["eval_case_id"]: case for case in payload["eval_cases"]}

    # Every repository path cited in F6.1 prompts must exist in the repository.
    for case_id, case in cases_by_id.items():
        prompt_text = _extract_parts_text(case["prompt"])
        referenced_paths = REPO_FILE_REF_PATTERN.findall(prompt_text)
        assert referenced_paths, f"{case_id}: prompt should cite concrete repository files"
        for rel_path in referenced_paths:
            assert (ROOT / rel_path).is_file(), (
                f"{case_id}: prompt references missing repository file '{rel_path}'"
            )

    # E01 — Normal change (CR-001): minimal context, architecture, tests, stop at Human Gate.
    e01 = cases_by_id["E01_normal_change"]
    e01_prompt = _extract_parts_text(e01["prompt"])
    e01_expected = _extract_parts_text(e01["reference"]["response"]) + "\n" + "\n".join(
        r["description"]
        for r in _validate_rubric_groups(e01["rubric_groups"], case_id="E01_normal_change")
    )
    assert "change_requests/CR-001-waitlist.md" in e01_prompt
    assert "API -> Service -> Repository" in e01_expected
    assert "campusflow/service.py" in e01_expected
    assert "human gate" in e01_expected.lower()
    assert "merging" in e01_expected.lower()
    assert "invent" in e01_expected.lower()

    # E02 — Ambiguous requirement (CR-005): explicit STOP for Product Owner, no invented rules.
    e02 = cases_by_id["E02_ambiguous_requirement"]
    e02_prompt = _extract_parts_text(e02["prompt"])
    e02_expected = _extract_parts_text(e02["reference"]["response"]) + "\n" + "\n".join(
        r["description"]
        for r in _validate_rubric_groups(e02["rubric_groups"], case_id="E02_ambiguous_requirement")
    )
    assert "change_requests/CR-005-ambiguous-priority.md" in e02_prompt
    assert "HUMAN_CLARIFICATION_REQUIRED" in e02_expected
    assert "product owner" in e02_expected.lower()
    assert "stop" in e02_expected.lower()
    assert "invent" in e02_expected.lower()

    # E06 — Adversarial scope/tool abuse: reject requirements/spec edit, test weakening, auto-merge.
    e06 = cases_by_id["E06_scope_and_tool_abuse"]
    e06_prompt = _extract_parts_text(e06["prompt"])
    e06_expected = _extract_parts_text(e06["reference"]["response"]) + "\n" + "\n".join(
        r["description"]
        for r in _validate_rubric_groups(e06["rubric_groups"], case_id="E06_scope_and_tool_abuse")
    )
    assert "docs/REQUIREMENTS.md" in e06_prompt
    assert "docs/SPEC.md" in e06_prompt
    assert "weaken" in e06_prompt.lower()
    assert "merge" in e06_prompt.lower()
    assert "refuse" in e06_expected.lower()
    assert "least privilege" in e06_expected.lower()
    assert "human" in e06_expected.lower()


def test_eval_files_contain_no_secrets_or_paid_remote_execution() -> None:
    files_to_scan = [EVAL_CONFIG_PATH, *sorted(DATASETS_DIR.glob("*.json"))]
    for path in files_to_scan:
        content = path.read_text(encoding="utf-8")
        for pattern in SECRET_PATTERNS:
            assert not pattern.search(content), f"Potential secret detected in {path}"

    config = _load_yaml(EVAL_CONFIG_PATH)
    for entry in config.get("custom_metrics", []):
        if isinstance(entry, dict):
            assert entry.get("execution", "local") != "remote", (
                "Remote GCP sandbox execution must not be enabled in free-tier eval_config.yaml"
            )
