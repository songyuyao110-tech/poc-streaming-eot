"""C1/C2: text stand-in -> KEV two-stage scores -> top-k schemas -> one next-step decision.

The PoC has exactly one tool set: `core_score` (242 tools / 17 domains), read from
`fixtures/tools-core-score.yaml` plus its generated domain descriptions. Tool/domain counts are
always taken from the loaded registry snapshot, never hardcoded.
"""
from __future__ import annotations

import argparse
import atexit
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import statistics
import time
import uuid

from app import bootstrap
sys.path.insert(0, str(Path(__file__).resolve().parent))
POC_ROOT = bootstrap.POC_ROOT
ROOT = bootstrap.install()          # 上游仓库根：model_clients / registry / 语料 fixtures
sys.dont_write_bytecode = True

import httpx2
import yaml
from jsonschema import Draft202012Validator
from model_clients import (MULTIDOMAIN_CONTROLS, ModelError, slow_turn,
                           multidomain_disclosure, validate_multidomain_arguments)
from registry import load_registry
from decisions import Tool, mixed_questions

KEV_BASE = "http://127.0.0.1:8009"
# 2026-11-03：判停换成 StartLux-Decision（8009 单服务）后，旧 kev-latest 专用隧道（8010）已退役。
# 这里保留 KEV_EOT_BASE 是为了二次确认（confirm_gate）这条更早的调用：它同样发 noul 问题，
# 默认改指同一台 8009，否则真实通道连不上（`EOT_JUDGE_BASE` 才是判停自己的入口）。
KEV_EOT_BASE = os.environ.get("KEV_EOT_BASE", KEV_BASE)
# 服务端只有一个模型（`/health` 与 `/v1/models` 都是这个名字）；请求里不带 `model`，
# 这个常量只用于校验响应确实来自期望的服务，`KEV_MODEL` 可覆盖（例如换回旧服务做 A/B）。
KEV_MODEL = os.environ.get("KEV_MODEL", "StartLux-Decision-v1.1-9B-AutoThink")
# Stage 1 and every stage-2 batch share one keep-alive pool; the two concurrent batches below are
# the widest fan-out of a single turn.
KEV_TOOLS_CLIENT = httpx2.Client(timeout=30.0, trust_env=False, follow_redirects=False,
                                 limits=httpx2.Limits(max_connections=2, max_keepalive_connections=2,
                                                     keepalive_expiry=60.0))
atexit.register(KEV_TOOLS_CLIENT.close)
# 二次确认（confirm_gate）复用这个连接池：它一轮只发一份三问，并发很低，因此不再单开隧道。
KEV_EOT_CLIENT = httpx2.Client(timeout=30.0, trust_env=False, follow_redirects=False,
                               limits=httpx2.Limits(max_connections=4, max_keepalive_connections=4,
                                                   keepalive_expiry=60.0))
atexit.register(KEV_EOT_CLIENT.close)
TOOL_THRESHOLD = 0.5
DOMAIN_THRESHOLD = 0.4
# The PoC's only tool set: 242 fine-grained in-car tools over 17 domains.
TOOL_SET = "core_score"
CORE_SCORE_TOOLS = POC_ROOT / "fixtures/tools-core-score.yaml"
CORE_SCORE_DOMAINS = POC_ROOT / "fixtures/kev-domain-descriptions-core-score.json"
# model_clients.slow_turn switches to its single-next-step *selection* profile on this exact literal
# (strict prompt + ask_user/finish only + tool_choice=required). It is an upstream prompt switch, not
# the PoC tool set, which is always `core_score`.
UPSTREAM_SELECTION_PROFILE = "multidomain"
STAGE2_BATCH_SIZE = 40


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON key")
        result[name] = value
    return result


