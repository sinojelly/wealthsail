"""Run a short synthetic CLI probe inside the deployed NAS Runner.

Usage from the NAS source directory:
docker exec -i wealthsail-codex-runner-1 python - schema < scripts/diagnose_codex_research.py
"""

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time


def safe_text(value):
    text = str(value)[:2000]
    text = re.sub(r"https?://[^\s\"<>]+", "[url]", text)
    text = re.sub(r"(?i)bearer\s+[^\s,]+", "Bearer [redacted]", text)
    text = re.sub(
        r"(?i)((?:token|api_key|authorization|cookie)\s*[:=]\s*)[^\s,]+",
        r"\1[redacted]",
        text,
    )
    return re.sub(r"\b(?:sk-[A-Za-z0-9_-]+|eyJ[A-Za-z0-9_.-]{25,})\b", "[redacted]", text)


def show_events(stdout):
    for index, line in enumerate(stdout.splitlines(), 1):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            print(json.dumps({"line": index, "event": "UNPARSEABLE"}), flush=True)
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        row = {"line": index, "event": safe_text(kind)}
        item = event.get("item")
        if isinstance(item, dict):
            row["itemType"] = safe_text(item.get("type"))
        detail = event.get("error") if kind == "turn.failed" else event
        if isinstance(item, dict) and item.get("type") == "error":
            detail = item
        if isinstance(detail, dict) and (
            kind in {"error", "turn.failed"}
            or isinstance(item, dict) and item.get("type") == "error"
        ):
            row["message"] = safe_text(detail.get("message", ""))
        print(json.dumps(row, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plain", "schema", "search", "schema-search"))
    parser.add_argument("--timeout", type=float, default=90)
    options = parser.parse_args()
    if not 1 <= options.timeout <= 1200:
        parser.error("timeout must be between 1 and 1200 seconds")

    from backend.integrations.codex_research import _isolation_arguments, public_environment

    model = (os.getenv("DAILY_RESEARCH_MODEL") or "").strip() or (os.getenv("CODEX_MODEL") or "").strip()
    with tempfile.TemporaryDirectory(prefix="wealthsail-codex-probe-") as directory:
        root = Path(directory)
        output = root / "last.txt"
        args = [
            os.getenv("CODEX_PATH", "/usr/local/bin/codex"), "--search",
            "--ask-for-approval", "never", *_isolation_arguments(), "exec",
            "--sandbox", "read-only", "--ephemeral", "--ignore-user-config",
            "--skip-git-repo-check", "--output-last-message", str(output), "--json",
        ]
        prompt = "Reply with just OK. Do not use any tool."
        if options.mode in {"schema", "schema-search"}:
            from backend.macro.daily_research import REPORT_SCHEMA

            schema = root / "schema.json"
            schema.write_text(json.dumps(REPORT_SCHEMA, ensure_ascii=False), encoding="utf-8")
            args.extend(["--output-schema", str(schema)])
            prompt = "Produce the shortest synthetic JSON that satisfies the supplied schema. Do not use any tool."
            if options.mode == "schema-search":
                prompt = (
                    "Use web search exactly once to find the official Federal Reserve home page. "
                    "Then output the shortest JSON satisfying the supplied schema, including that page in sources. "
                    "Use empty arrays for unrelated lists and null where permitted. Do not make other tool calls."
                )
        elif options.mode == "search":
            prompt = "Use web search once to find the official Federal Reserve home page. Reply with its title and URL only."
        if model:
            args.extend(["--model", model])
        print(f"mode={options.mode} model={model or 'CLI default'} timeout={options.timeout}s", flush=True)
        started = time.monotonic()
        process = subprocess.Popen(
            args + ["-"], cwd=directory, env=public_environment(os.environ, directory),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        timed_out = False
        try:
            stdout, stderr = process.communicate(prompt.encode(), timeout=options.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
        print(json.dumps({
            "cli_exit": process.returncode, "timed_out": timed_out,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "output_written": output.is_file(), "stdout_bytes": len(stdout), "stderr_bytes": len(stderr),
        }), flush=True)
        show_events(stdout)
        if stderr:
            print(json.dumps({"stderr_tail": safe_text(stderr[-2000:].decode("utf-8", "replace"))}), flush=True)
        return 124 if timed_out else process.returncode


if __name__ == "__main__":
    raise SystemExit(main())
