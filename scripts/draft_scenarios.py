#!/usr/bin/env python3
"""Draft lifecycle traces from one-sentence scenarios; stateguard-check labels them.

For each scenario a model is given docs/TRACE-FORMAT.md, a sentence describing
a lifecycle, and the result the checker should give (clean, violation, or
inconclusive, and for most scenarios the finding's category). The reply must
be one .sgtrace file. stateguard-check then decides: a draft is kept only when
it parses, its status equals the requested one, and the requested category is
among its findings that are not follow-ons. A rejected draft is sent back once
with the checker's own output (--max-attempts, default 2). A draft that
repeats an example of the format document is rejected as a copy. A request
the endpoint refuses or fails is recorded and ends that scenario.

The model's text is never a verdict, and a kept draft shows only that the
checker gives that trace that result: nobody has confirmed that the trace is a
faithful rendering of the sentence.

Exit codes: 0 every scenario kept, 1 some scenario not kept, 2 tooling error.
Python 3.9+, standard library only.
"""

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from explain_trace import (DEFAULT_BASE_URL, DEFAULT_KEY_ENV, DEFAULT_MODEL,  # noqa: E402
                           ExplainError, chat_completion, find_tool)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRACE_FORMAT_DOC = "docs/TRACE-FORMAT.md"
HEADER = "STATEGUARD_TRACE|1"

# muse-spark-1.3-contributor list prices, US dollars per million tokens.
PRICE_INPUT_PER_M = 0.10
PRICE_OUTPUT_PER_M = 0.20

EXIT_KEPT = 0
EXIT_NOT_KEPT = 1
EXIT_TOOLING = 2

# name: (sentence, requested status, requested category or None).
SCENARIOS = {
    "cancel-waits": (
        "A request is cancelled while its copy into a cache buffer is still running. The "
        "host waits for the copy to complete before it retires and reclaims the buffer.",
        "clean", None),
    "cancel-reclaims": (
        "A request is cancelled while its copy into a cache buffer is still running. The "
        "host retires and reclaims the buffer as soon as the cancellation is "
        "acknowledged; the copy completes afterwards.",
        "violation", "premature_reclaim"),
    "timeout-waits": (
        "A load times out and the host stops waiting for it, but keeps both buffers "
        "until the late completion arrives, and only then retires and reclaims them.",
        "clean", None),
    "timeout-reclaims": (
        "A load times out. The host treats the timeout as the end of the load and "
        "reclaims its staging buffer; the completion arrives later.",
        "violation", "premature_reclaim"),
    "consumer-still-reading": (
        "Two requests consume the same published state. One finishes. The host "
        "reclaims the buffer while the other request has neither finished nor been "
        "cancelled.",
        "violation", "premature_reclaim"),
    "two-consumers-released": (
        "Two requests consume the same published state. One is cancelled and one "
        "finishes; the buffer is retired and reclaimed only after both.",
        "clean", None),
    "stale-generation": (
        "A buffer is reclaimed and allocated again at the next generation. A copy is "
        "then submitted that still names the old generation.",
        "violation", "stale_generation"),
    "write-after-publish": (
        "A state is loaded and published, and a request consumes it. A second copy "
        "then writes into the same buffer generation.",
        "violation", "write_through_shared_immutable_state"),
    "failed-load-published": (
        "A load into a cache buffer fails, and the host publishes the state anyway.",
        "violation", "failed_write_publication"),
    "failed-load-retried": (
        "A load into a cache buffer fails. The host submits a second load into the "
        "same buffer, which succeeds, and publishes the state with the second load as "
        "proof. A request consumes it and finishes; everything is reclaimed.",
        "clean", None),
    "wrong-descriptor": (
        "A state is published for one model revision. A request consumes it while "
        "expecting a different model revision.",
        "violation", "incompatible_semantic_reuse"),
    "reconnect-late-completion": (
        "A routed load is submitted on connection epoch 1 of an endpoint. The endpoint "
        "reconnects at epoch 2. The load's completion arrives afterwards and names the "
        "epoch-1 route it was submitted on. The state is published, consumed, and "
        "everything is reclaimed.",
        "clean", None),
    "reconnect-misattributed": (
        "A routed load is submitted on epoch 1 of an endpoint and times out. After a "
        "reconnect a second routed load is submitted on epoch 2 with the same tag. A "
        "late notification for the epoch-1 route arrives, and the host records it as "
        "the completion of the epoch-2 load.",
        "violation", "misattributed_completion"),
    "missing-evidence": (
        "A routed load completes, but the producer records the completion without the "
        "route the backend named. Nothing else is wrong.",
        "inconclusive", "incomplete_evidence"),
    "lost-events": (
        "The capture overflowed while a copy was running, so events are missing. "
        "Afterwards the buffer is retired and reclaimed, and the capture ends as "
        "incomplete.",
        "inconclusive", None),
}

