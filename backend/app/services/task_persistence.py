from datetime import datetime
import re
from typing import Any, Optional

from app.services.security_scanner import redact_sensitive_content


_TASK_STRING_FIELDS = frozenset({
    "id",
    "workspace_id",
    "push_confirmation_state",
    "user_id",
    "app_id",
    "created_at",
    "repo_url",
    "environment",
    "commit",
    "duration",
    "current_message",
    "status",
    "updated_at",
    "language",
    "estimated_duration",
    "failure_category",
    "deployment_url",
    "pod_name",
    "ghcr_image",
    "repo_name",
})
_STEP_STRING_FIELDS = frozenset({"id", "title", "description", "status"})
_SECURITY_FINDING_STRING_FIELDS = frozenset({
    "rule_id",
    "description",
    "file_path",
    "redacted_snippet",
    "recommendation",
})
_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM", "LOW"})
_AUTO_FIX_ACTIONS = frozenset({"create_file", "modify_file"})


def _serialize_step(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    result = {
        key: redact_sensitive_content(value[key])
        for key in _STEP_STRING_FIELDS
        if isinstance(value.get(key), str)
    }
    if "timestamp" in value and (
        value["timestamp"] is None or isinstance(value["timestamp"], str)
    ):
        result["timestamp"] = (
            redact_sensitive_content(value["timestamp"])
            if isinstance(value["timestamp"], str)
            else None
        )
    return result or None


def _serialize_security_report(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    if not {
        "scanned_files",
        "scan_duration_ms",
        "findings",
        "severity_counts",
        "is_clean",
        "blocked",
        "summary",
    }.issubset(value):
        return None
    if (
        type(value["scanned_files"]) is not int
        or value["scanned_files"] < 0
        or type(value["scan_duration_ms"]) is not int
        or value["scan_duration_ms"] < 0
        or type(value["is_clean"]) is not bool
        or type(value["blocked"]) is not bool
        or not isinstance(value["summary"], str)
        or not isinstance(value["findings"], list)
        or not isinstance(value["severity_counts"], dict)
    ):
        return None

    findings = []
    for finding in value["findings"]:
        if not isinstance(finding, dict):
            return None
        severity = finding.get("severity")
        line_number = finding.get("line_number")
        if (
            not isinstance(severity, str)
            or severity not in _SEVERITIES
            or any(
                not isinstance(finding.get(key), str)
                for key in _SECURITY_FINDING_STRING_FIELDS
            )
            or type(line_number) is not int
            or line_number < 0
        ):
            return None
        findings.append({
            **{
                key: redact_sensitive_content(finding[key])
                for key in _SECURITY_FINDING_STRING_FIELDS
            },
            "severity": severity,
            "line_number": line_number,
        })

    severity_counts = {}
    for severity in _SEVERITIES:
        if severity not in value["severity_counts"]:
            continue
        count = value["severity_counts"][severity]
        if type(count) is not int or count < 0:
            return None
        severity_counts[severity] = count

    return {
        "scanned_files": value["scanned_files"],
        "scan_duration_ms": value["scan_duration_ms"],
        "findings": findings,
        "severity_counts": severity_counts,
        "is_clean": value["is_clean"],
        "blocked": value["blocked"],
        "summary": redact_sensitive_content(value["summary"]),
    }


def _serialize_auto_fix(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    diagnosis = value.get("diagnosis")
    actions = value.get("actions")
    if not isinstance(diagnosis, str) or not isinstance(actions, list):
        return None

    serialized_actions = []
    for action in actions:
        if not isinstance(action, dict):
            return None
        action_type = action.get("action")
        path = action.get("path")
        content = action.get("content")
        if (
            not isinstance(action_type, str)
            or action_type not in _AUTO_FIX_ACTIONS
            or not isinstance(path, str)
            or not isinstance(content, str)
        ):
            return None
        serialized_actions.append({
            "action": action_type,
            "path": path,
            "content": redact_sensitive_content(content),
        })
    return {
        "diagnosis": redact_sensitive_content(diagnosis),
        "actions": serialized_actions,
    }


def serialize_task_for_persistence(task: dict) -> dict:
    """Build the explicit, sanitized MongoDB representation of an in-memory task."""
    if not isinstance(task, dict):
        raise ValueError("Task persistence requires a dictionary.")

    workspace_id = task.get("workspace_id")
    if workspace_id is not None:
        if not isinstance(workspace_id, str) or not re.fullmatch(
            r"[0-9a-f]{32}", workspace_id
        ):
            raise ValueError("Task persistence requires a valid workspace ID.")
    elif task.get("status") == "awaiting_push_confirmation":
        raise ValueError("Paused tasks require a workspace ID.")
    if task.get("status") == "awaiting_push_confirmation" and not isinstance(
        task.get("id"), str
    ):
        raise ValueError("Paused tasks require a task ID.")

    push_confirmation_state = task.get("push_confirmation_state")
    if push_confirmation_state is not None and push_confirmation_state not in {
        "confirmed",
        "cancelled",
    }:
        raise ValueError("Task persistence received an invalid confirmation state.")

    result = {
        key: redact_sensitive_content(task[key])
        for key in _TASK_STRING_FIELDS
        if isinstance(task.get(key), str)
    }
    start_time = task.get("start_time")
    if isinstance(start_time, datetime):
        result["start_time"] = start_time.isoformat()
    elif isinstance(start_time, str):
        result["start_time"] = redact_sensitive_content(start_time)

    if type(task.get("security_warning")) is bool:
        result["security_warning"] = task["security_warning"]
    steps = task.get("steps")
    if isinstance(steps, list):
        result["steps"] = [
            serialized_step
            for step in steps
            if (serialized_step := _serialize_step(step)) is not None
        ]
    if "security_report" in task:
        report = _serialize_security_report(task["security_report"])
        if report is not None:
            result["security_report"] = report
    if "auto_fix" in task:
        auto_fix = _serialize_auto_fix(task["auto_fix"])
        if auto_fix is not None:
            result["auto_fix"] = auto_fix
    return result
