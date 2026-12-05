"""Bounded CLI event observations, never a pre-dispatch web budget.

The observer retains only counters and hashes. COMPLETE describes the JSONL
observation stream, not source quality or provider-internal network retries.
"""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
from time import monotonic
import unicodedata

from backend.common.runtime_diagnostics import classify_failure, preferred_diagnostic

VERSION = "research-execution-v2"
LEGACY_VERSION = "research-execution-v1"
MAX_RECEIPTS = 256
MAX_ITEMS = 1024
MAX_LINE_BYTES = 256 * 1024
MAX_EVENT_LOGS = 128
SOFT_QUERY_LIMIT = 50
EXECUTION_TRANSPORT_HEADER = "X-WealthSail-Execution-Receipt-Reason"
EXECUTION_TRANSPORT_REASONS = frozenset(
    {
        "RECEIPT_SUMMARIZED_SIZE_LIMIT",
        "RECEIPT_OMITTED_SIZE_LIMIT",
    }
)
_HASH = re.compile(r"[a-f0-9]{64}")
_COUNTS = (
    "webToolCalls",
    "searchActions",
    "searchQueries",
    "pageOpens",
    "pageFinds",
    "otherWebActions",
)
_CAPABILITIES = {"preDispatchEnforcement": False, "providerRetriesObservable": False}
_PROOF_STATES = frozenset(
    {
        "COMPLETED_SEARCH",
        "COMPLETED_OPEN",
        "COMPLETED_FIND",
        "UNKNOWN_ACTION",
        "INCOMPLETE",
        "CONFLICT",
        "RECEIPT_LIMIT",
    }
)
_PROOF_BARRIERS = frozenset(
    {
        "UNATTRIBUTED_EVENT",
        "STREAM_TRUNCATED",
        "ITEM_LIMIT_EXCEEDED",
        "TURN_NOT_COMPLETED",
        "THREAD_NOT_STARTED",
        "TURN_FAILED",
        "RECEIPT_SUMMARIZED",
    }
)
_NON_WEB_ITEMS = {
    "agent_message",
    "reasoning",
    "command_execution",
    "file_change",
    "mcp_tool_call",
    "collab_tool_call",
    "todo_list",
    "error",
}
_EVENT_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "error",
        "item.started",
        "item.updated",
        "item.completed",
    }
)
logger = logging.getLogger("wealthsail.codex_execution")
_TOOL_ITEMS = {
    "web_search",
    "command_execution",
    "file_change",
    "mcp_tool_call",
    "collab_tool_call",
}
_PROGRESS_PHASES = frozenset(
    {"MODEL_RUNNING", "WAITING_TOOL", "MODEL_MESSAGE", "TURN_COMPLETED", "TURN_FAILED"}
)