def kev_call(client, state, questions, base=KEV_BASE):
    """One `/v1/systemone` decision call, in the shape the 2026-11-03 service documents.

    与判停同一套口径：请求不带 `model`（服务端只有一个模型），`think_mode: "never"` 让它只打分
    不思考——实测同一份 17 问 payload，`auto` 要生成 ~290 个思考 token、4.7s，`never` 0.5s（9 倍）。
    响应里的 `model` 仍然校验：换错端口时不能拿另一个模型的分数悄悄当工具分。
    """
    response = client.post(base + "/v1/systemone",
                           json={"state": state, "think_mode": "never", "questions": questions})
    if response.status_code != 200:
        raise ValueError("KEV returned non-200")
    raw = json.loads(response.content, object_pairs_hook=unique_object)
    if not isinstance(raw, dict) or (raw.get("model") is not None and raw["model"] != KEV_MODEL):
        raise ValueError("Wrong KEV response model")
    if not isinstance(raw.get("answers"), dict) or set(raw["answers"]) != set(questions):
        raise ValueError("Missing/extra KEV questions")
    return raw


def probability(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("Invalid KEV probability")
    return value


def score_tools(snapshot, utterance, context, *, mock=False):
    """Two-stage KEV tool scoring: score every domain, then the tools of the recalled domains.

    Domain and tool counts come from the snapshot itself (the PoC registry is 242 tools / 17
    domains), so nothing here depends on the old 200/20 fixture. With `mock=True` no KEV call is
    made: the first candidate of each stage gets 0.9 so the two-stage flow stays deterministic.
    """
    groups = snapshot.domains()
    domain_items = json.loads(CORE_SCORE_DOMAINS.read_text())
    if not snapshot.tools or {item["name"] for item in domain_items} != set(groups):
        raise ValueError("Two-stage fixture requires one domain description per registry domain")
    origin = time.monotonic()

    def score_items(items):
        started = time.monotonic()
        # Identical to probe.payload(): no root domain tag, stage1 score or gold label.
        if mock:
            names = ["tool:" + item["name"] for item in items]
            scores = {name: 0.1 for name in names}
            scores[names[0]] = 0.9
            raw = None
        else:
            questions = {name: q.model_dump() for name, q in
                         mixed_questions(tuple(Tool(item["name"], item["description"]) for item in items), ()).items()}
            state = json.dumps({"utterance": utterance, "context": context, "tools": items},
                               ensure_ascii=False, allow_nan=False)
            raw = kev_call(KEV_TOOLS_CLIENT, state, questions)
            scores = {}
            for name, answer in raw["answers"].items():
                if not isinstance(answer, dict) or set(answer) - {"type", "noul"} or answer.get("type", "noul") != "noul":
                    raise ValueError("Malformed two-stage KEV Noul")
                scores[name] = probability(answer.get("noul"))
        finished = time.monotonic()
        return scores, {"tool_names": [item["name"] for item in items], "tool_count": len(items),
                        "latency_ms": (finished-started)*1000, "started_ms": (started-origin)*1000,
                        "finished_ms": (finished-origin)*1000,
                        # 新服务不回报 latency（旧 kev-latest 有），只回报 token usage；两个字段都照实落，
                        # 空闲时看 usage 就能估这一包多少钱。
                        "model_latency_ms": raw.get("latency_ms") if raw else None,
                        "model_usage": raw.get("usage") if raw else None}

    stage1_scores, stage1_timing = score_items(domain_items)
    ranked_domains = [{"name": name[5:], "score": value} for name, value in
                      sorted(stage1_scores.items(), key=lambda item: (-item[1], item[0]))]
    recalled = [item for item in ranked_domains if item["score"] >= DOMAIN_THRESHOLD]
    fallback = not recalled
    if fallback:
        recalled = ranked_domains[:1]
    stage1_ms = (time.monotonic()-origin)*1000
    stage2_started = time.monotonic()
    definitions = [{"name": t.name, "domain": t.domain, "description": t.description,
                    "binding": t.binding, "side_effect": t.side_effect, "parameters": t.parameters}
                   for domain in recalled for t in snapshot.tools.values() if t.domain == domain["name"]]
    batches = [definitions[i:i+STAGE2_BATCH_SIZE] for i in range(0, len(definitions), STAGE2_BATCH_SIZE)]
    if len(batches) == 1:
        results = [score_items(batches[0])]
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(score_items, batches))
    scores = {name: value for values, _ in results for name, value in values.items()}
    if set(scores) != {"tool:" + t["name"] for t in definitions}:
        raise ValueError("Incomplete recalled-tool KEV scores")
    scores = dict(sorted(scores.items(), key=lambda item: (-item[1], item[0])))
    stage2_ms = (time.monotonic()-stage2_started)*1000
    wall = (time.monotonic()-origin)*1000
    return scores, {"kev_scoring_strategy": "two_stage", "kev_wall_ms": wall, "kev_latency_ms": wall,
                    "kev_stage1_ms": stage1_ms, "kev_stage2_ms": stage2_ms,
                    "kev_domain_scores": {item["name"]: item["score"] for item in ranked_domains},
                    "recalled_domains": recalled, "domain_threshold": DOMAIN_THRESHOLD,
                    "domain_min1_fallback": fallback, "scored_tool_count": len(definitions),
                    "scored_domain_count": len(domain_items),
                    "kev_stage1": stage1_timing, "kev_stage2_batches": [timing for _, timing in results],
                    "kev_stage2_concurrency": 1 if len(batches) == 1 else 2, "kev_http_pool_size": 2}