SYSTEM_PROMPT = """\
You write lifecycle traces for stateguard, a checker for recorded events of \
inference cache memory. You are given the trace format document and one \
scenario. Reply with exactly one trace file in that format and nothing else: \
no explanation and no Markdown fences. The first line is the header and the \
last line is the `end` event. Write only events the scenario needs, use \
identifiers of your own, and do not repeat an example from the document. A \
checker reads your trace; your reply is kept only if the checker's result is \
the one the scenario asks for.

{document}"""


class ToolingError(Exception):
    pass


class RequestError(Exception):
    """The endpoint refused or failed one request; the run goes on."""


def read_text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def cost_usd(prompt_tokens, completion_tokens):
    return (prompt_tokens * PRICE_INPUT_PER_M + completion_tokens * PRICE_OUTPUT_PER_M) / 1e6


def usage_tokens(usage):
    prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
    completion = usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
    return int(prompt), int(completion)


def document_examples(document):
    """The traces shown in the format document, as normalized line tuples."""
    blocks = re.findall(r"```text\n(.*?)```", document, re.S)
    return {tuple(normalize(b)) for b in blocks if b.startswith(HEADER + "\n")}


def normalize(trace):
    return [line.rstrip() for line in trace.splitlines() if line.strip()]


def extract_trace(completion):
    """The trace in a completion. Tolerates Markdown fences and text before the header."""
    text = completion.strip()
    fenced = re.findall(r"```[a-zA-Z]*\n(.*?)```", text, re.S)
    if fenced:
        text = max(fenced, key=len)
    lines = text.splitlines()
    first = next((i for i, line in enumerate(lines) if line.strip() == HEADER), None)
    if first is None:
        return None
    return "\n".join(line.rstrip() for line in lines[first:] if line.strip()) + "\n"


def request_text(sentence, status, category):
    want = {"clean": "The checker must report the trace as clean (no findings).",
            "violation": "The checker must report a violation.",
            "inconclusive": "The checker must report the trace as inconclusive."}[status]
    if category:
        want += f" One of its findings must have the category `{category}`."
    return f"Scenario: {sentence}\n\n{want}"


def judge(checker, trace, status, category, examples):
    """Run the checker on a draft. Returns (kept, record, feedback for the model)."""
    if trace is None:
        return False, {"stage": "reply", "reason": "the reply contains no trace header"}, (
            f"Your reply had no line `{HEADER}`.")
    if tuple(normalize(trace)) in examples:
        return False, {"stage": "copy", "reason": "the draft repeats a document example"}, (
            "Your trace repeats an example from the document. Write your own.")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "draft.sgtrace")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(trace)
        proc = subprocess.run([checker, "--json", path], capture_output=True, text=True)
    if proc.returncode == 3:
        error = (proc.stderr or proc.stdout).strip()[:300].replace(path, "draft.sgtrace")
        return False, {"stage": "parse", "reason": error}, (
            f"The checker could not parse your trace: {error}")
    if proc.returncode not in (0, 1, 2):
        raise ToolingError(f"stateguard-check failed ({proc.returncode}): {proc.stderr.strip()}")
    report = json.loads(proc.stdout)
    findings = [d for d in report.get("diagnostics", []) if not d.get("follow_on")]
    categories = [d.get("category") for d in findings]
    record = {"stage": "checked", "status": report.get("status"), "categories": categories,
              "capture_complete": report.get("capture_complete")}
    if report.get("status") != status:
        record["reason"] = f"status is {report.get('status')}, not {status}"
    elif category and category not in categories:
        record["reason"] = f"no finding has the category {category}"
    else:
        record.update(stage="kept", reason="the checker gives the requested result")
        return True, record, None
    shown = [{"category": d.get("category"), "index": d.get("index"),
              "message": d.get("message")} for d in findings[:6]]
    return False, record, (
        f"The checker's result was not the requested one: {record['reason']}. Its report: "
        + json.dumps({"status": report.get("status"), "findings": shown},
                     separators=(",", ":")))


