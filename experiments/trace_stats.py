"""What the agent did with the last questions, from their traces in local Tempo: no question is asked again.

    uv run python experiments/trace_stats.py [N] [--trace ID] [--service NAME] [--hours HOURS] [--grafana-url URL]

For each question (a `question` span): its time, the model calls of the agent, the tools it ran (search rounds, the empty ones,
reads that gave text), the tool results that were an error or a refusal ("No more reading", a repeated call), the calls the
guard made the report (its order to answer in the model's input), the calls asked again after a tool call written as text
(`again`), and how long the last model call took (it writes the answer). Then the totals: where the time goes, how often the
agent searched round after round, which questions the screen stopped.

Search the last 24 hours by default. `--trace ID` bypasses the time window and prints the tool calls in order, with what each
found. Use `--service catix-tests` for test traces. For production, set `GRAFANA_SERVICE_ACCOUNT_TOKEN` and pass
`--grafana-url` to query Tempo through Grafana; otherwise the CLI uses local development Tempo.
"""

import argparse
import json
import os
import re
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

TEMPO = "http://localhost:3200"
FORCED = ("You have used your tool budget",)  # core.FINAL_HINT: the guard's order to answer
AGAIN = ("That tool call was not made",)  # core.NOT_MADE_HINT / UNKNOWN_TOOL_HINT: asked again after a call written as text
SCREEN = ("С этим я помогать не буду", "I won't help with that", "Я помогаю только с вопросами", "I only help with questions",
          "Такие задачи я не выполняю", "I don't do tasks like that")  # guardrail.REFUSALS


def questions(client: httpx.Client, service: str, n: int, hours: int) -> list[str]:
    # Without a time interval Tempo only searches live data. The hint orders results before applying the limit.
    end = int(time.time()) + 1
    query = f'{{ resource.service.name = {json.dumps(service)} && span:name = "question" }} with (most_recent=true)'
    response = client.get("/api/search", params={"q": query, "limit": n, "start": end - hours * 3600, "end": end})
    response.raise_for_status()
    return [trace["traceID"] for trace in response.json().get("traces", [])]