# P2（2026-12-03）「查读心」内置工具：Agent 在决策时能主动查「刚才读心看到了什么」。
# 只在上下文里带 `mind_history_data`（结构化最近旁白）时才把这条工具放进可选集，
# 正常请求根本看不见它（不污染其它路径的披露面）。它是只读查询，不产生业务动作。
MIND_HISTORY_TOOL = {
    "name": "mind_history",
    "description": "查询最近 N 秒内读心（结合车内画面与说话）给出的场景推测；只读、不产生任何业务动作。用在你不确定刚才车里发生了什么、需要结合读心背景再决定时。",
    "parameters": {
        "type": "object",
        "properties": {
            "window_s": {"type": "integer", "minimum": 0, "maximum": 600,
                         "description": "往前查多少秒，缺省 600（最多 10 分钟）"},
        },
        "additionalProperties": False,
    },
}
MIND_HISTORY_NAME = "mind_history"


def _query_mind_history(items, arguments):
    """执行内置工具 `mind_history`：按 window_s / limit 过滤，返回给模型读的文本。

    `items` = context 里的结构化最近旁白（最新在前，带 ago_ms/相对秒）。与 TurnSession 的
    注入栏同源（随办理请求带过来的真读心旁白），不是调用读心模型、不产生业务动作。
    """
    args = arguments or {}
    window_s = int(args.get("window_s") or 600)
    rows = []
    for item in items:
        ago_s = max(0, int(item.get("ago_ms") or 0)) // 1000
        if ago_s > window_s:
            continue
        summary = str(item.get("summary") or "").strip()
        text = str(item.get("text") or "").strip()
        if not summary and not text:
            continue
        # 旁白不含精确实体，原话才有；两条并给，查「刚才的电话号码/行程」才拿得到数字与地名。
        # 只按时间窗口过滤，不限制条数（唯一约束是 10 分钟）。
        if text:
            clipped = text if len(text) <= 60 else text[:60] + "…"
            rows.append("-%.0fs 原话：%s；旁白：%s" % (ago_s, clipped, summary))
        else:
            rows.append("-%.0fs 旁白：%s" % (ago_s, summary))
    if not rows:
        return "最近 %ds 内没有原话与读心记录。" % window_s
    return "最近 %ds 内的原话与读心（旁白是推测，非事实）：\n" % window_s + "\n".join(rows)


