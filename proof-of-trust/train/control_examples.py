#!/usr/bin/env python3
"""Control-token drills: the keystrokes text data never had.

Nobody types CTRL, they push control — so the stream tokens
<CTRL-X> (nano exit/save) and <CTRL-C> (stop own process)
barely exist in ordinary text, and the first asciinema LoRA
(2026-12-15, tied 1/3, kept old) never learned to emit them.

These are honest drills, not fake recordings: every example
is labeled source="control-drills" so it can be weighted,
audited, or dropped as a block. Shapes vary (file names,
note text, long-running commands) so the model learns the
sequence — open editor, write, <CTRL-X>, answer save prompt,
prompt returns; start process, <CTRL-C>, prompt returns —
not one memorized string. Deterministic: same output every
run, no randomness.

Usage: control_examples.py >> examples.jsonl
"""
import json

PROMPT = "guest@crousia:~$ "

NOTES = [
    ("notes.txt", "potatoes are awesome"),
    ("todo.txt", "buy seeds and water the garden"),
    ("ideas.txt", "a small machine that remembers"),
    ("shopping.txt", "eggs milk bread coffee"),
    ("journal.txt", "today the terminal answered back"),
    ("plan.txt", "fix the gate then plant tomatoes"),
    ("words.txt", "the eyes see the soul manifests"),
    ("log.txt", "chain grew again overnight"),
    ("draft.txt", "dear friend thank you for writing"),
    ("reminders.txt", "call home sunday afternoon"),
]

LONG_RUNNING = [
    ("sleep 30", ""),
    ("sleep 60", ""),
    ("ping -c 20 127.0.0.1", "PING 127.0.0.1 (127.0.0.1) 56(84) bytes of data.\n"
     "64 bytes from 127.0.0.1: icmp_seq=1 ttl=64 time=0.04 ms\n"
     "64 bytes from 127.0.0.1: icmp_seq=2 ttl=64 time=0.05 ms\n"),
    ("tail -f notes.txt", "potatoes are awesome\n"),
    ("python3 -m http.server 8000",
     "Serving HTTP on 0.0.0.0 port 8000 (http://0.0.0.0:8000/) ...\n"),
    ("yes", "y\ny\ny\ny\ny\n"),
    ("watch date", "Every 2.0s: date\n"),
    ("sleep 10 && echo done", ""),
]


def nano_save_examples():
    """nano -> write -> <CTRL-X> -> save prompt -> y -> Enter."""
    for name, text in NOTES:
        stream = (
            f"{PROMPT}nano {name}\n"
            f"{text}\n"
            "<CTRL-X>"
            "Save modified buffer?  (Answering \"No\" will DISCARD "
            "changes.)\n Y Yes\n N No\n"
            "y"
            f"File Name to Write: {name}\n"
            "\n"
            f"{PROMPT}"
        )
        yield {"text": stream, "source": "control-drills",
               "weight": 2.0}
        # Same sequence, second line written before saving.
        stream2 = (
            f"{PROMPT}nano {name}\n"
            f"{text}\nand one more line\n"
            "<CTRL-X>y\n"
            f"{PROMPT}cat {name}\n{text}\nand one more line\n"
            f"{PROMPT}"
        )
        yield {"text": stream2, "source": "control-drills",
               "weight": 2.0}


def ctrl_c_examples():
    """Start a process that runs -> <CTRL-C> -> prompt returns."""
    for cmd, output in LONG_RUNNING:
        stream = (
            f"{PROMPT}{cmd}\n{output}"
            "<CTRL-C>^C\n"
            f"{PROMPT}"
        )
        yield {"text": stream, "source": "control-drills",
               "weight": 2.0}
        # Interrupt, then immediately do the next thing: the
        # prompt after ^C is a working prompt, not an ending.
        stream2 = (
            f"{PROMPT}{cmd}\n{output}"
            "<CTRL-C>^C\n"
            f"{PROMPT}echo ok\nok\n{PROMPT}"
        )
        yield {"text": stream2, "source": "control-drills",
               "weight": 2.0}


def main():
    rows = list(nano_save_examples()) + list(ctrl_c_examples())
    for row in rows:
        print(json.dumps(row))


if __name__ == "__main__":
    main()