# Closed, whole-query scope aliases: supplier/customer terms and overlapping
# news buckets must not stand in for a frozen industry's own search scope.
_QUERY_SCOPES = {
    "ROBOT": (
        "机器人 具身智能",
        "具身智能 机器人",
        "机器人",
        "人形机器人",
        "具身机器人",
        "robot",
        "robotics",
    ),
    "ROBOTICS_MOBILITY": ("机器人 智能驾驶",),
    "SEMICONDUCTOR_AI": ("半导体 AI算力", "半导体", "semiconductor"),
    "AI": ("人工智能 算力", "人工智能", "artificial intelligence"),
    "RARE_EARTH": ("稀土 永磁 磁材", "稀土", "rare earth"),
    "NONFERROUS": ("有色金属 工业金属 铜 铝", "有色金属", "工业金属", "nonferrous"),
    "RARE_EARTH_METALS": ("稀土 有色金属 产业链",),
    "BROAD": ("宽基 指数 沪深300", "宽基指数"),
    "BANK": ("银行", "banking"),
    "BROKER": ("证券 券商", "券商"),
    "FINTECH": ("金融科技",),
    "ACTIVE_GROWTH": ("成长行业 科技产业",),
    "DEFENCE": ("军工 国防", "军工"),
    "COMMUNICATION": ("通信 5G 光通信", "通信"),
    # Identical labels deliberately stay ambiguous for normalized matching.
    "INNOVATIVE_DRUG": ("创新药 生物医药", "创新药"),
    "DRUG": ("创新药 生物医药", "创新药"),
    "GOLD": ("黄金 金矿", "黄金"),
    "GLOBAL_ENERGY": ("全球能源 石油 天然气", "全球能源"),
    "US_TECH": ("美国科技 纳斯达克", "美国科技"),
    "FINANCIAL": ("银行 券商",),
    "FINANCE_POLICY": ("金融政策 银行 券商",),
    "HEALTHCARE_CLINICAL": ("医药 临床",),
    "GOLD_ENERGY": ("黄金 能源 油气",),
    "AEROSPACE": ("航天 军工", "航天"),
    "CONSUMPTION": ("消费 食品饮料", "消费"),
    "MEMORY": ("存储芯片",),
    "PCB": ("印制电路板", "pcb"),
    "POWER": ("电力 电网", "电力"),
    "SOLID_BATTERY": ("固态电池",),
    "SATELLITE": ("卫星互联网",),
    "LOW_ALTITUDE": ("低空经济",),
    "HK_TECH": ("港股科技",),
    "DIVIDEND": ("红利 低波", "红利"),
    "TRADITIONAL_MEDICINE": ("中药",),
    "COAL": ("煤炭",),
    "GAMING": ("游戏",),
    "CHEMICAL": ("化工",),
}
_QUERY_RISKS = {
    "FINANCING_COOLING": re.compile(
        r"(?:一级市场)?(?:融资|募资)(?:降温/断代|降温|断代|断层|减少|下降|下滑|收缩|放缓|困难)"
        r"|(?:funding|financing)\s+(?:cooling|decline|declining|decrease|decreasing|slowdown)",
        re.I,
    ),
    "LAYOFFS_CLOSURES": re.compile(
        r"欠薪|拖欠(?:工资|薪资)|裁员|倒闭|破产|停业|关停|layoffs?|unpaid wages|bankruptcy|closures?",
        re.I,
    ),
    "ORDER_CUTS": re.compile(
        r"(?:下游)?(?:砍单|削单)|(?:订单|采购)(?:取消|减少|下降|下滑)|取消订单|order cuts?|cancelled orders|canceled orders",
        re.I,
    ),
    "OVERCAPACITY_PRICE_WAR": re.compile(
        r"产能过剩|过剩产能|价格战|降价竞争|price wars?|overcapacity|excess capacity",
        re.I,
    ),
    "PRODUCTION_DELAY": re.compile(
        r"(?:商业化)?(?:量产|商业化|交付)(?:推迟|延期|延后|延迟)|production delays?|commercialization delays?",
        re.I,
    ),
}
_QUERY_NOISE = re.compile(r"最近90天|过去90天|近90天|近期|最新|行业|企业|产业链")
_QUERY_YEAR = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])年?")


def _compact_query_scope(value):
    value = _QUERY_NOISE.sub("", unicodedata.normalize("NFKC", value).casefold())
    return "".join(char for char in value if char.isalnum())


def _query_core(query):
    """Recognize one closed industry/risk core; unknown qualifiers stay unbound.

    Explicit years are retained in the digest. A historical-year search or an
    unsupported date/range cannot certify the frozen current-window task.
    """
    if not isinstance(query, str) or not 1 <= len(query) <= 8192:
        return None
    text = unicodedata.normalize("NFKC", query).casefold()
    risks = [kind for kind, pattern in _QUERY_RISKS.items() if pattern.search(text)]
    if len(risks) != 1:
        return None
    kind = risks[0]
    years = sorted(
        {match.group().removesuffix("年") for match in _QUERY_YEAR.finditer(text)}
    )
    text = _QUERY_YEAR.sub("", _QUERY_RISKS[kind].sub("", text))
    scope = _compact_query_scope(text)
    industries = [
        industry
        for industry, aliases in _QUERY_SCOPES.items()
        if scope in {_compact_query_scope(alias) for alias in aliases}
    ]
    if len(industries) != 1:
        return None
    return industries[0], kind, years


def _query_core_hash(query, task=None):
    core = _query_core(query)
    if core is None or (
        task is not None
        and (task.get("industryId") != core[0] or task.get("kind") != core[1])
    ):
        return None
    return _hash(json.dumps(core, separators=(",", ":")))


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous event object")
        result[key] = value
    return result


def _safe_count(value):
    return value is None or (type(value) is int and 0 <= value <= 1_000_000)


def sanitize_execution_statistics(value):
    """Independent cost metadata cannot introduce query execution proof."""
    if (
        not isinstance(value, dict)
        or value.get("version") != "research-execution-stats-v1"
    ):
        return None
    if not isinstance(value.get("coverage"), str) or value["coverage"] not in {
        "COMPLETE",
        "PARTIAL",
        "UNAVAILABLE",
    }:
        return None
    if (
        value.get("preDispatchEnforcement") is not False
        or value.get("providerRetries") is not None
        or value.get("sourceReferenceReuses") is not None
    ):
        return None
    keys = (
        "completedToolActions",
        "distinctSearchQueries",
        "duplicateSearchQueries",
        "distinctPageTargets",
        "repeatedPageOpens",
    )
    if any(not _safe_count(value.get(key)) for key in keys):
        return None
    return {
        "version": "research-execution-stats-v1",
        "coverage": value["coverage"],
        **{key: value.get(key) for key in keys},
        "sourceReferenceReuses": None,
        "preDispatchEnforcement": False,
        "providerRetries": None,
    }


