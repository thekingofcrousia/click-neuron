"""One symbol stream, same level both directions.

Terminal bytes -> training text. Control keys become their own
tokens (<CTRL-C> means the key, ^ stays a caret), matching
pot-shell.py KEY_TOKEN. ANSI color/cursor noise is dropped;
arrow keys become tokens. Long pauses become <WAIT> — timing
is data, pauses are data.
"""
import re

ARROWS = {"\x1b[A": "<UP>", "\x1b[B": "<DOWN>",
          "\x1b[C": "<RIGHT>", "\x1b[D": "<LEFT>"}
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")


def bytes_to_stream(data: str) -> str:
    out, i = [], 0
    while i < len(data):
        three = data[i:i + 3]
        if three in ARROWS:
            out.append(ARROWS[three]); i += 3; continue
        ch = data[i]
        if ch == "\x1b":
            m = ANSI.match(data, i)
            if m:
                i = m.end(); continue
            out.append("<ESC>"); i += 1; continue
        if ch == "\r":
            out.append("\n"); i += 1
            if i < len(data) and data[i] == "\n":
                i += 1
            continue
        if ch == "\t":
            out.append("<TAB>")
        elif ch == "\x7f":
            out.append("<BACKSPACE>")
        elif "\x01" <= ch <= "\x1a":
            out.append(f"<CTRL-{chr(ord(ch) + 64)}>")
        elif ch == "\x00" or ch == "\x07":
            pass  # NUL / bell: noise, not stream
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def chunk_examples(text: str, source: str, weight: float = 1.0,
                   size: int = 2000, min_len: int = 200):
    """Split a stream into training examples on line boundaries."""
    examples, buf = [], ""
    for line in text.splitlines(keepends=True):
        if len(buf) + len(line) > size and len(buf) >= min_len:
            examples.append({"text": buf, "source": source, "weight": weight})
            buf = ""
        buf += line
    if len(buf) >= min_len:
        examples.append({"text": buf, "source": source, "weight": weight})
    return examples