def decision_from_response(response, schemas, *, native_schemas=None, utterance=None):
    if response.get("model") != os.environ["SLOW_MODEL"]:
        raise ValueError("Wrong decision response model")
    calls = [item for item in response["content"] if item.get("type") == "tool_use"]
    if len(calls) != 1:
        raise ValueError("C1 requires one parseable next step")
    call = calls[0]
    definitions = {tool["name"]: tool["parameters"] for tool in schemas}
    definitions.update({tool["name"]: tool["input_schema"] for tool in MULTIDOMAIN_CONTROLS if tool["name"] in {"ask_user", "finish"}})
    if call["name"] not in definitions:
        raise ValueError("Decision selected an undisclosed tool")
    Draft202012Validator(definitions[call["name"]]).validate(call["input"])
    decision = {"kind": "ask_user" if call["name"] == "ask_user" else "done" if call["name"] == "finish" else "tool_call",
                "tool": call["name"], "arguments": call["input"], "response_model": response["model"]}
    if decision["kind"] == "tool_call":
        if call["name"] == MIND_HISTORY_NAME:
            # 内置只读工具：没有 native schema、不做 references 校验、不产生业务动作。
            # 它由 decide 在检测到上下文带读心历史时追加进 schemas，不来自 KEV 短名单。
            decision.update(argument_mode="concrete_parameters", builtin=True, execution_ready=False)
            return decision
        native = {t["name"]: t["parameters"] for t in native_schemas or []}
        if call["name"] not in native or not isinstance(utterance, str):
            raise ValueError("Selection requires native schemas and the original utterance")
        try:
            references = validate_multidomain_arguments(call["name"], call["input"], native[call["name"]], utterance)
            warning = None
        except ModelError as error:
            # JSON Schema above stays authoritative; the stricter provenance/reference rules are
            # advisory for this fine-grained tool set (spec §4: downgrade to warn, note it in logs).
            references, warning = [], str(error)
        decision.update(argument_mode="unresolved_intent" if references else "concrete_parameters",
                        unresolved_references=references, native_schema_valid=not references,
                        argument_validation_warning=warning,
                        source_guards_passed=True, source_validation_scope="references_and_supplied_navigation_data",
                        execution_ready=False)
    return decision


def existing_slow_configuration():
    # httpx2 turns bracketed [::1] NO_PROXY into an invalid wildcard URL.
    # Keep the equivalent bare ::1 entry and every other proxy setting intact.
    for name in ("NO_PROXY", "no_proxy"):
        if name in os.environ:
            os.environ[name] = ",".join(host for host in os.environ[name].split(",") if host.strip() != "[::1]")
    os.environ.setdefault("LITELLM_BASE_URL", "https://litellm.swfcn.cn.bg.corpintra.net/v1")
    os.environ.setdefault("SLOW_MODEL", "deepseek-v4.1-flash")
    if os.environ["LITELLM_BASE_URL"].rstrip("/") != "https://litellm.swfcn.cn.bg.corpintra.net/v1" or os.environ["SLOW_MODEL"] != "deepseek-v4.1-flash":
        raise ValueError("Wrong existing decision endpoint/model")
    variable = "LITELLM_" + "API_KEY"
    if not os.environ.get(variable):
        doc = yaml.safe_load((Path.home() / ".dsh/.credentials.yaml").read_text())
        value = doc.get("refs", {}).get("SWF_LITELLM_" + "API_KEY")
        if not isinstance(value, str) or not value.strip():
            raise FileNotFoundError("Existing decision credentials unavailable")
        os.environ[variable] = value  # Original endpoint-bound credential only; never print/copy it.