class Model:
    def __init__(self, args):
        self.args = args
        self.name = args.model
        self.fake = args.model.startswith("fake:")
        self.calls = 0

    def body(self, messages):
        return {"model": self.name, "messages": messages}

    def complete(self, messages):
        """Return (text, usage dict, seconds)."""
        self.calls += 1
        if self.fake:
            # fake:A,B replies with file A, then B, then B again.
            paths = self.name[len("fake:"):].split(",")
            try:
                return read_text(paths[min(self.calls, len(paths)) - 1]), {}, 0.0
            except OSError as exc:
                raise ToolingError(f"fake model cannot read its file: {exc}") from exc
        api_key = os.environ.get(self.args.api_key_env)
        if not api_key:
            raise ToolingError(f"environment variable {self.args.api_key_env} is not set")
        started = time.monotonic()
        try:
            text, payload = chat_completion(self.args.base_url, api_key, self.body(messages),
                                            self.args.timeout)
        except ExplainError as exc:
            raise RequestError(str(exc)) from exc
        return text, payload.get("usage") or {}, time.monotonic() - started


def draft(args, checker, name, sentence, status, category, system, examples):
    model = Model(args)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": request_text(sentence, status, category)}]
    result = {"scenario": name, "sentence": sentence, "requested_status": status,
              "requested_category": category, "kept": False, "attempts": []}
    for number in range(1, args.max_attempts + 1):
        try:
            completion, usage, seconds = model.complete(messages)
        except RequestError as exc:
            # The same request would be refused again, so the scenario ends here.
            result["attempts"].append({
                "attempt": number, "completion": None, "trace": None, "prompt_tokens": 0,
                "completion_tokens": 0, "cost_usd": 0.0, "api_seconds": 0.0,
                "stage": "request", "reason": str(exc)[:300]})
            print(f"{name}: attempt {number}: request: {str(exc)[:300]}", flush=True)
            break
        prompt_tokens, completion_tokens = usage_tokens(usage)
        trace = extract_trace(completion)
        kept, record, feedback = judge(checker, trace, status, category, examples)
        result["attempts"].append({
            "attempt": number, "completion": completion, "trace": trace,
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "cost_usd": round(cost_usd(prompt_tokens, completion_tokens), 8),
            "api_seconds": round(seconds, 2), **record})
        print(f"{name}: attempt {number}: {record['stage']}: {record['reason']} "
              f"({prompt_tokens} in, {completion_tokens} out)", flush=True)
        if kept:
            result["kept"] = True
            result["trace"] = trace
            break
        messages = messages[:2] + [{"role": "user", "content": (
            f"Your previous reply:\n{completion}\n\n{feedback}\n\nReply with a new complete "
            "trace and nothing else.")}]
    return result


def summarize(results):
    every = [a for r in results for a in r["attempts"]]
    attempts = [a for a in every if a["stage"] != "request"]
    first = [r["attempts"][0] for r in results if r["attempts"]]
    return {
        "scenarios": len(results),
        "kept": sum(r["kept"] for r in results),
        "kept_on_first_attempt": sum(a["stage"] == "kept" for a in first),
        "requests_refused_or_failed": len(every) - len(attempts),
        "drafts": len(attempts),
        "drafts_parsed": sum(a["stage"] in ("checked", "kept") for a in attempts),
        "drafts_with_requested_result": sum(a["stage"] == "kept" for a in attempts),
        "prompt_tokens": sum(a["prompt_tokens"] for a in attempts),
        "completion_tokens": sum(a["completion_tokens"] for a in attempts),
        "cost_usd": round(sum(a["cost_usd"] for a in attempts), 8),
        "api_seconds": round(sum(a["api_seconds"] for a in attempts), 2),
    }