def _safe_stamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return (
            stamp.isoformat()
            if stamp.tzinfo is not None and stamp.utcoffset() is not None
            else None
        )
    except (ValueError, OverflowError):
        return None


def sanitize_execution_progress(value):
    """Only fixed phases, bounded numbers and aware timestamps leave the CLI."""
    if not isinstance(value, dict) or value.get("version") != "research-progress-v1":
        return None
    phase = value.get("phase")
    if not isinstance(phase, str) or phase not in _PROGRESS_PHASES:
        return None
    started = _safe_stamp(value.get("startedAt"))
    last = _safe_stamp(value.get("lastEventAt"))
    if started is None or (value.get("lastEventAt") is not None and last is None):
        return None
    elapsed = value.get("elapsedMs")
    completed, active = (
        value.get("completedToolActions"),
        value.get("activeToolActions"),
    )
    waiting = value.get("waitingExternalTools")
    if (
        type(elapsed) is not int
        or not 0 <= elapsed <= 1_000_000_000_000
        or not _safe_count(completed)
        or not _safe_count(active)
    ):
        return None
    if type(value.get("modelCompleted")) is not bool or waiting is not (
        bool(active) if active is not None else None
    ):
        return None
    counts = {
        key: value.get(key)
        for key in ("observedSearchQueries", "observedPageOpens", "observedPageFinds")
    }
    if any(not _safe_count(number) for number in counts.values()):
        return None
    return {
        "version": "research-progress-v1",
        "startedAt": started,
        "lastEventAt": last,
        "elapsedMs": elapsed,
        "phase": phase,
        "completedToolActions": completed,
        "activeToolActions": active,
        "waitingExternalTools": waiting,
        "modelCompleted": value["modelCompleted"],
        **counts,
    }