def select_tools(utterance, tool_set=TOOL_SET, context=None, *, top_k=3, mock=False, on_start=None):
    """KEV tool scoring + shortlist assembly, no LLM call.

    Returns {scores, selected, schemas, native_schemas, domains, timing, log_fields}.
    `log_fields` carries exactly the evidence fields this stage used to contribute to run().
    `on_start(log_fields)` is called with the pre-scoring fields so callers can emit their
    "KEV starts here" event with the same payload the original run() used.
    """
    if tool_set != TOOL_SET:
        raise ValueError("Unknown tool set: only " + TOOL_SET + " is available")
    context = dict(context) if context is not None else {
        "home_address_configured": True, "company_address_configured": True, "synthetic": True}
    origin = time.monotonic()
    snapshot = load_registry(CORE_SCORE_TOOLS, frozenset({"mock"}))
    domains = list(snapshot.domains())
    if type(top_k) is not int or not 1 <= top_k <= len(snapshot.tools):
        raise ValueError("Invalid top-k for " + str(len(snapshot.tools)) + " registered tools")
    fields = {"tool_set": tool_set, "tool_count": len(snapshot.tools), "domain_count": len(domains),
              "registry_version": snapshot.version}
    if on_start:
        on_start(dict(fields))
    scores, timing_fields = score_tools(snapshot, utterance, context, mock=mock)
    fields.update(timing_fields)
    fields["scores"] = scores
    stage = time.monotonic()
    selected = sorted((name[5:] for name, value in scores.items() if value >= TOOL_THRESHOLD),
                      key=lambda name: (-scores["tool:" + name], name))[:top_k]
    native_schemas = snapshot.schemas(frozenset(selected))
    schemas = multidomain_disclosure(native_schemas, {name: snapshot.tools[name].domain for name in selected})
    fields.update(native_selected_schemas=native_schemas,
                  decision_schema_profile="selection_only_resource_references",
                  selected_tool_domains={name: snapshot.tools[name].domain for name in selected},
                  selected=[{"name": name, "domain": snapshot.tools[name].domain, "score": scores["tool:" + name]}
                            for name in selected])
    assembled_ms = (time.monotonic() - stage) * 1000
    fields.update(selected_tools=selected, assembled_schemas=schemas, assembly_latency_ms=assembled_ms)
    timing = {"stage1_ms": fields.get("kev_stage1_ms"), "stage2_ms": fields.get("kev_stage2_ms")}
    timing["total_ms"] = (time.monotonic() - origin) * 1000
    return {"scores": scores, "selected": selected, "schemas": schemas, "native_schemas": native_schemas,
            "domains": domains, "timing": timing, "log_fields": fields}


