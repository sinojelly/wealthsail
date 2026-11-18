# Codex CLI 研究失败排查

在 NAS 终端查看失败时段的 Worker 和 Runner 日志。以下时段为 2026 年 11 月 17 日北京时间。

```sh
for service in worker codex-runner; do
  sudo docker logs --timestamps \
    --since '2026-11-17T07:00:00+08:00' \
    --until '2026-11-17T07:05:00+08:00' \
    "wealthsail-${service}-1" 2>&1 |
    grep -E 'daily_research_|codex_execution_failed|runtime_stage=|reason_code='
done
```

用 `run_id` 核对 Worker 记录，再按时间匹配 Runner 记录。`CLI_FAILED_UNCLASSIFIED` 表示现有日志没有识别出具体原因。历史日志仅保留诊断字段，无法从中还原原始 CLI 错误。

## 2026 年 11 月 18 日定位结果

同一个 Runner 的 `plain` 探针完成，`schema` 探针返回 HTTP 400，错误代码为 `invalid_json_schema`，明确指出正式报告 schema 的 `required` 缺少 `cycleInsights`。该字段在 11 月 14 日的 `1b9f240` 中加入，原来的 `object | None` 还会生成空的 schema 分支。

修复后的模型请求使用明确的周期字段类型，并让所有对象的 `required` 覆盖其属性。无证据的周期维度可返回 `null`，列表可为空。历史报告的读取和内容修复继续使用兼容模型。诊断识别嵌套在 CLI 事件 `message` 中的供应商 JSON 错误，将这种失败显示为 `CLI_SCHEMA_INVALID` 并保留 HTTP 400。

本次 `stderr_tail` 同时出现模型目录刷新超时，正式 schema 请求已有明确的 400 拒绝响应。后续验证先核对修复后的 schema 能否完成。

把本地提交同步到 NAS 并按现有版本更新流程重新构建和启动后端及前端服务后，先运行下面的 `schema` 探针。确认 `cli_exit=0`、`output_written=True` 和 `turn.completed`，再由管理员在页面手动触发完整研究。探针复用当前容器代码，更新源码后需要重建服务才能验证新 schema。

## 验证当前模型请求

下面的命令从运行中的 Runner 发起一次短模型请求，复用部署的 CLI、模型配置、认证环境和研究隔离参数。它会消耗少量模型额度。探针使用临时目录，不经过每日研究调度，不写报告或冷却记录。请在 NAS 终端查看输出，分享前删除 URL、请求 ID、凭据和账户信息。

```sh
sudo docker exec -i wealthsail-codex-runner-1 python - plain <<'PY'
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from backend.integrations.codex_research import _isolation_arguments, public_environment

mode = sys.argv[1]
if mode not in {"plain", "schema"}:
    raise SystemExit("expected plain or schema")
model = (os.getenv("DAILY_RESEARCH_MODEL") or "").strip() or (
    os.getenv("CODEX_MODEL") or ""
).strip()

with tempfile.TemporaryDirectory(prefix="wealthsail-codex-probe-") as directory:
    root = Path(directory)
    output = root / "last.txt"
    args = [
        os.getenv("CODEX_PATH", "/usr/local/bin/codex"),
        "--search", "--ask-for-approval", "never", *_isolation_arguments(),
        "exec", "--sandbox", "read-only", "--ephemeral", "--ignore-user-config",
        "--skip-git-repo-check", "--output-last-message", str(output), "--json",
    ]
    prompt = "Reply with just OK. Do not use any tool."
    if mode == "schema":
        from backend.macro.daily_research import REPORT_SCHEMA

        schema = root / "schema.json"
        schema.write_text(json.dumps(REPORT_SCHEMA, ensure_ascii=False), encoding="utf-8")
        args.extend(["--output-schema", str(schema)])
        prompt = "Produce the shortest synthetic JSON that satisfies the supplied schema. Do not use any tool."
    if model:
        args.extend(["--model", model])

    print(f"mode={mode} model={model or 'CLI default'}", flush=True)
    try:
        result = subprocess.run(
            args + ["-"], cwd=directory, env=public_environment(os.environ, directory),
            input=prompt.encode(), capture_output=True, timeout=90,
        )
    except subprocess.TimeoutExpired:
        print("probe_timeout=90s")
        raise SystemExit(124)

    print(f"cli_exit={result.returncode} output_written={output.is_file()}")
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind in {"error", "turn.failed"}:
            detail = event.get("error") if kind == "turn.failed" else event
            message = detail.get("message") if isinstance(detail, dict) else None
            if isinstance(message, str):
                print(json.dumps({"event": kind, "message": message[:1500]}))
        elif kind in {"thread.started", "turn.started", "turn.completed"}:
            print(kind)
    if result.returncode and result.stderr:
        print(json.dumps({"stderr_tail": result.stderr[-1500:].decode("utf-8", "replace")}))
    raise SystemExit(result.returncode)
PY
```

