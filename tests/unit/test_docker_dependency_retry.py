"""Execute the dependency RUN against inert pip/sleep commands, without Docker."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash") if os.name != "nt" else r"C:\Program Files\Git\bin\bash.exe"
pytestmark = pytest.mark.skipif(
    not BASH or not Path(BASH).is_file(), reason="local Bash fixture required"
)
INDEX_URL = "https://packages.example.test/simple"


def dependency_run():
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    instructions = dockerfile.replace("\\\n", " ").splitlines()
    matches = [
        line.removeprefix("RUN ")
        for line in instructions
        if line.startswith("RUN ") and "-r requirements.txt" in line
    ]
    assert len(matches) == 1, "one executable dependency installation RUN is required"
    return matches[0]


def run_install(tmp_path, failures):
    fixture = r"""
pip_attempt=0
python() {
    pip_attempt=$((pip_attempt + 1))
    printf '%s\n' "$@" > "pip-arguments-$pip_attempt.txt"
    if [ "$pip_attempt" -le "$FAILING_PIP_CALLS" ]; then
        printf '%s\n' 'ssl.SSLError: [SSL] record layer failure' >&2
        return 2
    fi
    return 0
}
sleep() { printf '%s\n' "$@" >> sleep-arguments.txt; }
"""
    env = dict(os.environ, PIP_INDEX_URL=INDEX_URL, FAILING_PIP_CALLS=str(failures))
    env.pop("BASH_ENV", None)
    env.pop("ENV", None)
    result = subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", fixture + "\n" + dependency_run()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    calls = [
        path.read_text(encoding="utf-8").splitlines()
        for path in sorted(tmp_path.glob("pip-arguments-*.txt"))
    ]
    sleep_file = tmp_path / "sleep-arguments.txt"
    waits = sleep_file.read_text(encoding="utf-8").splitlines() if sleep_file.exists() else []
    return result, calls, waits


@pytest.mark.parametrize(
    ("failures", "attempts", "waits"),
    [(0, 1, []), (1, 2, ["5"]), (2, 3, ["5", "10"])],
)
def test_dependency_install_retries_download_failures_and_stops_on_success(
    tmp_path, failures, attempts, waits
):
    result, calls, actual_waits = run_install(tmp_path, failures)

    assert result.returncode == 0, result.stderr
    assert len(calls) == attempts
    assert actual_waits == waits
    for args in calls:
        assert args == [
            "-m", "pip", "install", "--index-url", INDEX_URL,
            "--timeout", "30", "--retries", "3", "-r", "requirements.txt",
        ]


def test_dependency_install_fails_the_build_after_three_failed_downloads(tmp_path):
    result, calls, waits = run_install(tmp_path, failures=10)

    assert result.returncode != 0
    assert len(calls) == 3
    assert waits == ["5", "10"]