class ExecutionObserver:
    """Consume actual stdout chunks without storing queries, pages or messages."""

    def __init__(self):
        self.pending = b""
        self.discard_line = False
        self.partial = False
        self.recognized = False
        self.thread_started = False
        self.turn_completed = False
        self.items = {}
        self.non_web_ids = set()
        self.proof_barrier = None
        self.counts = dict.fromkeys(_COUNTS, 0)
        self.unknown_actions = False
        self.unknown_events = False
        self.unknown_event_count = 0
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.started_clock = monotonic()
        self.last_event_at = None
        self.phase = "MODEL_RUNNING"
        self.active_tools = set()
        self.completed_tools = set()
        self.page_targets = {}
        self.progress_unknown = False
        self.codex_diagnostic = None
        self.warning_diagnostic = None
        self.logged_events = 0

    def _log_event(self, value):
        elapsed = max(0, int((monotonic() - self.started_clock) * 1000))
        if self.logged_events >= MAX_EVENT_LOGS:
            if self.logged_events == MAX_EVENT_LOGS:
                logger.info(
                    "codex_research_events_suppressed limit=%s elapsed_ms=%s",
                    MAX_EVENT_LOGS,
                    elapsed,
                )
                self.logged_events += 1
            return
        self.logged_events += 1
        kind = value["type"] if value["type"] in _EVENT_TYPES else "UNKNOWN"
        item = value.get("item")
        item_type = item.get("type") if isinstance(item, dict) else None
        if isinstance(item_type, str) and item_type in _NON_WEB_ITEMS | {"web_search"}:
            safe_item_type = item_type
        else:
            safe_item_type = "UNKNOWN" if item is not None else "-"
        logger.info(
            "codex_research_event index=%s event_type=%s item_type=%s elapsed_ms=%s",
            self.logged_events,
            kind,
            safe_item_type,
            elapsed,
        )

    def _observe_progress(self, value):
        self.last_event_at = datetime.now(timezone.utc).isoformat()
        kind = value["type"]
        if kind == "turn.completed":
            self.phase = "TURN_COMPLETED"
        elif kind in {"turn.failed", "error"}:
            self.phase = "TURN_FAILED"
        elif kind in {"item.started", "item.updated", "item.completed"}:
            item = value.get("item")
            if not isinstance(item, dict):
                return
            identity, item_type = item.get("id"), item.get("type")
            if item_type == "agent_message" and kind != "item.completed":
                self.phase = "MODEL_MESSAGE"
            if not isinstance(item_type, str) or item_type not in _TOOL_ITEMS:
                return
            if not isinstance(identity, str) or not 1 <= len(identity) <= 200:
                self.progress_unknown = True
                return
            try:
                identity = _hash(identity)
            except UnicodeError:
                self.progress_unknown = True
                return
            if (
                identity not in self.active_tools | self.completed_tools
                and len(self.active_tools | self.completed_tools) >= MAX_ITEMS
            ):
                self.progress_unknown = True
                return
            if kind == "item.completed":
                self.active_tools.discard(identity)
                self.completed_tools.add(identity)
                self.phase = "WAITING_TOOL" if self.active_tools else "MODEL_RUNNING"
            elif identity not in self.completed_tools:
                self.active_tools.add(identity)
                self.phase = "WAITING_TOOL"

    def statistics(self):
        """Exact repeat observations only; this metadata grants no audit proof.

        Page targets are exact CLI targets. Different URLs/references cannot be
        assumed to identify the same article, and citations are not observable.
        """
        receipt = self.finish()
        counts = receipt["counts"]
        query_count = counts["searchQueries"]
        query_hashes = {
            value for item in self.items.values() for value in item["queryHashes"]
        }
        query_known = query_count is not None and not any(
            item["status"] == "RECEIPT_LIMIT" for item in self.items.values()
        )
        page_count = counts["pageOpens"]
        page_known = (
            page_count is not None
            and len(self.page_targets) == page_count
            and all(self.page_targets.values())
        )
        return {
            "version": "research-execution-stats-v1",
            "coverage": receipt["coverage"],
            "completedToolActions": self._completed_tool_count(),
            "distinctSearchQueries": len(query_hashes) if query_known else None,
            "duplicateSearchQueries": query_count - len(query_hashes)
            if query_known
            else None,
            "distinctPageTargets": len(set(self.page_targets.values()))
            if page_known
            else None,
            "repeatedPageOpens": page_count - len(set(self.page_targets.values()))
            if page_known
            else None,
            "sourceReferenceReuses": None,
            "preDispatchEnforcement": False,
            "providerRetries": None,
        }

    def _completed_tool_count(self):
        return (
            len(self.completed_tools)
            if self.recognized
            and not self.unknown_events
            and not self.progress_unknown
            and not any(item["status"] == "CONFLICT" for item in self.items.values())
            else None
        )

    def progress(self):
        """Small live observation; an event or completed turn is not process exit."""
        active = (
            len(self.active_tools)
            if self.recognized and not self.unknown_events and not self.progress_unknown
            else None
        )
        counts = self.finish()["counts"]
        return {
            "version": "research-progress-v1",
            "startedAt": self.started_at,
            "lastEventAt": self.last_event_at,
            "elapsedMs": max(0, int((monotonic() - self.started_clock) * 1000)),
            "phase": self.phase,
            "completedToolActions": self._completed_tool_count(),
            "activeToolActions": active,
            "waitingExternalTools": bool(active) if active is not None else None,
            "modelCompleted": self.turn_completed,
            "observedSearchQueries": counts["searchQueries"],
            "observedPageOpens": counts["pageOpens"],
            "observedPageFinds": counts["pageFinds"],
        }

    def _damage(self, reason="UNATTRIBUTED_EVENT"):
        self.partial = self.unknown_events = True
        self.proof_barrier = self.proof_barrier or reason

    def _unknown_event(self, item=None):
        # An intact but unknown event is a diagnostic gap, not evidence that an
        # independently completed action did not execute. Its own identity can
        # never acquire a proof, including if another event reuses that ID.
        self.partial = self.unknown_events = True
        self.unknown_event_count = min(1_000_000, self.unknown_event_count + 1)
        identity = item.get("id") if isinstance(item, dict) else None
        if not isinstance(identity, str) or not 1 <= len(identity) <= 200:
            return
        try:
            identity = _hash(identity)
        except UnicodeError:
            self._damage()
            return
        if identity not in self.non_web_ids and len(self.non_web_ids) >= MAX_ITEMS:
            self._damage("ITEM_LIMIT_EXCEEDED")
            return
        self.non_web_ids.add(identity)
        if identity in self.items:
            self.items[identity].update(
                status="CONFLICT", queryHashes=[], queryCoreHashes={}
            )

    def feed(self, chunk):
        if not isinstance(chunk, bytes):
            self._damage()
            return
        for index, part in enumerate(chunk.split(b"\n")):
            if index:
                if not self.discard_line:
                    self._line(self.pending)
                self.pending, self.discard_line = b"", False
            if not self.discard_line:
                if len(self.pending) + len(part) > MAX_LINE_BYTES:
                    self.pending, self.discard_line, self.partial = b"", True, True
                    self._damage("STREAM_TRUNCATED")
                else:
                    self.pending += part

    def _line(self, line):
        if not line.strip():
            return
        try:
            value = json.loads(line, object_pairs_hook=_unique_object)
        except (ValueError, UnicodeError, RecursionError):
            self._damage()
            return
        if not isinstance(value, dict):
            self._damage()
            return
        kind = value.get("type")
        if not isinstance(kind, str):
            self._damage()
            return
        self._log_event(value)
        self._observe_progress(value)
        if kind == "thread.started":
            self.recognized = self.thread_started = True
        elif kind == "turn.started":
            self.recognized = True
        elif kind == "turn.completed":
            self.recognized = self.turn_completed = True
        elif kind in {"turn.failed", "error"}:
            self.recognized = self.partial = True
            self.proof_barrier = self.proof_barrier or "TURN_FAILED"
            self.codex_diagnostic = preferred_diagnostic(
                classify_failure(value, origin="CLI", stage="CLI_STDOUT"),
                self.codex_diagnostic,
            )
        elif kind in {"item.started", "item.updated", "item.completed"}:
            self.recognized = True
            item = value.get("item")
            if not isinstance(item, dict):
                self._damage()
                return
            if kind == "item.completed" and item.get("type") == "error":
                self.warning_diagnostic = preferred_diagnostic(
                    classify_failure(item, origin="CLI", stage="CLI_STDOUT"),
                    self.warning_diagnostic,
                )
            if item.get("type") != "web_search":
                if not isinstance(item.get("type"), str):
                    self._damage()
                elif item["type"] not in _NON_WEB_ITEMS:
                    self._unknown_event(item)
                elif isinstance(item.get("id"), str):
                    try:
                        non_web_id = _hash(item["id"])
                        previous = self.items.get(non_web_id)
                    except UnicodeError:
                        self._damage()
                        return
                    if non_web_id not in self.non_web_ids:
                        if len(self.non_web_ids) >= MAX_ITEMS:
                            self._damage("ITEM_LIMIT_EXCEEDED")
                            return
                        self.non_web_ids.add(non_web_id)
                    if previous is not None:
                        previous.update(
                            status="CONFLICT", queryHashes=[], queryCoreHashes={}
                        )
                        self.partial = True
                return
            identity = item.get("id")
            if not isinstance(identity, str) or not 1 <= len(identity) <= 200:
                self._damage()
                return
            try:
                identity = _hash(identity)
            except UnicodeError:
                self._damage()
                return
            if identity not in self.items:
                if len(self.items) >= MAX_ITEMS:
                    self._damage("ITEM_LIMIT_EXCEEDED")
                    return
                self.items[identity] = {
                    "fingerprint": None,
                    "status": "INCOMPLETE",
                    "queryHashes": [],
                    "queryCoreHashes": {},
                }
                self.counts["webToolCalls"] += 1
            if identity in self.non_web_ids:
                self.items[identity].update(
                    status="CONFLICT", queryHashes=[], queryCoreHashes={}
                )
                self.partial = True
                return
            if kind != "item.completed":
                return
            action = item.get("action")
            fingerprint = _hash(json.dumps(action, sort_keys=True))
            previous = self.items[identity]
            if previous["fingerprint"] is not None:
                if previous["fingerprint"] != fingerprint:
                    previous.update(
                        status="CONFLICT", queryHashes=[], queryCoreHashes={}
                    )
                    self.partial = True
                return
            previous["fingerprint"] = fingerprint
            if previous["status"] == "CONFLICT":
                return
            action_type = action.get("type") if isinstance(action, dict) else None
            if action_type == "search":
                query, queries = action.get("query"), action.get("queries")
                if queries is None and isinstance(query, str):
                    queries = [query]
                if (
                    not isinstance(queries, list)
                    or not queries
                    or len(queries) > 256
                    or any(
                        not isinstance(row, str) or not row or len(row) > 8192
                        for row in queries
                    )
                    or (
                        query is not None
                        and (not isinstance(query, str) or query not in queries)
                    )
                ):
                    self.partial = self.unknown_actions = True
                    previous["status"] = "UNKNOWN_ACTION"
                    return
                self.counts["searchActions"] += 1
                self.counts["searchQueries"] += len(queries)
                try:
                    query_hashes = dict.fromkeys(_hash(row) for row in queries)
                except UnicodeError:
                    self.partial = self.unknown_actions = True
                    previous["status"] = "UNKNOWN_ACTION"
                    return
                retained = sum(len(row["queryHashes"]) for row in self.items.values())
                if retained + len(query_hashes) > MAX_RECEIPTS:
                    previous["status"] = "RECEIPT_LIMIT"
                    self.partial = True
                else:
                    previous.update(
                        status="COMPLETED_SEARCH",
                        queryHashes=list(query_hashes),
                        queryCoreHashes={
                            _hash(query): core
                            for query in queries
                            if (core := _query_core_hash(query)) is not None
                        },
                    )
            elif action_type == "openPage":
                self.counts["pageOpens"] += 1
                previous["status"] = "COMPLETED_OPEN"
                target = action.get("url")
                try:
                    self.page_targets[identity] = (
                        _hash(target)
                        if isinstance(target, str) and 1 <= len(target) <= 8192
                        else None
                    )
                except UnicodeError:
                    self.page_targets[identity] = None
            elif action_type == "findInPage":
                self.counts["pageFinds"] += 1
                previous["status"] = "COMPLETED_FIND"
            else:
                self.counts["otherWebActions"] += 1
                self.partial = self.unknown_actions = True
                previous["status"] = "UNKNOWN_ACTION"
        else:
            self._unknown_event(value.get("item"))

    def finish(self):
        # A trailing unterminated event is not a fully observed JSONL record.
        incomplete = (
            self.partial
            or bool(self.pending.strip())
            or self.discard_line
            or any(value["status"] == "INCOMPLETE" for value in self.items.values())
        )
        complete = (
            self.recognized
            and self.thread_started
            and self.turn_completed
            and not incomplete
        )
        counts = {**self.counts, "providerRetries": None, "clientRetries": 0}
        if not self.recognized or self.unknown_events:
            counts.update(dict.fromkeys(_COUNTS))
        elif self.unknown_actions or any(
            value["status"] in {"INCOMPLETE", "CONFLICT"}
            for value in self.items.values()
        ):
            counts.update(
                dict.fromkeys(
                    ("searchActions", "searchQueries", "pageOpens", "pageFinds")
                )
            )
        barrier = self.proof_barrier
        if self.pending.strip() or self.discard_line:
            barrier = barrier or "STREAM_TRUNCATED"
        if not self.thread_started:
            barrier = barrier or "THREAD_NOT_STARTED"
        if not self.turn_completed:
            barrier = barrier or "TURN_NOT_COMPLETED"
        proofs = [
            {
                "completedItemId": identity,
                "status": row["status"],
                "queryHashes": list(row["queryHashes"]),
                **(
                    {"queryCoreHashes": dict(row["queryCoreHashes"])}
                    if row["queryCoreHashes"]
                    else {}
                ),
            }
            for identity, row in self.items.items()
        ]
        receipts = [
            {"completedItemId": row["completedItemId"], "queryHash": query_hash}
            for row in proofs
            if row["status"] == "COMPLETED_SEARCH"
            for query_hash in row["queryHashes"]
        ]
        return {
            "version": VERSION,
            "observer": "CODEX_EXEC_JSONL",
            "coverage": "COMPLETE"
            if complete
            else "PARTIAL"
            if self.recognized or incomplete
            else "UNAVAILABLE",
            "turnCompleted": self.turn_completed,
            "eventsComplete": complete,
            "capabilities": deepcopy(_CAPABILITIES),
            "counts": counts,
            "queryReceipts": receipts,
            "actionProofs": proofs,
            "proofBarrier": barrier,
            **(
                {"unknownEventCount": self.unknown_event_count}
                if self.unknown_event_count
                else {}
            ),
            "softQueryLimit": SOFT_QUERY_LIMIT,
            "softQueryLimitExceeded": counts["searchQueries"] > SOFT_QUERY_LIMIT
            if counts["searchQueries"] is not None
            else None,
        }


