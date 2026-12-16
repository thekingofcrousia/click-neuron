#!/usr/bin/env python3
"""Fetch public asciinema casts by ID, modestly and cached.

Only fetch casts you have chosen. Casts are their authors'
work; public does not mean license-free — keep the sample
small, keep attribution (source field carries the cast ID),
and drop any cast whose author objects.

Usage: fetch_casts.py ID [ID ...]   # downloads to casts/
       fetch_casts.py --file ids.txt
"""
import os
import sys
import time
import urllib.request

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "casts")
UA = "proof-of-trust-train/1.0 (personal research; modest sample)"


def fetch(cast_id: str) -> str:
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{cast_id}.cast")
    if os.path.exists(path):
        return path
    url = f"https://asciinema.org/a/{cast_id}.cast"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    time.sleep(1.0)  # one per second, no hammering
    return path


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--file"]:
        args = [l.strip() for l in open(args[1]) if l.strip()]
    for cast_id in args:
        print(fetch(cast_id))
