"""The documents CLI validates arguments before calling code that reads or writes data."""

import importlib
import sys

import pytest

from catix.docs import cli
from catix.settings import settings


@pytest.fixture(autouse=True)
def database(monkeypatch):
    from catix.docs import frontier

    monkeypatch.setattr(settings, "database_url", "configured-for-test")
    monkeypatch.setattr(sys, "argv", ["unrelated", "arguments"])
    monkeypatch.setattr(frontier, "ensure_imported", lambda: None)  # (the old store is imported before the commands that read: no database here)
    monkeypatch.setattr(frontier, "status", lambda: None)


def test_nested_help_does_not_read_sources(monkeypatch, capsys):
    from catix.docs.sources import sites

    monkeypatch.setattr(sites, "main", lambda *a, **kw: pytest.fail("help must not read sites"))
    with pytest.raises(SystemExit) as result:
        cli.main(["sites", "unvisited", "--help"])
    assert result.value.code == 0
    output = capsys.readouterr().out
    assert "--summary" in output and "SITE" in output


def test_the_old_store_is_imported_before_a_command_that_reads_the_sources(monkeypatch):
    from catix.docs import frontier
    from catix.docs.sources import rpd

    calls = []
    monkeypatch.setattr(frontier, "ensure_imported", lambda: calls.append("import"))
    monkeypatch.setattr(rpd, "status", lambda: calls.append("status"))
    cli.main(["rpd"])
    assert calls == ["import", "status"]


def test_without_a_database_nothing_runs(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "")
    with pytest.raises(SystemExit) as result:
        cli.main(["status"])
    assert "DATABASE_URL" in str(result.value.code)


@pytest.mark.parametrize("words", [
    ["unknown"], ["fetch", "not-a-number"],
])
def test_invalid_arguments_exit_two_before_work(words, capsys):
    with pytest.raises(SystemExit) as result:
        cli.main(words)
    assert result.value.code == 2
    assert "error:" in capsys.readouterr().err


@pytest.mark.parametrize("words,command,action", [
    ([], "status", None),
])
def test_defaults(words, command, action):
    parsed = cli.parse_args(words)
    assert (parsed.command, getattr(parsed, "action", None)) == (command, action)


@pytest.mark.parametrize("words,module,function,positional,keywords", [
    (["eduwiki", "fetch", "0", "14"], "sources.eduwiki", "fetch", ([0, 14],), {}),
])
def test_commands_dispatch_typed_arguments(words, module, function, positional, keywords, monkeypatch):
    target = importlib.import_module("catix.docs." + module)
    calls = []
    monkeypatch.setattr(target, function, lambda *args, **kwargs: calls.append((args, kwargs)) or 0)
    cli.main(words)
    if positional is None:  # (the sites' commands go through main(args))
        assert len(calls) == 1
    else:
        assert calls == [(positional, keywords)]


@pytest.mark.parametrize("embed", [False, True])
def test_build_rebuilds_and_optionally_embeds(embed, monkeypatch):
    from catix.docs import build, store

    calls = []
    monkeypatch.setattr(build, "rebuild", lambda groups=None: calls.append("build") or {})
    monkeypatch.setattr(store, "embed_all", lambda: calls.append("embed") or 0)
    cli.main(["build", *(["--embed"] if embed else [])])
    assert calls == (["build", "embed"] if embed else ["build"])


@pytest.mark.parametrize("command", [["regs", "fetch"]])
def test_help_is_available_at_each_level(command, capsys):
    with pytest.raises(SystemExit) as result:
        cli.main([*command, "--help"])
    assert result.value.code == 0
    assert "usage:" in capsys.readouterr().out