def _sanitize_v1(value):
    """Validate internal metadata strictly; no arbitrary text crosses transport."""
    keys = {
        "version",
        "observer",
        "coverage",
        "turnCompleted",
        "eventsComplete",
        "capabilities",
        "counts",
        "queryReceipts",
        "softQueryLimit",
        "softQueryLimitExceeded",
    }
    if not isinstance(value, dict) or set(value) != keys:
        return None
    if (
        value["version"] != LEGACY_VERSION
        or value["observer"] != "CODEX_EXEC_JSONL"
        or not isinstance(value["coverage"], str)
        or value["coverage"] not in {"COMPLETE", "PARTIAL", "UNAVAILABLE"}
    ):
        return None
    if (
        type(value["turnCompleted"]) is not bool
        or type(value["eventsComplete"]) is not bool
    ):
        return None
    if value["capabilities"] != _CAPABILITIES or any(
        type(row) is not bool for row in value["capabilities"].values()
    ):
        return None
    counts = value["counts"]
    if not isinstance(counts, dict) or set(counts) != {
        *_COUNTS,
        "providerRetries",
        "clientRetries",
    }:
        return None
    if (
        counts["providerRetries"] is not None
        or type(counts["clientRetries"]) is not int
        or counts["clientRetries"] != 0
    ):
        return None
    if any(
        row is not None and (type(row) is not int or not 0 <= row <= 1_000_000)
        for row in (counts[key] for key in _COUNTS)
    ):
        return None
    rows = value["queryReceipts"]
    if (
        not isinstance(rows, list)
        or len(rows) > MAX_RECEIPTS
        or any(
            not isinstance(row, dict)
            or set(row) != {"queryHash", "completedItemId"}
            or any(
                not isinstance(part, str) or not _HASH.fullmatch(part)
                for part in row.values()
            )
            for row in rows
        )
    ):
        return None
    if len({(row["queryHash"], row["completedItemId"]) for row in rows}) != len(rows):
        return None
    if (
        type(value["softQueryLimit"]) is not int
        or value["softQueryLimit"] != SOFT_QUERY_LIMIT
    ):
        return None
    exceeded = (
        counts["searchQueries"] > SOFT_QUERY_LIMIT
        if counts["searchQueries"] is not None
        else None
    )
    if value["softQueryLimitExceeded"] is not exceeded:
        return None
    if value["coverage"] == "COMPLETE" and (
        not value["turnCompleted"]
        or not value["eventsComplete"]
        or any(counts[key] is None for key in _COUNTS)
        or len(rows) > counts["searchQueries"]
    ):
        return None
    item_count = len({row["completedItemId"] for row in rows})
    if any(
        counts[key] is not None and counts[key] < size
        for key, size in (
            ("webToolCalls", item_count),
            ("searchActions", item_count),
            ("searchQueries", len(rows)),
        )
    ):
        return None
    if value["eventsComplete"] is not (value["coverage"] == "COMPLETE"):
        return None
    if value["coverage"] == "COMPLETE" and (
        counts["otherWebActions"] != 0
        or counts["webToolCalls"]
        != sum(
            counts[key]
            for key in ("searchActions", "pageOpens", "pageFinds", "otherWebActions")
        )
        or counts["searchActions"] != item_count
        or not counts["searchActions"]
        <= counts["searchQueries"]
        <= counts["searchActions"] * 256
    ):
        return None
    return deepcopy(value)


