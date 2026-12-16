#!/usr/bin/env python3
"""asciinema cast (v2) -> stream training examples (JSONL).

A cast is real keystrokes, real timing, real control keys —
the data text corpora don't have, because nobody types CTRL,
they push control. Input events ("i") and output events ("o")
merge into one stream in time order, same level both directions.
Gaps over 2s become <WAIT>.

Usage: convert_cast.py cast1.cast [cast2.cast ...] > examples.jsonl
"""
import json
import sys

from streamfmt import bytes_to_stream, chunk_examples

WAIT_S = 2.0


def cast_to_stream(path: str) -> str:
    parts, last_t = [], None
    with open(path, encoding="utf-8") as f:
        header = json.loads(f.readline())
        assert header.get("version") == 2, f"{path}: only cast v2 supported"
        for line in f:
            line = line.strip()
            if not line:
                continue
            t, kind, data = json.loads(line)
            if kind not in ("i", "o"):
                continue
            if last_t is not None and t - last_t > WAIT_S:
                parts.append("<WAIT>")
            last_t = t
            parts.append(bytes_to_stream(data))
    return "".join(parts)


def main(paths):
    for path in paths:
        text = cast_to_stream(path)
        for ex in chunk_examples(text, source=f"asciinema:{path}"):
            print(json.dumps(ex))


if __name__ == "__main__":
    main(sys.argv[1:])