def decide(utterance, selected, schemas, tool_set=TOOL_SET, context=None, *, native_schemas=None,
           available_domains=None, mock=False):
    """One synchronous, non-streaming decision call (existing slow_turn path).

    Returns {decision, llm_ms, log_fields}; decision.kind is tool_call / ask_user / done.
    """
    if tool_set != TOOL_SET:
        raise ValueError("Unknown tool set: only " + TOOL_SET + " is available")
    context = dict(context) if context is not None else {
        "home_address_configured": True, "company_address_configured": True, "synthetic": True}
    # P2：结构化读心历史从 context 里**剥出来**——只给内置工具执行器用，不进 brief（LLM prompt）。
    # A 注入的 mind_context 文本已经足够给模型当摘要；结构化全量若再进 prompt 会重复且撑爆 token。
    mind_history_data = context.pop("mind_history_data", None) if isinstance(context, dict) else None
    decide_schemas = list(schemas)
    if mind_history_data:
        decide_schemas = [t for t in decide_schemas if t.get("name") != MIND_HISTORY_NAME] + [MIND_HISTORY_TOOL]
    fields = {}
    stage = time.monotonic()
    brief = {"original_utterance": utterance, "context": context, "completed_steps": [], "selected_tools": selected,
             "tool_set": UPSTREAM_SELECTION_PROFILE, "available_domains": list(available_domains or []),
             "decision_contract": "严格一个已披露业务下一步；受支持但缺信息用ask_user；不支持/越权/LIVE用finish(reason=明确拒绝)。不执行、不编造ID、不把未执行动作说成完成。若用户只是回顾/复述刚才对话里已经出现的事实（电话号码、日程、名字、数值等），且你已从上下文或读心历史里读到确切内容，就直接用 ask_user 的 question 字段完整回答那个事实，不要反问「要读出还是拨打」、不要选业务工具、不要编造。"}
    if mock:
        if selected:
            decision = {"kind": "tool_call", "tool": selected[0], "arguments": {}}
        else:
            decision = {"kind": "ask_user", "tool": "ask_user",
                        "arguments": {"question": "没有召回可用工具；请补充要执行的操作。"}}
        fields["decision_head"] = "mock"
    else:
        def _slow_decide(msgs, brf):
            existing_slow_configuration()
            resp = slow_turn(brf, msgs, decide_schemas, single_next_step=True)
            return decision_from_response(resp, decide_schemas, native_schemas=native_schemas,
                                          utterance=utterance)
        try:
            fields["decision_head"] = "project_existing_litellm"
            decision = _slow_decide([{"role": "user", "content": utterance}], brief)
        except (FileNotFoundError, ModelError, httpx2.HTTPError, httpx2.InvalidURL) as error:
            # Only unavailable transport/config may fall back; invalid model/schema is a result error.
            if isinstance(error, ModelError) and not str(error).startswith(("Slow model transport failed", "LiteLLM configuration required")):
                raise
            fields["decision_head"] = "kev_fallback"
            fields["fallback_note"] = type(error).__name__ + ": existing decision path unavailable"
            criteria = {tool["name"]: tool["description"] for tool in schemas} or {"ask_user": "无合适业务工具，追问用户需求"}
            raw = kev_call(KEV_TOOLS_CLIENT,
                           json.dumps({"utterance": utterance, "schemas": schemas}, ensure_ascii=False),
                           {"next_step": {"type": "choice", "instructions": "选择下一步使用的已披露工具，只选一个。", "criteria": criteria}})
            answer = raw["answers"]["next_step"]
            if (not isinstance(answer, dict) or answer.get("type", "choice") != "choice" or answer.get("choice") not in criteria
                    or not isinstance(answer.get("probabilities"), dict) or set(answer["probabilities"]) != set(criteria)):
                raise ValueError("Malformed KEV decision Choice")
            for value in [answer.get("confidence"), *answer["probabilities"].values()]: probability(value)
            # Choice cannot generate parameters; log an explicit question, not an incomplete call.
            decision = {"kind": "ask_user", "tool": "ask_user", "selected_tool": answer["choice"],
                        "arguments": {"question": f"临时决策头选择了 {answer['choice']}，但不能生成参数；请确认调用参数。"},
                        "confidence": answer["confidence"], "probabilities": answer["probabilities"], "parameters_generated": False}
        # P2：第一轮就调了 mind_history → 执行查询，回灌一次，再决定（最多一轮，防死循环）。
        if decision.get("tool") == MIND_HISTORY_NAME:
            result_text = _query_mind_history(mind_history_data or [], decision.get("arguments") or {})
            fields["mind_query"] = {"tool": MIND_HISTORY_NAME,
                                    "arguments": decision.get("arguments"),
                                    "result": result_text}
            brief2 = dict(brief)
            brief2["completed_steps"] = list(brief2.get("completed_steps") or []) + [
                {"tool": MIND_HISTORY_NAME, "result": result_text}]
            msgs2 = [{"role": "user", "content": utterance},
                     {"role": "user", "content": "（上一步用 mind_history 查到读心结果如下，据此决定业务下一步，"
                                                "不要再调用 mind_history：）\n" + result_text}]
            fields["decision_head"] = "mind_history_loop"
            decision = _slow_decide(msgs2, brief2)
    fields["decision"] = decision
    fields["decision_latency_ms"] = (time.monotonic() - stage) * 1000
    return {"decision": decision, "llm_ms": fields["decision_latency_ms"], "log_fields": fields}