def sanitize_execution_receipt(value):
    """Read v1 unchanged; v2 proves each action independently of coverage."""
    if not isinstance(value, dict):
        return None
    if value.get("version") == LEGACY_VERSION:
        return _sanitize_v1(value)
    if (
        value.get("version") != VERSION
        or not {"actionProofs", "proofBarrier"} <= value.keys()
    ):
        return None
    base = {
        key: row
        for key, row in value.items()
        if key not in {"actionProofs", "proofBarrier", "unknownEventCount"}
    }
    base["version"] = LEGACY_VERSION
    if _sanitize_v1(base) is None:
        return None
    unknown_count = value.get("unknownEventCount", 0)
    if (
        type(unknown_count) is not int
        or not 0 <= unknown_count <= 1_000_000
        or (unknown_count and value["coverage"] != "PARTIAL")
    ):
        return None
    barrier = value["proofBarrier"]
    if barrier is not None and (
        not isinstance(barrier, str) or barrier not in _PROOF_BARRIERS
    ):
        return None
    proofs = value["actionProofs"]
    if not isinstance(proofs, list) or len(proofs) > MAX_ITEMS:
        return None
    identities, projected = set(), []
    for proof in proofs:
        if not isinstance(proof, dict) or set(proof) not in (
            {"completedItemId", "status", "queryHashes"},
            {"completedItemId", "status", "queryHashes", "queryCoreHashes"},
        ):
            return None
        identity, status, hashes = (
            proof["completedItemId"],
            proof["status"],
            proof["queryHashes"],
        )
        if (
            not isinstance(identity, str)
            or not _HASH.fullmatch(identity)
            or identity in identities
            or not isinstance(status, str)
            or status not in _PROOF_STATES
            or not isinstance(hashes, list)
            or len(hashes) > MAX_RECEIPTS
            or any(
                not isinstance(row, str) or not _HASH.fullmatch(row) for row in hashes
            )
            or len(set(hashes)) != len(hashes)
            or (bool(hashes) != (status == "COMPLETED_SEARCH"))
        ):
            return None
        cores = proof.get("queryCoreHashes", {})
        if (
            not isinstance(cores, dict)
            or len(cores) > len(hashes)
            or any(
                query_hash not in hashes
                or not isinstance(core, str)
                or not _HASH.fullmatch(core)
                for query_hash, core in cores.items()
            )
        ):
            return None
        identities.add(identity)
        projected.extend(
            {"completedItemId": identity, "queryHash": query_hash}
            for query_hash in hashes
        )
    if projected != value["queryReceipts"]:
        return None
    counts = value["counts"]
    if counts["webToolCalls"] is not None and counts["webToolCalls"] < len(proofs):
        return None
    if barrier is None and (
        not value["turnCompleted"]
        or value["coverage"] == "UNAVAILABLE"
        or (
            counts["webToolCalls"] != len(proofs)
            and not (unknown_count and counts["webToolCalls"] is None)
        )
    ):
        return None
    if value["coverage"] == "COMPLETE" and (
        barrier is not None
        or any(
            row["status"]
            not in {"COMPLETED_SEARCH", "COMPLETED_OPEN", "COMPLETED_FIND"}
            for row in proofs
        )
    ):
        return None
    if value["coverage"] == "UNAVAILABLE" and proofs:
        return None
    return deepcopy(value)


