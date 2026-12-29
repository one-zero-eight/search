"""Do the answers get dates right? Compares: A as at the start, C dates resolved in code (dates.py).

Each question has a known correct date (checked by hand against the messages) and, where the event is in the
future, words that would be wrong ("был"). Today is taken from the clock, so the future ones must stay in the future.

Usage: uv run python experiments/eval_dates.py --chat-id ID [--chat-id ID ...] [A C] [--reps N] [--hard | --only-hard]
Full answers go to a private per-run JSONL file by default. --output PATH can append to a private file you own.
"""

import argparse
import json
import os
import re
import stat
import statistics
import tempfile
import time
import uuid
from typing import TextIO

from catix.agent.core import build_agent, final_answer
from catix.agent.tools import AgentContext
from catix.db import pg
from catix.settings import settings

PAST = r"\bбыл[аио]?\b|прошел|прошёл|состоялся|состоялась"
# (question, regexes that must all match the answer body, regex that must not match)
QUESTIONS = [
    ("Когда был тест по дискретке?", [r"5 октября|05\.10|2026-10-05"], r"4 октября|04\.10|13 октября"),
    ("До какого числа можно пройти социально-психологическое тестирование?", [r"15 октября|15\.10|2026-10-15"], None),
    ("Когда у английского был GA1 module test?", [r"14 октября|14\.10|2026-10-14"], r"15 октября"),
    ("Когда тьюторы ждали всех желающих в 313 аудитории?", [r"27 сентября|27\.09|2026-09-27"], None),
    ("Когда был тест GT1 по английскому?", [r"23 сентября|23\.09|2026-09-23"], None),
    ("Когда дедлайн подачи заявки кандидатом в старосты?", [r"6 октября|06\.10|2026-10-06"], None),
    ("Когда мидтерм по компарху?", [r"23 октября|23\.10|2026-10-23"], PAST),
    ("Когда review session по Test 1 по аналитической геометрии и в какой аудитории?", [r"16 октября|16\.10|2026-10-16", r"106"], PAST),
    ("Когда тест по матану?", [r"17 октября|17\.10|2026-10-17"], PAST),
    ("Когда был Единый день банков?", [r"4 сентября|04\.09|2026-09-04"], None),
]  # fmt: skip

# Several events in one answer; a future date must not be called past. FUTURE(d) is "<date> ... был/прошёл" nearby.
def _past_near(date_pattern: str) -> str:
    return rf"(?:{date_pattern})[^.\n]{{0,45}}(?:{PAST})|(?:{PAST})[^.\n]{{0,25}}(?:{date_pattern})"


HARD = [
    ("Когда и какие будут у меня мидтермы?",
     [r"23 октября|23\.10|2026-10-23", r"17 октября|17\.10|2026-10-17"],
     _past_near(r"23 октября|23\.10|17 октября|17\.10")),
    ("Какие тесты и контрольные ещё впереди?",
     [r"23 октября|23\.10|2026-10-23", r"17 октября|17\.10|2026-10-17"],
     _past_near(r"23 октября|23\.10|17 октября|17\.10")),
    ("Какие тесты уже прошли с начала сентября?",
     [r"5 октября|05\.10|2026-10-05", r"14 октября|14\.10|23 сентября|23\.09"],
     None),
]  # fmt: skip

CONFIGS = {
    "A": dict(annotate_dates=False),  # as at the start
    "C": dict(annotate_dates=True),   # dates resolved in code
}  # fmt: skip
# Model reasoning (thinking mode) was tried too and dropped: about 4x slower (~25 s instead of ~6 s per answer)
# with no visible gain on these questions.


def judge(answer: str, must: list[str], forbid: str | None) -> bool:
    text = answer
    return bool(answer.strip()) and all(re.search(p, text, re.I) for p in must) and not (forbid and re.search(forbid, text, re.I))


def reason(answer: str, must: list[str], forbid: str | None) -> str:
    """Why an answer was judged wrong: what is missing, or which wrong wording matched."""
    text = answer
    if not answer.strip():
        return "empty answer"
    if forbid and (m := re.search(forbid, text, re.I)):
        return f"wrong wording: {m.group(0)!r}"
    missing = [p for p in must if not re.search(p, text, re.I)]
    return f"missing: {missing}" if missing else "ok"


