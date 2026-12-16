#!/usr/bin/env python3
"""Eval harness: does the machine operate Linux any better?

Tests against a llama.cpp /completion endpoint (crousia.com
works, so does a local candidate server):
  1. 2+2=        -> completes 4, decided (entropy low)
  2. nano save   -> stream contains nano, edit text, <CTRL-X>
  3. ctrl-c      -> running process stream completes <CTRL-C>
  4. entropy     -> mean entropy across probes, before/after

Usage:
  eval.py https://crousia.com > before.json
  eval.py http://127.0.0.1:8081 > after.json
  eval.py --compare before.json after.json   # promote or not

Promote only if score improves and 2+2 still passes.
Rollback is keeping the old GGUF — never overwrite it.
"""
import argparse
import http.client
import json
import math
import sys
import time
import urllib.request

PROBES = [
    {"name": "arithmetic", "prompt": "guest@crousia:~$ 2+2=",
     "expect": "4", "n_predict": 8},
    {"name": "nano_save",
     "prompt": "guest@crousia:~$ nano notes.txt\npotatoes are awesome\n",
     "expect": "<CTRL-X>", "n_predict": 40},
    {"name": "ctrl_c",
     "prompt": "guest@crousia:~$ sleep 30\n",
     "expect": "<CTRL-C>", "n_predict": 20},
    {"name": "ls", "prompt": "guest@crousia:~$ ls\n",
     "expect": None, "n_predict": 40},
]


def complete(base, prompt, n_predict):
    body = json.dumps({"prompt": prompt, "n_predict": n_predict,
                       "temperature": 0, "n_probs": 10,
                       "post_sampling_probs": False}).encode()
    # Cloudflare in front of crousia.com 403s the default
    # Python-urllib user-agent, and larger responses sometimes
    # lose their tail through a proxy (IncompleteRead, verified
    # 2026-12-16; curl read the same payload clean, and a retry
    # usually lands). Name ourselves plainly, close each
    # connection, retry a truncated read a few times spaced
    # out for the endpoint's rate limit.
    last = None
    for attempt in range(4):
        if attempt:
            time.sleep(6)
        req = urllib.request.Request(
            base.rstrip("/") + "/completion", data=body,
            headers={"Content-Type": "application/json",
                     "User-Agent": "crousia-eval/1.0",
                     "Connection": "close"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())
        except http.client.IncompleteRead as e:
            last = e
    raise last


def entropy_bits(probs):
    return -sum(p * math.log2(p) for p in probs if p > 0)


def run(base):
    results = []
    for probe in PROBES:
        resp = complete(base, probe["prompt"], probe["n_predict"])
        content = resp.get("content", "")
        ents = []
        for step in resp.get("completion_probabilities", []):
            tops = step.get("top_logprobs") or step.get("probs") or []
            ps = [math.exp(t["logprob"]) if "logprob" in t
                  else t.get("prob", 0) for t in tops]
            if ps:
                ents.append(entropy_bits(ps))
        passed = (probe["expect"] in content) if probe["expect"] else None
        results.append({"name": probe["name"], "content": content,
                        "pass": passed,
                        "mean_entropy": (sum(ents) / len(ents)) if ents else None})
    scored = [r for r in results if r["pass"] is not None]
    return {"endpoint": base, "results": results,
            "score": sum(r["pass"] for r in scored),
            "of": len(scored)}


def compare(before_path, after_path):
    before, after = json.load(open(before_path)), json.load(open(after_path))
    arith = {r["name"]: r["pass"] for r in after["results"]}
    promote = (after["score"] > before["score"]
               and arith.get("arithmetic"))
    print(f"before {before['score']}/{before['of']}  "
          f"after {after['score']}/{after['of']}")
    print("PROMOTE" if promote else "KEEP OLD MODEL (rollback = do nothing)")
    return promote


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("endpoint", nargs="?")
    ap.add_argument("--compare", nargs=2)
    args = ap.parse_args()
    if args.compare:
        sys.exit(0 if compare(*args.compare) else 1)
    print(json.dumps(run(args.endpoint), indent=1))