def summarize_execution_receipt(value):
    """Keep bounded observed counters, explicitly withholding every proof."""
    receipt = sanitize_execution_receipt(value)
    if receipt is None:
        return None
    receipt.update(coverage="PARTIAL", eventsComplete=False, queryReceipts=[])
    if receipt["version"] == VERSION:
        receipt.update(actionProofs=[], proofBarrier="RECEIPT_SUMMARIZED")
    return sanitize_execution_receipt(receipt)


def _usable_query_hashes(receipt):
    if receipt is None or not receipt["turnCompleted"]:
        return None
    if receipt["version"] == LEGACY_VERSION:
        if receipt["coverage"] != "COMPLETE":
            return None
    elif receipt["proofBarrier"] is not None:
        return None
    return {row["queryHash"] for row in receipt["queryReceipts"]}


def executed_task_ids(receipt, manifest):
    """Bind observed exact queries or a closed frozen industry/risk query core."""
    receipt = sanitize_execution_receipt(receipt)
    hashes = _usable_query_hashes(receipt)
    if hashes is None:
        return set()
    tasks = manifest.get("tasks") if isinstance(manifest, dict) else None
    if not isinstance(tasks, list) or len(tasks) > 50:
        return set()
    return _matched_query_tasks(receipt, tasks, hashes)[0]