def _private_output(path: str | None) -> TextIO:
    if path is None:
        return tempfile.NamedTemporaryFile("w", prefix="catix-eval-dates-", suffix=".jsonl", encoding="utf-8", delete=False)

    def opener(name: str, flags: int) -> int:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise OSError("the output must be a private regular file you own, without hard links")
        except OSError:
            os.close(fd)
            raise
        return fd

    return open(path, "a", encoding="utf-8", opener=opener)


def _evaluate(
    names: list[str], questions: list[tuple[str, list[str], str | None]], reps: int,
    chat_ids: frozenset[int], output: TextIO,
) -> None:
    summary = {}
    for name in names:
        for key, value in CONFIGS[name].items():
            setattr(settings, key, value)
        agent = build_agent()
        passed, times, empty, lines = 0, [], 0, []
        for question, must, forbid in questions:
            marks = []
            for _ in range(reps):
                config = {"configurable": {"thread_id": uuid.uuid4().hex}}
                started = time.monotonic()
                try:
                    out = agent.invoke(
                        {"messages": [{"role": "user", "content": question}]},
                        config,
                        context=AgentContext(allowed_chat_ids=chat_ids),
                    )
                    answer = final_answer(out["messages"], out.get("sources") or {}).answer
                except Exception as e:  # noqa: BLE001
                    answer = ""
                    print(f"   error: {type(e).__name__}: {str(e)[:100]}", flush=True)
                times.append(time.monotonic() - started)
                ok = judge(answer, must, forbid)
                empty += not answer.strip()
                passed += ok
                marks.append("✓" if ok else "✗")
                if not ok:
                    lines.append(f"    ✗ {question}\n        {reason(answer, must, forbid)}")
                output.write(json.dumps({"config": name, "question": question, "ok": ok, "answer": answer}, ensure_ascii=False) + "\n")
                output.flush()
            print(f"[{name}] {''.join(marks)}  {question}", flush=True)
        total = len(questions) * reps
        summary[name] = (passed, total, statistics.median(times), max(times), empty)
        print(f"[{name}] correct {passed}/{total}, median {summary[name][2]:.0f}s, slowest {summary[name][3]:.0f}s, empty answers {empty}\n", flush=True)
        if lines:
            print("\n".join(lines[:16]), "\n", flush=True)
    print("== summary")
    for name, (passed, total, med, slow, empty) in summary.items():
        print(f"{name} {CONFIGS[name]}: {passed}/{total} correct ({passed / total:.0%}), median {med:.0f}s, slowest {slow:.0f}s, empty {empty}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate date answers using explicitly selected chats.")
    parser.add_argument("configs", nargs="*", metavar="CONFIG", help="A, C, or both (default: both)")
    parser.add_argument("--chat-id", type=int, action="append", required=True, help="chat to include, repeat for more chats")
    parser.add_argument("--reps", type=int, default=2)
    difficulty = parser.add_mutually_exclusive_group()
    difficulty.add_argument("--hard", action="store_true")
    difficulty.add_argument("--only-hard", action="store_true")
    parser.add_argument("--pick", help="comma-separated, 1-based question numbers")
    parser.add_argument("--output", help="append answers to this private JSONL file (default: a new private file)")
    args = parser.parse_intermixed_args()
    if any(name not in CONFIGS for name in args.configs):
        parser.error("CONFIG must be A or C")
    if args.reps <= 0:
        parser.error("--reps must be positive")
    questions = HARD if args.only_hard else QUESTIONS + HARD if args.hard else QUESTIONS
    if args.pick is not None:
        try:
            picks = [int(i) for i in args.pick.split(",")]
        except ValueError:
            parser.error("--pick must contain comma-separated question numbers")
        if any(not 1 <= i <= len(questions) for i in picks):
            parser.error(f"--pick question numbers must be between 1 and {len(questions)}")
        questions = [questions[i - 1] for i in picks]
    try:
        output = _private_output(args.output)
    except OSError as exc:
        parser.error(f"cannot open answer output: {exc}")
    with output:
        print(f"Answers: {output.name}", flush=True)
        try:
            _evaluate(args.configs or list(CONFIGS), questions, args.reps, frozenset(args.chat_id), output)
        finally:
            pg.close()


if __name__ == "__main__":
    main()