@dataclass(slots=True)
class Span:
    id: str
    parent: str | None
    name: str
    start_ns: int
    seconds: float
    attrs: dict[str, str]

    def when(self, fmt: str) -> str:
        return datetime.fromtimestamp(self.start_ns // 10**9, UTC).strftime(fmt)


def _strings(record: dict) -> dict[str, str]:
    """The OpenInference fields we read are string-valued OTLP attributes, including JSON tool outputs."""
    return {a["key"]: a["value"]["stringValue"] for a in record.get("attributes", []) if "stringValue" in a["value"]}


def spans_of(client: httpx.Client, service: str, trace: str) -> list[Span]:
    response = client.get(f"/api/traces/{trace}")
    response.raise_for_status()
    data = response.json()
    spans = []
    # Tempo's trace-by-ID API returns all services. Older versions name the resourceSpans list "batches".
    for batch in data.get("resourceSpans", data.get("batches", [])):
        if _strings(batch["resource"]).get("service.name") != service:
            continue
        for scope in batch.get("scopeSpans", []):
            for span in scope.get("spans", []):
                start = int(span["startTimeUnixNano"])
                seconds = (int(span["endTimeUnixNano"]) - start) / 10**9
                spans.append(Span(span["spanId"], span.get("parentSpanId"), span["name"], start, seconds, _strings(span)))
    if not spans:
        raise ValueError(f"no spans for service {service!r} in trace {trace}")
    spans.sort(key=lambda s: s.start_ns)
    return spans


def tool_result(span: Span) -> dict | None:
    """The JSON a tool gave the model, or None (text); its artifact, unseen by the model, as `artifact`."""
    try:
        out = json.loads(span.attrs["output.value"])
        data = out["update"]["messages"][0]["data"] if isinstance(out, dict) and "update" in out else {"content": out}
        content = json.loads(data["content"]) if isinstance(data["content"], str) else data["content"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if not isinstance(content, dict):
        return None
    if data.get("artifact"):
        content["artifact"] = data["artifact"]
    return content


def _guardrail(span: Span, by_id: dict[str, Span]) -> bool:
    while span.name != "guardrail":
        if not span.parent or span.parent not in by_id:
            return False
        span = by_id[span.parent]
    return True


def summary(spans: list[Span]) -> dict:
    by_id = {s.id: s for s in spans}
    root = next((s for s in spans if s.name == "question"), spans[0])
    out = {"when": root.when("%Y-%m-%d %H:%M"), "question": root.attrs.get("input.value", ""),
           "seconds": root.seconds, "screened": root.attrs.get("output.value", "").startswith(SCREEN),
           "calls": 0, "rounds": 0, "empty": 0, "reads": 0, "errors": [], "forced": 0, "again": 0, "final": 0.0, "tools": []}
    rounds = set()
    for s in spans:
        kind = s.attrs.get("openinference.span.kind")
        if kind == "LLM" and not _guardrail(s, by_id):
            out["calls"] += 1
            out["final"] = s.seconds
            # OpenInference flattens the messages into llm.input_messages.<index>.message.content etc.
            messages = [v for k, v in s.attrs.items() if k.startswith("llm.input_messages.")]
            if any(hint in message for message in messages for hint in AGAIN):
                out["again"] += 1
            elif any(hint in message for message in messages for hint in FORCED):
                out["forced"] += 1
        if kind != "TOOL":
            continue
        res = tool_result(s)
        out["tools"].append((s.when("%H:%M:%S"), s.name, s.attrs.get("input.value", ""), res))
        if s.name == "search":
            # Parallel calls of one turn have different parents but follow the same model call.
            rounds.add(out["calls"])
            if res is not None and (res.get("total") == 0 or (res.get("artifact") or {}).get("relevant") == []):
                out["empty"] += 1
        if s.name == "read_wiki" and res and res.get("pieces"):
            out["reads"] += 1
        if res and res.get("error"):
            out["errors"].append(f"{s.name}: {str(res['error'])[:60]}")
    out["rounds"] = len(rounds)
    return out


def _display(value: object) -> str:
    """Render a trace field on a single line without emitting terminal controls."""
    text = str(value)
    if text.isprintable():
        return text
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def show_trace(s: dict) -> None:
    print(f"{s['when']}  {s['seconds']:.1f} s  «{_display(s['question'][:100])}»  model calls {s['calls']}")
    for when, name, args, res in s["tools"]:
        if isinstance(res, dict):
            items = res.get("pieces") or res.get("messages") or res.get("rows") or []
            found = f"total {res.get('total', len(items))}"
            artifact = res.get("artifact") or {}
            if "relevant" in artifact:
                found += f", relevant {artifact['relevant']}"
            if res.get("error"):
                found += f", error: {str(res['error'])[:70]}"
            if res.get("note"):
                found += f", {str(res['note'])[:70]}"
        else:
            found = "(text)"
        print(f"  {when} {_display(name)}({_display(args[:110])})\n{'':12}-> {_display(found)}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("n", nargs="?", type=int, default=50)
    ap.add_argument("--trace")
    ap.add_argument("--service", default="catix-api", help="service that ran the agent (default: catix-api)")
    ap.add_argument("--hours", type=int, default=24, help="search window in hours (default: 24)")
    ap.add_argument("--grafana-url", help="Grafana HTTPS or loopback HTTP base URL (requires GRAFANA_SERVICE_ACCOUNT_TOKEN)")
    args = ap.parse_args()
    if args.n <= 0 or args.hours <= 0:
        ap.error("N and --hours must be positive")
    if args.trace is not None and not re.fullmatch(r"[0-9a-fA-F]{1,32}", args.trace):
        ap.error("--trace must be a hexadecimal trace id")
    base_url, headers = TEMPO, {}
    if args.grafana_url is not None:
        try:
            grafana = httpx.URL(args.grafana_url)
        except httpx.InvalidURL:
            ap.error("--grafana-url is not a valid URL")
        if not grafana.host or grafana.userinfo or any(c in args.grafana_url for c in "?#"):
            ap.error("--grafana-url must be a base URL without credentials, query, or fragment")
        loopback_http = grafana.scheme == "http" and grafana.host in {"localhost", "127.0.0.1", "::1"}
        if grafana.scheme != "https" and not loopback_http:
            ap.error("--grafana-url must use HTTPS or loopback HTTP")
        token = os.environ.get("GRAFANA_SERVICE_ACCOUNT_TOKEN")
        if not token:
            ap.error("--grafana-url requires GRAFANA_SERVICE_ACCOUNT_TOKEN")
        base_url = f"{str(grafana).rstrip('/')}/api/datasources/proxy/uid/tempo"
        headers["Authorization"] = f"Bearer {token}"
    rows = []
    with httpx.Client(base_url=base_url, headers=headers, timeout=120, trust_env=False) as client:
        try:
            if args.trace:
                return show_trace(summary(spans_of(client, args.service, args.trace)))
            traces = questions(client, args.service, args.n, args.hours)
        except (httpx.HTTPError, ValueError) as e:
            sys.exit(f"Tempo: {_display(e)}")
        for trace in traces:
            try:
                rows.append((trace, summary(spans_of(client, args.service, trace))))
            except (httpx.HTTPError, KeyError, ValueError) as e:
                print(f"{_display(trace)}: not read ({_display(e)})", file=sys.stderr)
    print(f"{'when':16} {'s':>5} {'calls':>5} {'final':>5}  search rounds / empty / reads  forced  again  errors  question")
    for trace, s in rows:
        searched = "SCREENED" if s["screened"] else f"{s['rounds']}/{s['empty']}/{s['reads']}"
        print(f"{s['when']:16} {s['seconds']:5.1f} {s['calls']:5} {s['final']:5.1f}  {searched:29} {s['forced'] or '':>6} {s['again'] or '':>5} {len(s['errors']) or '':>6}  {s['question'][:60]!r}  {_display(trace)}")
    asked = [s for _, s in rows if not s["screened"]]
    if not asked:
        return
    secs = [s["seconds"] for s in asked]
    print(f"\n{len(rows)} questions, {len(rows) - len(asked)} stopped by the screen")
    print(f"time: median {statistics.median(secs):.1f} s, mean {statistics.mean(secs):.1f} s, max {max(secs):.1f} s; "
          f"model calls: median {statistics.median(s['calls'] for s in asked)}")
    print(f"the last model call: {sum(s['final'] for s in asked) / sum(secs):.0%} of all the time")
    loops = [s for s in asked if s["rounds"] >= 3]
    print(f"searched 3 rounds or more: {len(loops)}; a tool gave an error or a refusal: {sum(bool(s['errors']) for _, s in rows)}; "
          f"the guard made the report: {sum(bool(s['forced']) for _, s in rows)}; "
          f"asked again after a call written as text: {sum(bool(s['again']) for _, s in rows)}")
    errors = Counter(e.split(": ", 1)[1] for _, s in rows for e in s["errors"])
    for text, n in errors.most_common(6):
        print(f"  {n:3} × {_display(text)}")
    for _, s in rows:
        if s["screened"]:
            print(f"  screened: {s['when']} {s['question'][:90]!r}")


if __name__ == "__main__":
    main()
