from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid

from .core import AgentError, capture


def docker_env():
    return {key: value for key, value in os.environ.items()
            if key.upper() not in {"GITHUB_TOKEN", "GITHUB_READ_TOKEN", "DEEPSEEK_API_KEY",
                                   "ISSUE_AGENT_WEBHOOK_SECRET"}}


class DockerRunner:
    name = "docker"

    def identify(self, profile):
        try:
            result = capture(["docker", "image", "inspect", "--format", "{{.Id}}", profile.image],
                             timeout=15, limit=1000, env=docker_env())
        except FileNotFoundError as exc:
            raise AgentError("Docker CLI is unavailable") from exc
        image = result.output.decode(errors="replace").strip()
        if result.code or result.timed_out or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise AgentError("Docker image is unavailable. Start Docker and build the sandbox image.")
        return image

    def run(self, profile, image: str, snapshot: bytes) -> dict:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise AgentError("invalid pinned sandbox image ID")
        name = "issue-agent-" + uuid.uuid4().hex
        archive_sha = hashlib.sha256(snapshot).hexdigest()
        args = [
            "docker", "run", "--rm", "--name", name, "--pull", "never",
            "--network", "none", "--read-only", "--cap-drop", "ALL", "--log-driver", "none",
            "--security-opt", "no-new-privileges", "--user", "10001:10001", "--pids-limit", "64",
            "--cpus", "1", "--memory", "512m", "--memory-swap", "512m",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=96m,mode=1777", "-i",
            "--entrypoint", "/usr/local/bin/python", image,
            "-I", "/opt/issue-agent/worker.py", profile.tests, archive_sha, str(profile.test_timeout),
        ]
        start = time.monotonic()
        try:
            result = capture(args, timeout=profile.test_timeout, limit=24_000,
                             input_data=snapshot, env=docker_env())
        except FileNotFoundError as exc:
            raise AgentError("Docker CLI is unavailable") from exc
        if result.timed_out:
            cleanup = capture(["docker", "rm", "-f", name], timeout=8, limit=1000, env=docker_env())
            message = cleanup.output.decode(errors="replace")
            if cleanup.timed_out or (cleanup.code and "No such container" not in message):
                raise AgentError(f"sandbox cleanup failed for {name}")
        log = result.output.decode(errors="replace")
        if not result.timed_out and (result.code in (12, 125, 126, 127) or result.code < 0):
            raise AgentError(f"Docker setup or input failed ({result.code}): {log[:600]}")
        report = {}
        before, marker, after = log.rpartition("\nISSUE_AGENT_REPORT ")
        if marker and not result.truncated:
            try:
                report = json.loads(after)
                log = before.strip()
            except json.JSONDecodeError:
                pass
        has_pass = (
            result.code == 0 and not result.truncated and isinstance(report, dict)
            and report.get("pytest_exit") == 0
            and report.get("tests", 0) > report.get("skipped", 0)
            and not report.get("errors") and not report.get("failures")
        )
        status = "timeout" if result.timed_out or result.code == 13 else "passed" if has_pass else "failed"
        return {
            "status": status, "exit_code": result.code, "sandbox": image,
            "archive_sha256": archive_sha, "output_truncated": result.truncated, "output": log,
            "pytest": report, "duration_ms": round((time.monotonic() - start) * 1000),
        }
