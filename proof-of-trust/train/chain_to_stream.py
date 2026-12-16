#!/usr/bin/env python3
"""chain.jsonl -> stream training examples (JSONL).

The chain is Jeremiah's. This script runs where the chain
lives (on the box) and writes examples locally. Nothing here
uploads anything anywhere. If training runs on a free GPU
elsewhere, the chain examples are the part that would leave —
that is Jeremiah's call, made explicitly, never by default.
The asciinema examples are public and can travel freely.

Human stream is primary. Machine-typed text is excluded by
default (never train on machine output as if it were human);
--machine-weight 0.2 includes it downweighted.

Usage (on the box):
  chain_to_stream.py /var/lib/proof-of-trust/chain.jsonl > chain.jsonl.examples
"""
import argparse
import json
import sys

from streamfmt import chunk_examples

PROMPT = "guest@crousia:~$ "


def chain_to_stream(path: str, machine_weight: float = 0.0):
    """Yield (text, weight) segments in chain order."""
    human, machine = [], []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind, data = rec.get("kind"), rec.get("data") or {}
            if kind == "command" and data.get("origin") in ("human", "mixed"):
                human.append(PROMPT + data.get("text", "") + "\n")
            elif kind == "machine_typed" and machine_weight > 0:
                machine.append(data.get("text", ""))
    segments = [("".join(human), 1.0)]
    if machine:
        segments.append(("".join(machine), machine_weight))
    return segments


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("chain")
    ap.add_argument("--machine-weight", type=float, default=0.0)
    ap.add_argument("--repeat", type=int, default=5,
                    help="chain examples repeat this many times: "
                         "small dataset, weighted heavy")
    args = ap.parse_args()
    for text, weight in chain_to_stream(args.chain, args.machine_weight):
        for ex in chunk_examples(text, source="chain", weight=weight,
                                 min_len=100):
            for _ in range(args.repeat if weight == 1.0 else 1):
                print(json.dumps(ex))


if __name__ == "__main__":
    main()