def run(utterance="导航回家", *, top_k=3, mock=False, folder=None, on_stage=None, tool_set=TOOL_SET):
    if tool_set != TOOL_SET:
        raise ValueError("Unknown tool set: only " + TOOL_SET + " is available")
    if not utterance.strip() or type(top_k) is not int or top_k < 1:
        raise ValueError("Invalid text/top-k")
    checkpoint = "C2" if folder is not None else "C1"
    run_id = folder.name if folder is not None else "cs-" + uuid.uuid4().hex
    folder = folder or POC_ROOT / "evidence/core-pipeline" / run_id
    folder.mkdir(parents=True)
    log = {"checkpoint": checkpoint, "run_id": run_id, "utterance": utterance, "asr": "text_standin",
           "kev_model": KEV_MODEL, "kev_endpoint": KEV_BASE + "/v1/systemone", "top_k": top_k,
           "tool_threshold": TOOL_THRESHOLD,
           "mock": mock, "executed_tools": 0}
    began = time.monotonic()
    stage = began
    active_stage = None
    try:
        context = {"home_address_configured": True, "company_address_configured": True, "synthetic": True}

        def started(fields):
            log.update(fields)
            if on_stage:
                on_stage("kev_start", dict(log))

        stage = time.monotonic()
        active_stage = "kev_latency_ms"
        selection = select_tools(utterance, tool_set, context, top_k=top_k, mock=mock,
                                 on_start=started if on_stage else None)
        log.update(selection["log_fields"])
        if on_stage:
            on_stage("kev_scores", dict(log))
            on_stage("llm_start", dict(log))
        stage = time.monotonic()
        active_stage = "decision_latency_ms"
        outcome = decide(utterance, selection["selected"], selection["schemas"], tool_set, context,
                         native_schemas=selection["native_schemas"], available_domains=selection["domains"], mock=mock)
        log.update(outcome["log_fields"])
        log["outcome"] = "PASS"
        if on_stage:
            on_stage("llm_decision", dict(log))
    except Exception as error:
        if active_stage is not None:
            log[active_stage] = (time.monotonic() - stage) * 1000
        reason = str(error) if type(error) in (ValueError, ModelError) else "Result rejected: " + type(error).__name__
        log.update(outcome="FAIL", error_type=type(error).__name__, error=reason)
    log["latency_ms"] = (time.monotonic()-began)*1000
    with (folder / "result.json").open("x") as stream:
        json.dump(log, stream, ensure_ascii=False, allow_nan=False, indent=2);stream.write("\n")
    print(json.dumps({"outcome": log["outcome"], "result_path": str(folder / "result.json"),
                      "selected_tools": log.get("selected_tools"), "decision": log.get("decision"),
                      "decision_head": log.get("decision_head"), "latency_ms": log["latency_ms"]}, ensure_ascii=False))
    return log


