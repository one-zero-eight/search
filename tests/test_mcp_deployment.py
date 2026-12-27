"""Local launcher behavior with MCP inside the API."""
import re
import shlex
import subprocess
from pathlib import Path


def _launcher(command, *, session=None, api_ready_after=0):
    # Execute real lifecycle functions, replacing only OS/network side effects.
    source = Path("scripts/catix.sh").read_text().split('case "${1:-}" in', 1)[0]
    fake = '''
docker() { :; }
uv() {
  if [ "${3:-}" = python ]; then printf '%s\n' "$SYNTHETIC_MAX_SESSION"; else printf 'synthetic schema ready\n'; fi
}
health() { printf '200'; }
curl() {
  [[ "${*: -1}" == 'http://localhost:18004/.well-known/oauth-authorization-server' ]] || return 1
  API_PROBES=$((API_PROBES + 1))
  (( API_READY_AFTER >= 0 && API_PROBES > API_READY_AFTER ))
}
ssh() { echo 'unexpected SSH connection' >&2; exit 97; }
start_app() { printf 'START %s\n' "$*"; }
sleep() { :; }
running() { return 0; }
pkill() { printf 'STOP %s\\n' "$*"; }
USERBOT_SESSION=/nonexistent-synthetic-userbot-session
API_PORT=18004
API_PROBES=0
'''
    fake += f'API_READY_AFTER={api_ready_after}\n'
    fake += 'SYNTHETIC_MAX_SESSION=' + shlex.quote(str(session or '/nonexistent-synthetic-max-session')) + '\n'
    return subprocess.run(["bash", "-c", source + fake + command, "scripts/catix.sh"], capture_output=True, text=True)


def test_local_up_starts_api_without_a_separate_mcp():
    result = _launcher("up")
    assert result.returncode == 0, result.stderr
    assert re.findall(r"^START (.+)$", result.stdout, re.M) == ["catix-worker", "catix-api"]


def test_local_up_waits_for_the_api():
    """Regression: after removing the standalone MCP server, startup still waits for the catalogue."""
    result = _launcher("up", api_ready_after=2)
    assert result.returncode == 0, result.stderr
    assert "API ready (localhost:18004)" in result.stdout


def test_local_up_fails_if_the_api_never_becomes_ready():
    """Regression: a running process is not enough when catalogue startup is stuck."""
    result = _launcher("up", api_ready_after=-1)
    assert result.returncode != 0
    assert "API (localhost:18004) is not ready; see data/logs/api.log" in result.stdout


def test_local_up_starts_max_only_with_saved_session(tmp_path):
    session = tmp_path / "private account.db"
    session.touch()
    result = _launcher("up", session=session)
    assert result.returncode == 0, result.stderr
    assert re.findall(r"^START (.+)$", result.stdout, re.M)[-1] == "catix-maxuserbot listen"


def test_local_down_stops_apps():
    result = _launcher("down")
    assert result.returncode == 0, result.stderr
    stopped = re.findall(r"^STOP .*?(catix-[a-z]+)", result.stdout, re.M)
    assert {"catix-api", "catix-maxuserbot"} <= set(stopped)
    assert "catix-mcp" not in stopped