- `plain` 失败时，先根据 `error`、`turn.failed` 和 `stderr_tail` 定位。该模式无需研究输出 schema。
- `plain` 成功后，可把命令第一行的 `plain` 改为 `schema`，用部署代码中的正式输出 schema 发起第二次探针。若这次才失败，查看是否返回了明确的 schema 拒绝消息。
- 探针成功只证明当前这次请求可运行。完整日报还依赖实时报文、搜索和验收，历史失败仍需结合当时的证据判断。

## 2026 年 11 月 18 日完整研究超时

执行 `0a03ecd5-3090-45ac-af2d-df5dc350acfd` 的 Worker、Runner 和 API 均运行 `a21301e`。容器没有重启或 OOM。研究模型总时限配置为 1200 秒，流水线总时限为 7200 秒。CLI 观测于北京时间 07:01:17 开始，最后一个可解析事件在 07:01:26，07:21:17 达到 CLI 总时限。Worker 于 07:21:19 确认进程已退出，数据库占用随后以 `REMOTE_RUNNER` 回执释放。

当前容器的报告 schema 已包含 `required.cycleInsights`，本次账户查询均成功。保存的调用观测没有模型完成事件，搜索和工具计数为未知，Codex 持久日志库在该时段也没有记录。现有证据尚不能确定等待发生在模型、网络或搜索工具。

同步当前源码后，在 NAS 项目根目录运行下面的短探针。命令通过标准输入把本地脚本传入已运行的容器，使用该容器的模型和报告 schema。每次探针会发起真实合成模型请求并消耗额度。

```sh
sudo docker exec -i wealthsail-codex-runner-1 python - schema < scripts/diagnose_codex_research.py
```

如果 schema 探针完成，再执行一次搜索探针。

```sh
sudo docker exec -i wealthsail-codex-runner-1 python - search < scripts/diagnose_codex_research.py
```

新脚本在超时时保留部分事件、CLI 警告和 stderr 线索，并记录总耗时和事件顺序。默认每次最多等待 90 秒。分享输出前核对账户信息。schema 完成而 search 超时时，继续核对搜索路径的错误；两者都完成时，继续针对完整研究输入和长推理耗时定位。短探针的完成不能代替完整研究验收。

用户晚间复核得到 schema 探针 31.55 秒完成、search 探针 30.38 秒完成并观察到一次网页搜索。两次均出现模型目录刷新超时日志，说明该条日志可以与成功推理同时出现。它本身不足以解释早间整份研究超时。

本次冻结原始包约 2.05 MB，按当前部署代码重建的完整提示为 499,676 字节。11 月 13 日成功任务的旧包按当前代码重建为 513,208 字节；该值用于对照当前投影，不代表当时原始提示字节数。本次冻结反方任务仍为 5 个行业、每行业 5 条查询，另有 3 条宏观查询。这些数量没有证明输入大小或任务扩张导致超时。

两个单项均成功后，测试同一次调用同时搜索和输出正式 schema 的路径。

```sh
sudo docker exec -i wealthsail-codex-runner-1 python - schema-search < scripts/diagnose_codex_research.py
```

该探针只请求一次搜索和最短的合成 JSON。若完成，后续应复用被冻结的完整输入诊断长上下文和真实研究工作量；若超时，检查它停在搜索完成之前还是之后。两种情况均保留部分事件，不能仅凭超时断言某个上游组件发生故障。