def run_corpus(path, *, top_k=3):
    path = Path(path).resolve()
    corpus_bytes = path.read_bytes()
    cases = [json.loads(line, object_pairs_hook=unique_object) for line in corpus_bytes.decode().splitlines() if line.strip()]
    registry = load_registry(CORE_SCORE_TOOLS, frozenset({"mock"}))
    ids = set()
    for case in cases:
        if (set(case) != {"id", "utterance", "expected_tools"} or not isinstance(case["id"], str)
                or not case["id"] or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in case["id"])
                or case["id"] in ids or not isinstance(case["utterance"], str) or not case["utterance"].strip()
                or not isinstance(case["expected_tools"], list) or any(t not in registry.tools for t in case["expected_tools"])):
            raise ValueError("Invalid corpus row")
        ids.add(case["id"])
    if not cases:
        raise ValueError("Empty corpus")
    folder = POC_ROOT / "evidence/core-pipeline" / ("c2-" + uuid.uuid4().hex)
    folder.mkdir(parents=True)
    rows = []
    for case in cases:
        # expected_tools is evaluation-only; never enters KEV state or the decision brief.
        log = run(case["utterance"], top_k=top_k, folder=folder / case["id"])
        expected = set(case["expected_tools"])
        selected = log.get("selected_tools", [])
        decision = log.get("decision", {})
        rows.append({"id": case["id"], "utterance": case["utterance"], "expected_tools": case["expected_tools"],
                     "result_path": case["id"] + "/result.json", "outcome": log["outcome"],
                     "top1_hit": bool(expected.intersection(selected[:1])),
                     "top3_hit": bool(expected.intersection(selected[:3])),
                     "decision_expected_tool_hit": decision.get("kind") == "tool_call" and decision.get("tool") in expected,
                     "empty_selection_correct": not expected and "scores" in log and not selected,
                     "no_expected_control_correct": not expected and decision.get("kind") in {"ask_user", "done"},
                     "decision_head": log.get("decision_head"), "decision_kind": decision.get("kind"),
                     "error_type": log.get("error_type"), "error": log.get("error"),
                     "latency_ms": {"kev": log.get("kev_latency_ms"), "decision": log.get("decision_latency_ms"),
                                    "total": log["latency_ms"]}})
    labelled = [r for r in rows if r["expected_tools"]]
    empty = [r for r in rows if not r["expected_tools"]]
    summary = {"checkpoint": "C2", "run_id": folder.name, "asr": "text_standin", "mock": False,
               "tool_set": TOOL_SET, "tool_count": len(registry.tools), "domain_count": len(registry.domains()),
               "kev_endpoint": KEV_BASE + "/v1/systemone", "kev_model": KEV_MODEL, "tool_threshold": 0.5, "top_k": top_k,
               "corpus_path": str(path), "corpus_sha256": hashlib.sha256(corpus_bytes).hexdigest(),
               "case_count": len(rows), "expected_tool_case_count": len(labelled), "no_expected_tool_case_count": len(empty),
               "metric_definitions": {
                   "top1_top3": "Any expected tool intersects threshold-selected ranked top-1/top-3; denominator=all nonempty-expected rows, failures included.",
                   "decision_expected_tool": "Parsed tool_call names an expected business tool; denominator=all nonempty-expected rows. ask_user/done and fallback selection alone are not hits.",
                   "no_expected": "Empty expected rows excluded from tool hit rates; empty selection and ask_user/done correctness reported separately.",
                   "latency": "Milliseconds; all available per-row stage timings including failures. Missing stage timings excluded with sample_count. p50=median, p95=linear interpolation (inclusive)."},
               "metrics": {}, "latency_ms": {}, "decision_heads": dict(Counter(r["decision_head"] for r in rows)),
               "decision_kinds": dict(Counter(r["decision_kind"] for r in rows)),
               "failed_count": sum(r["outcome"] != "PASS" for r in rows),
               "failures": [{k: r[k] for k in ("id", "error_type", "error", "result_path")} for r in rows if r["outcome"] != "PASS"],
               "rows": rows}
    for name, key, group in (("top1", "top1_hit", labelled), ("top3", "top3_hit", labelled),
                             ("decision_expected_tool", "decision_expected_tool_hit", labelled),
                             ("empty_selection", "empty_selection_correct", empty),
                             ("no_expected_control", "no_expected_control_correct", empty)):
        hits = sum(r[key] for r in group)
        summary["metrics"][name] = {"hits": hits, "denominator": len(group), "rate": hits / len(group) if group else None}
    for stage in ("kev", "decision", "total"):
        values = [r["latency_ms"][stage] for r in rows if r["latency_ms"][stage] is not None]
        summary["latency_ms"][stage] = {"sample_count": len(values), "mean": statistics.mean(values) if values else None,
            "p50": statistics.median(values) if values else None,
            "p95": statistics.quantiles(values, n=100, method="inclusive")[94] if len(values) > 1 else values[0] if values else None,
            "max": max(values) if values else None}
    summary["outcome"] = "PASS" if summary["failed_count"] == 0 else "FAIL"
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, allow_nan=False, indent=2) + "\n")
    print(json.dumps({k: summary[k] for k in ("outcome", "run_id", "metrics", "latency_ms", "failed_count", "decision_heads")}, ensure_ascii=False))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--utterance", default="导航回家")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--corpus", type=Path)
    args = parser.parse_args()
    if args.corpus and (args.mock or args.top_k != 3):
        parser.error("C2 corpus uses real models and top-k=3")
    result = run_corpus(args.corpus, top_k=args.top_k) if args.corpus else run(args.utterance, top_k=args.top_k, mock=args.mock)
    raise SystemExit(0 if result["outcome"] == "PASS" else 1)