def parse_expect(text):
    status, _, category = text.partition(":")
    if status not in ("clean", "violation", "inconclusive"):
        raise argparse.ArgumentTypeError("expected clean, violation[:CATEGORY], or "
                                         "inconclusive[:CATEGORY]")
    return status, category or None


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", action="append", metavar="NAME",
                        help="built-in scenario to draft (repeatable; default: all)")
    parser.add_argument("--describe", metavar="SENTENCE",
                        help="draft this scenario instead of a built-in one; needs --expect")
    parser.add_argument("--expect", type=parse_expect, metavar="STATUS[:CATEGORY]",
                        help="requested result for --describe, for example "
                             "violation:premature_reclaim")
    parser.add_argument("--list", action="store_true", help="print the built-in scenarios")
    parser.add_argument("--build-dir", help="build directory holding stateguard-check")
    parser.add_argument("--checker", help="path to stateguard-check")
    parser.add_argument("--output", metavar="DIR",
                        help="write kept traces as DIR/NAME.sgtrace and DIR/drafts.json")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"model id (default {DEFAULT_MODEL}); fake:PATH[,PATH] replies "
                             "with those files in turn and makes no request")
    parser.add_argument("--max-attempts", type=int, default=2,
                        help="drafts per scenario (default 2)")
    parser.add_argument("--jobs", type=int, default=1,
                        help="scenarios drafted at the same time (default 1)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the first request with the key redacted and exit")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help=f"OpenAI-compatible API base (default {DEFAULT_BASE_URL})")
    parser.add_argument("--api-key-env", default=DEFAULT_KEY_ENV,
                        help=f"environment variable holding the API key "
                             f"(default {DEFAULT_KEY_ENV})")
    parser.add_argument("--timeout", type=float, default=600.0,
                        help="request timeout in seconds (default 600)")
    args = parser.parse_args(argv)
    if args.max_attempts < 1 or args.jobs < 1:
        parser.error("--max-attempts and --jobs must be at least 1")
    if bool(args.describe) != bool(args.expect):
        parser.error("--describe and --expect go together")
    if args.describe and args.scenario:
        parser.error("--describe cannot be combined with --scenario")
    for name in args.scenario or []:
        if name not in SCENARIOS:
            parser.error(f"unknown scenario '{name}'; see --list")
    return args


def run(args):
    if args.list:
        for name, (sentence, status, category) in SCENARIOS.items():
            print(f"{name}\n  requested: {status}" + (f", {category}" if category else "")
                  + f"\n  {sentence}")
        return EXIT_KEPT
    document = read_text(os.path.join(ROOT, TRACE_FORMAT_DOC))
    system = SYSTEM_PROMPT.format(document=document)
    examples = document_examples(document)
    if args.describe:
        chosen = {"custom": (args.describe, *args.expect)}
    else:
        chosen = {name: SCENARIOS[name] for name in (args.scenario or SCENARIOS)}
    model = Model(args)
    if args.dry_run:
        sentence, status, category = next(iter(chosen.values()))
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": request_text(sentence, status, category)}]
        print(json.dumps({"url": args.base_url.rstrip("/") + "/chat/completions",
                          "headers": {"Authorization": "Bearer <redacted>",
                                      "Content-Type": "application/json"},
                          "body": model.body(messages)}, indent=1))
        return EXIT_KEPT
    try:
        checker = find_tool("stateguard-check", args.checker, args.build_dir)
    except ExplainError as exc:
        raise ToolingError(str(exc)) from exc
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(draft, args, checker, name, sentence, status, category, system,
                               examples)
                   for name, (sentence, status, category) in chosen.items()]
        results = [future.result() for future in futures]
    summary = summarize(results)
    if args.output:
        os.makedirs(args.output, exist_ok=True)
        for result in results:
            if result["kept"]:
                with open(os.path.join(args.output, result["scenario"] + ".sgtrace"), "w",
                          encoding="utf-8", newline="\n") as handle:
                    handle.write(result["trace"])
        with open(os.path.join(args.output, "drafts.json"), "w", encoding="utf-8") as handle:
            json.dump({"model": args.model, "started": started,
                       "max_attempts": args.max_attempts,
                       "prices_usd_per_million": {"input": PRICE_INPUT_PER_M,
                                                  "output": PRICE_OUTPUT_PER_M},
                       "summary": summary, "results": results}, handle, indent=1)
            handle.write("\n")
    print(f"kept {summary['kept']} of {summary['scenarios']} scenarios "
          f"({summary['kept_on_first_attempt']} on the first attempt); "
          f"{summary['drafts_parsed']} of {summary['drafts']} drafts parsed, "
          f"{summary['requests_refused_or_failed']} request(s) refused or failed; "
          f"{summary['prompt_tokens']} in, {summary['completion_tokens']} out, "
          f"${summary['cost_usd']:.6f}")
    return EXIT_KEPT if summary["kept"] == summary["scenarios"] else EXIT_NOT_KEPT


def main(argv=None):
    try:
        return run(parse_args(argv))
    except (ToolingError, OSError, json.JSONDecodeError) as exc:
        print(f"draft_scenarios: {exc}", file=sys.stderr)
        return EXIT_TOOLING
    except KeyboardInterrupt:
        return EXIT_TOOLING


if __name__ == "__main__":
    sys.exit(main())
