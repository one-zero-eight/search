import json
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from experiments import eval_dates, trace_stats


@pytest.fixture
def date_eval(monkeypatch, tmp_path):
    seen_chats = []

    def invoke(payload, config, *, context):
        seen_chats.append(context.allowed_chat_ids)
        return {"messages": ["5 октября. Закрытое объявление."]}

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(eval_dates, "settings", SimpleNamespace())
    monkeypatch.setattr(eval_dates, "build_agent", lambda: SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(eval_dates, "final_answer", lambda messages, sources: SimpleNamespace(answer=messages[0]))
    monkeypatch.setattr(eval_dates, "pg", SimpleNamespace(close=lambda: None))
    return seen_chats


def test_eval_dates_creates_a_private_file_per_run(monkeypatch, capsys, tmp_path, date_eval):
    answers = []
    for _ in range(2):
        monkeypatch.setattr(sys, "argv", ["eval_dates.py", "--chat-id", "-12", "A", "--chat-id", "34", "--pick", "1", "--reps", "1"])
        eval_dates.main()
        location = capsys.readouterr().out.splitlines()[0].removeprefix("Answers: ")
        path = Path(location)
        answers.append(path)
        assert path.parent == tmp_path
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        [row] = path.read_text().splitlines()
        assert json.loads(row)["answer"] == "5 октября. Закрытое объявление."
    assert answers[0] != answers[1]
    assert date_eval == [frozenset({-12, 34})] * 2


def test_eval_dates_requires_chat_scope_before_writing(monkeypatch, tmp_path, date_eval, capsys):
    output = tmp_path / "answers.jsonl"
    monkeypatch.setattr(sys, "argv", ["eval_dates.py", "--output", str(output)])
    with pytest.raises(SystemExit) as exc:
        eval_dates.main()
    assert exc.value.code == 2
    assert "--chat-id" in capsys.readouterr().err
    assert not output.exists()
    assert not date_eval


def test_eval_dates_appends_to_explicit_private_output(monkeypatch, tmp_path, date_eval):
    output = tmp_path / "answers.jsonl"
    monkeypatch.setattr(sys, "argv", ["eval_dates.py", "A", "--chat-id", "12", "--pick", "1", "--reps", "1", "--output", str(output)])
    eval_dates.main()
    first = output.read_text()
    eval_dates.main()
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert output.read_text() == first * 2
    assert json.loads(first)["ok"] is True


@pytest.mark.parametrize("unsafe", ["readable", "symlink", "hardlink"])
def test_eval_dates_does_not_append_to_unsafe_output(unsafe, monkeypatch, tmp_path, date_eval, capsys):
    target = tmp_path / "existing.jsonl"
    target.write_text("existing\n")
    target.chmod(0o644 if unsafe == "readable" else 0o600)
    output = tmp_path / "answers.jsonl"
    if unsafe == "readable":
        output = target
    elif unsafe == "symlink":
        output.symlink_to(target)
    else:
        output.hardlink_to(target)
    monkeypatch.setattr(sys, "argv", ["eval_dates.py", "A", "--chat-id", "12", "--output", str(output)])
    with pytest.raises(SystemExit) as exc:
        eval_dates.main()
    assert exc.value.code == 2
    assert "cannot open answer output" in capsys.readouterr().err
    assert target.read_text() == "existing\n"
    assert not date_eval


def _spans():
    result = {"total": "3\x85rows", "artifact": {"relevant": "a\x7fb"}, "error": "ошибка\a", "note": "note\u202e"}
    return [
        trace_stats.Span("q", None, "question", 0, 3.0, {"input.value": "Вопрос\x1b\r\nnew line"}),
        trace_stats.Span("a", "q", "search\x00", 1_000_000_000, 1.0, {
            "openinference.span.kind": "TOOL", "input.value": "аргумент\tлог", "output.value": json.dumps(result),
        }),
    ]


def test_trace_detail_escapes_all_untrusted_fields_but_keeps_layout(capsys):
    trace_stats.show_trace(trace_stats.summary(_spans()))
    assert capsys.readouterr().out == (
        "1970-01-01 00:00  3.0 s  «Вопрос\\x1b\\r\\nnew line»  model calls 0\n"
        "  00:00:01 search\\x00(аргумент\\tлог)\n"
        "            -> total 3\\x85rows, relevant a\\x7fb, error: ошибка\\x07, note\\u202e\n"
    )


def test_trace_summary_escapes_errors_and_trace_ids(monkeypatch, capsys):
    def spans_of(client, service, trace):
        if trace == "failed\r":
            raise ValueError("bad\nresponse\x9b")
        return _spans()

    monkeypatch.setattr(sys, "argv", ["trace_stats.py"])
    monkeypatch.setattr(trace_stats, "questions", lambda *a: ["found\x1b", "failed\r"])
    monkeypatch.setattr(trace_stats, "spans_of", spans_of)
    trace_stats.main()
    output = capsys.readouterr()
    assert "'Вопрос\\x1b\\r\\nnew line'  found\\x1b\n" in output.out
    assert "  1 × ошибка\\x07\n" in output.out
    assert output.err == "failed\\r: not read (bad\\nresponse\\x9b)\n"


@pytest.mark.parametrize(("grafana_url", "expected_origin", "prefix", "auth"), [
    (None, "http://localhost:3200", "", None),
    ("https://grafana.example.test/ops/", "https://grafana.example.test", "/ops/api/datasources/proxy/uid/tempo", "Bearer test-token"),
    ("http://127.0.0.1:13000", "http://127.0.0.1:13000", "/api/datasources/proxy/uid/tempo", "Bearer test-token"),
])
def test_trace_cli_queries_expected_tempo_endpoint(grafana_url, expected_origin, prefix, auth, monkeypatch):
    requests = []

    def respond(request):
        requests.append((str(request.url).split("?", 1)[0], request.headers.get("Authorization")))
        if request.url.path.endswith("/api/search"):
            return httpx.Response(200, json={"traces": [{"traceID": "ace"}]})
        return httpx.Response(200, json={"resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "catix-api"}}]},
            "scopeSpans": [{"spans": [{"spanId": "q", "name": "question", "startTimeUnixNano": "0", "endTimeUnixNano": "1000000000"}]}],
        }]})

    client = httpx.Client
    monkeypatch.setattr(trace_stats.httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    monkeypatch.setenv("GRAFANA_SERVICE_ACCOUNT_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", ["trace_stats.py"] + (["--grafana-url", grafana_url] if grafana_url else []))
    trace_stats.main()
    assert requests == [(f"{expected_origin}{prefix}{path}", auth) for path in ("/api/search", "/api/traces/ace")]


@pytest.mark.parametrize(("grafana_url", "token", "message"), [
    ("https://grafana.example.test", None, "requires GRAFANA_SERVICE_ACCOUNT_TOKEN"),
    ("http://grafana.example.test", "test-token", "must use HTTPS or loopback HTTP"),
])
def test_trace_cli_rejects_unsafe_grafana_settings_before_connecting(grafana_url, token, message, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["trace_stats.py", "--grafana-url", grafana_url])
    monkeypatch.delenv("GRAFANA_SERVICE_ACCOUNT_TOKEN", raising=False)
    if token:
        monkeypatch.setenv("GRAFANA_SERVICE_ACCOUNT_TOKEN", token)
    monkeypatch.setattr(trace_stats.httpx, "Client", lambda **kw: pytest.fail("must reject settings before connecting"))
    with pytest.raises(SystemExit) as exc:
        trace_stats.main()
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
