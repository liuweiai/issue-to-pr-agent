"""Trusted image entry point. Candidate files arrive as a ZIP over stdin."""

import hashlib
import io
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


def main():
    tests, expected_sha, *timeout = sys.argv[1:]
    data = sys.stdin.buffer.read(10 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != expected_sha:
        return 12
    root = Path("/tmp/repo")
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        bundle.extractall(root)
    if not (root / tests).is_dir():
        return 12
    xml = Path("/tmp/result.xml")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--color=no", "-p", "no:cacheprovider",
             "-c", "/opt/issue-agent/pytest.ini", "--rootdir=.", f"--junitxml={xml}", tests],
            cwd=root, env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                           "PYTHONPATH": "/tmp/repo:/tmp/repo/src",
                           "PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp"},
            timeout=int(timeout[0]) if timeout else 35,
        )
    except subprocess.TimeoutExpired:
        print("pytest exceeded the sandbox deadline", flush=True)
        return 13
    counts = {}
    if xml.is_file() and xml.stat().st_size < 2_000_000:
        try:
            suites = ET.parse(xml).getroot().findall("testsuite")
            counts = {key: sum(int(suite.attrib.get(key, 0)) for suite in suites)
                      for key in ("tests", "failures", "errors", "skipped")}
            if tests == "issue_agent_reproduction":
                properties = [prop.get("value") for suite in suites for prop in
                              suite.findall("./testcase/properties/property[@name='issue_observed_json']")]
                if len(properties) == 1 and properties[0] is not None and len(properties[0]) <= 4096:
                    counts["issue_observed_json"] = properties[0]
        except (ET.ParseError, ValueError):
            pass
    print("ISSUE_AGENT_REPORT " + json.dumps({"pytest_exit": result.returncode, **counts}), flush=True)
    if result.returncode == 0:
        return 0 if counts and counts["tests"] > counts["skipped"] and not (
            counts["failures"] or counts["errors"]
        ) else 11
    return 10


if __name__ == "__main__":
    sys.exit(main())