def _matched_query_tasks(receipt, tasks, hashes):
    cores = {}
    if receipt["version"] == VERSION:
        for proof in receipt["actionProofs"]:
            for query_hash, core in proof.get("queryCoreHashes", {}).items():
                cores.setdefault(core, set()).add(query_hash)
    matched_tasks, matched_hashes = set(), set()
    for task in tasks:
        if (
            not isinstance(task, dict)
            or not isinstance(task.get("taskId"), str)
            or not isinstance(task.get("query"), str)
        ):
            continue
        try:
            query_hash = _hash(task["query"])
            core = _query_core_hash(task["query"], task)
        except UnicodeError:
            continue
        matching = ({query_hash} & hashes) | cores.get(core, set())
        if matching:
            matched_tasks.add(task["taskId"])
            matched_hashes.update(matching)
    return matched_tasks, matched_hashes


def sanitize_execution_transport_reason(value):
    """Only fixed transport diagnostics may cross the internal boundary."""
    return (
        value
        if isinstance(value, str) and value in EXECUTION_TRANSPORT_REASONS
        else None
    )


def execution_match_stats(receipt, manifest):
    """Describe observed exact/core associations, never a model assertion.

    Hash counts are unique query hashes, while observedQueryCount retains the
    actual query counter. Unmatched searches can include general macro research.
    """
    receipt = sanitize_execution_receipt(receipt)
    output = {
        "version": "research-execution-match-v1",
        "classification": "EXECUTION_UNVERIFIED",
        "plannedTaskCount": None,
        "matchedTaskCount": 0,
        "observedQueryCount": receipt["counts"]["searchQueries"] if receipt else None,
        "matchedQueryHashCount": None,
        "unmatchedQueryHashCount": None,
    }
    tasks = manifest.get("tasks") if isinstance(manifest, dict) else None
    if (
        not isinstance(tasks, list)
        or len(tasks) > 50
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("taskId"), str)
            or not isinstance(row.get("query"), str)
            for row in tasks
        )
        or len({row["taskId"] for row in tasks}) != len(tasks)
    ):
        return output
    try:
        for row in tasks:
            row["query"].encode("utf-8")
    except UnicodeError:
        return output
    output["plannedTaskCount"] = len(tasks)
    observed_hashes = _usable_query_hashes(receipt)
    if observed_hashes is None or (
        not observed_hashes and receipt["coverage"] != "COMPLETE"
    ):
        return output
    matched_tasks, matched_hashes = _matched_query_tasks(
        receipt, tasks, observed_hashes
    )
    unmatched = observed_hashes - matched_hashes
    matched_task_count = len(matched_tasks)
    output.update(
        classification="EXECUTION_UNMATCHED"
        if unmatched
        else "EXECUTION_PARTIALLY_MATCHED"
        if observed_hashes and matched_task_count < len(tasks)
        else "EXECUTION_MATCHED"
        if observed_hashes
        else "EXECUTION_NOT_OBSERVED",
        matchedTaskCount=matched_task_count,
        matchedQueryHashCount=len(matched_hashes),
        unmatchedQueryHashCount=len(unmatched),
    )
    return output
