"""A check of the final answer in code: a flood, one line or phrase written dozens of times.

Asked for "весь вывод for i in range(1, 100)" the model wrote the 99 numbers one per line, although its prompt
(roles.SUPERVISOR, Usage) forbids long repetitive output. FLOOD_RUN or more non-blank lines in a row, or one phrase of
1 to MAX_PHRASE words repeated FLOOD_RUN or more times in a row, of the same shape (digits count as one: 1, 2 and 99 are
alike) are a flood. `compact` keeps KEPT of its first and last items, with … between them.
"""

import re

FLOOD_RUN = 40  # same-shaped lines or phrases in a row from which an answer is a flood
MAX_PHRASE = 4  # words of the longest phrase whose repetition inside the text is looked for
KEPT = 3  # items kept at each end of a cut flood: "1 2 3 … 97 98 99"

_DIGITS = re.compile(r"\d+")
_LINE = re.compile(r"[^\n]*\S[^\n]*")
_WORD = re.compile(r"\S+")


def _shape(text: str) -> str:
    return _DIGITS.sub("0", text.strip().lower())


def _line_run(text: str) -> tuple[int, int] | None:
    """The first run of FLOOD_RUN same-shaped non-blank lines: (the end of its KEPT-th line, the start of its KEPT-th line
    from the end); None without one."""
    lines = list(_LINE.finditer(text))
    shapes = [_shape(m.group()) for m in lines]
    i = 0
    while i < len(lines):
        j = i
        while j + 1 < len(lines) and shapes[j + 1] == shapes[i]:
            j += 1
        if j - i + 1 >= FLOOD_RUN:
            return lines[i + KEPT - 1].end(), lines[j - KEPT + 1].start()
        i = j + 1
    return None


def _phrase_run(text: str) -> tuple[int, int] | None:
    """The first phrase of 1 to MAX_PHRASE words repeated FLOOD_RUN times in a row: (the end of its KEPT-th repetition,
    the start of its KEPT-th repetition from the end); None without one."""
    words = list(_WORD.finditer(text))
    shapes = [_shape(m.group()) for m in words]
    for n in range(1, MAX_PHRASE + 1):
        i = 0
        while i + n <= len(shapes):
            phrase = shapes[i : i + n]
            reps = 1
            while shapes[i + reps * n : i + (reps + 1) * n] == phrase:
                reps += 1
            if reps >= FLOOD_RUN:
                return words[i + KEPT * n - 1].end(), words[i + (reps - KEPT) * n].start()
            i += max(1, (reps - 1) * n)
    return None


def is_flood(text: str) -> bool:
    return _line_run(text) is not None or _phrase_run(text) is not None


def compact(text: str) -> str:
    """`text` with every flood cut to its first and last KEPT items: lines around a line "…", words around " … "."""
    while (cut := _line_run(text)) is not None:
        text = f"{text[: cut[0]]}\n…\n{text[cut[1] :]}"
    while (cut := _phrase_run(text)) is not None:
        text = f"{text[: cut[0]]} … {text[cut[1] :]}"
    return text
