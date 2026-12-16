#!/usr/bin/env python3
"""Local tests: conversion + eval harness with a mock endpoint.
No GPU, no network, no chain upload. Run: python3 train.test.py"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from convert_cast import cast_to_stream
from chain_to_stream import chain_to_stream
import eval as ev

HERE = os.path.dirname(os.path.abspath(__file__))
fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


# cast conversion: control tokens, wait, ansi dropped
s = cast_to_stream(os.path.join(HERE, "samples/sample.cast"))
check("ctrl-x token", "<CTRL-X>" in s)
check("ctrl-c token", "<CTRL-C>" in s)
check("wait token", "<WAIT>" in s)
check("ansi dropped", "\x1b" not in s)
check("stream intact", "potatoes are awesome" in s)

# chain conversion: human primary, machine excluded
synth = "/tmp/synth-chain-test.jsonl"
with open(synth, "w") as f:
    f.write(json.dumps({"kind": "command", "data":
                        {"origin": "human", "text": "ls -la"}}) + "\n")
    f.write(json.dumps({"kind": "machine_typed", "data":
                        {"text": "python -m http://c"}}) + "\n")
segs = chain_to_stream(synth)
check("human kept", "ls -la" in segs[0][0])
check("machine excluded", all("http" not in t for t, _ in segs))
segs2 = chain_to_stream(synth, machine_weight=0.2)
check("machine downweighted opt-in",
      any(w == 0.2 for _, w in segs2))

# eval harness against mock llama.cpp endpoint
class Mock(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        p = body["prompt"]
        content = ("4\n" if "2+2=" in p else
                   "<CTRL-X>y\n" if "nano" in p else
                   "<CTRL-C>" if "sleep" in p else "README.txt\n")
        resp = {"content": content,
                "completion_probabilities": [
                    {"top_logprobs": [{"token": "4", "logprob": -0.15},
                                      {"token": "5", "logprob": -2.5}]}]}
        data = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Mock)
threading.Thread(target=srv.serve_forever, daemon=True).start()
result = ev.run(f"http://127.0.0.1:{srv.server_port}")
check("eval arithmetic pass", result["results"][0]["pass"])
check("eval nano pass", result["results"][1]["pass"])
check("eval ctrl-c pass", result["results"][2]["pass"])
check("eval entropy computed",
      result["results"][0]["mean_entropy"] is not None)
check("eval score", result["score"] == 3)

print(f"\n{len(fails)} failures" if fails else "\nall pass")
sys.exit(1 if fails else 0)
