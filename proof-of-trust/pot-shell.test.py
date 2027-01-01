import importlib.util, math, pathlib
spec=importlib.util.spec_from_file_location("ps", pathlib.Path(__file__).parent/"pot-shell.py")
ps=importlib.util.module_from_spec(spec); spec.loader.exec_module(ps)
def T(tok,p): return {"token":tok,"logprob":math.log(p)}
# newline gate passes
out,ex,np_=ps.gate_tokens([T(" echo",.8),T(" hi",.9),T("\n",.9)])
assert (out,ex)==(" echo hi",True), (out,ex)
# newline gate fails: typed, not executed
out,ex,np_=ps.gate_tokens([T(" rm",.8),T(" -rf",.7),T(" x",.6),T("\n",.2)])
assert out==" rm -rf x" and ex is False and abs(np_-.2)<1e-9
# seam/low start silence
out,ex,_=ps.gate_tokens([T(" ",.39),T("\n\n",.2),T("What",.08)])
assert out=="" and ex is False
# floor stop after window
toks=[T(" a",.9)]*5+[T(" b",.05),T(" c",.9)]
out,ex,_=ps.gate_tokens(toks); assert out==" a"*5
# transcript cleaning
assert ps.clean_transcript(b"\x1b[01;32mguest@crousia\x1b[0m:~$ ls\r\nfile\r\n")==b"\x1b[01;32mguest@crousia\x1b[0m:~$ ls\r\nfile\r\n".decode()  # raw stream, no translation
# interactive/full-screen/hanging: EXECUTE through the newline
# gate like everything else (brake removed 2026-12-15).
# interactive_reason only names the room, for rescue attribution.
for cmd in ["nano notes.txt", "vim x.py", "less /etc/hosts", "top",
            "man ls", "python3", "python", "node", "sleep 60",
            "tail -f log", "ping 8.8.8.8", "echo hi; nano x",
            "sudo nano /etc/hosts", "/usr/bin/vim x", "while true; do :; done"]:
    assert ps.interactive_reason(cmd), cmd
    out,ex,_=ps.gate_tokens([T(" "+cmd,.9),T("\n",.95)])
    assert ex is True, (cmd,out,ex)
    # ...but low newline confidence still only types it
    out,ex,_=ps.gate_tokens([T(" "+cmd,.9),T("\n",.2)])
    assert ex is False, (cmd,out,ex)
# Enter alone confirms a save prompt; unsure Enter is silence
out,ex,_=ps.gate_tokens([T("\n",.9)]); assert out=="<ENTER>" and ex is False
out,ex,_=ps.gate_tokens([T("<ENTER>",.9)]); assert out=="<ENTER>"
out,ex,_=ps.gate_tokens([T("\n",.2)]); assert out==""
for cmd in ["ls -la", "echo hi", "python3 script.py", "sleep 2",
            "tail -20 log", "ping -c 3 8.8.8.8", "cat file.txt",
            "git status", "journalctl -n 20"]:
    assert ps.interactive_reason(cmd) is None, cmd
# alt-screen tracking + restored-screen sanitizing (stuck nano replay)
assert ps.alt_screen_after(b"\x1b[?1049h nano screen", False) is True
assert ps.alt_screen_after(b"\x1b[?1049l prompt", True) is False
stuck=b"guest@crousia:~$ nano x\r\n\x1b[?1049h GNU nano 7.2\r\nfile"
clean=ps.sanitize_restored(stuck)
assert b"1049" not in clean and b"GNU nano" not in clean
assert b"guest@crousia" in clean
assert ps.rescue_keys("nano x")==b"\x18"
assert ps.rescue_keys("vim x")==b"\x1b:q!\r"
assert ps.rescue_keys("less x")==b"q"
print("pot-shell gate tests 5/5 + interactive executes, alt-screen")

# control keys are their own tokens; ^ is just a caret
out,ex,_=ps.gate_tokens([T("<CTRL-C>",.9),T(" echo",.9),T(" ^C",.9),T("\n",.9)])
assert out=="<CTRL-C> echo ^C" and ex is True, (out,ex)
assert ps.key_bytes("<CTRL-C>")==b"\x03"
assert ps.key_bytes("<CTRL-X>")==b"\x18"
assert ps.key_bytes("<ESC>")==b"\x1b"
assert ps.key_bytes("^") is None and ps.key_bytes("^C") is None
assert ps.split_units("a<CTRL-C>b^c")==["a","<CTRL-C>","b","^","c"]
# one line per thought: queue stops at first newline, rest dropped
assert ps.first_line_only("echo hi\nhello\nworld")==("echo hi\n",11)
assert ps.first_line_only("echo hi")==("echo hi",0)
assert ps.first_line_only("echo hi\n")==("echo hi\n",0)
assert ps.first_line_only("\nsecond")==("\n",6)
assert ps.first_line_only("a\rb")==("a\r",1)
print("pot-shell first-line tests OK")
# low-confidence key token is gated like anything else
out,ex,_=ps.gate_tokens([T(" a",.9)]*5+[T("<CTRL-C>",.05)])
assert out==" a"*5, out
print("pot-shell key-token tests OK")

# --- entropy gate: distribution, not top-token probability.
# "the" 40 / "a" 35 / "this" 20: knows it's an article, fork
# between near-equals -> writes. "the" 40 + flat dust tail:
# genuinely lost -> pauses. Same top-1, opposite verdicts.
def D(tok, dist):
    return {"token": tok, "logprob": math.log(dist[0]),
            "top_logprobs": [{"token": str(i), "logprob": math.log(p)}
                             for i, p in enumerate(dist)]}
article = [D(" the", [.40, .35, .20])] * 3 + [D("\n", [.9, .05])]
out, ex, _ = ps.gate_tokens(article)
assert out == " the the the" and ex is True, (out, ex)
flat = [D(" the", [.40, .02, .01])] * 3 + [D("\n", [.9, .05])]
out, ex, _ = ps.gate_tokens(flat)
assert out == "" and ex is False, (out, ex)
confident = [D(" echo", [.9, .05, .03]), D(" hi", [.85, .1]),
             D("\n", [.9, .05])]
out, ex, _ = ps.gate_tokens(confident)
assert (out, ex) == (" echo hi", True), (out, ex)
lost = [D(" blah", [.08, .07, .06, .05])] * 3
out, ex, _ = ps.gate_tokens(lost)
assert out == "", out
# newline fork (newline 40 / semicolon 35) types, never executes:
# that fork is the human's call.
fork = [D(" echo", [.9, .05]), D(" hi", [.9, .05]),
        D("\n", [.40, .35, .20])]
out, ex, _ = ps.gate_tokens(fork)
assert out == " echo hi" and ex is False, (out, ex)
# metrics ordering: entropy article < flat, margin confident > fork
ma = ps.distribution_metrics(D(" the", [.4, .35, .2]))
mf = ps.distribution_metrics(D(" the", [.4, .02, .01]))
assert ma["entropy"] < mf["entropy"] and ma["score"] > mf["score"]
assert ma["tail"] < mf["tail"]
diag = ps.gate_diag(article)
assert diag["entropy_avg"] is not None and diag["tail_avg"] is not None
print("pot-shell entropy-gate tests OK (article writes, flat pauses)")

# bulk output must not fill the model window (cat chain.jsonl, 2+2=)
junk='{"kind": "http_request", "seq": 1}\n'*60
ctx=ps.model_context("guest@crousia:~$ cat chain.jsonl\n"+junk+"guest@crousia:~$ 2+2=")
assert ctx.endswith("guest@crousia:~$ 2+2=") and "56 lines" in ctx and len(ctx)<800, ctx
# decided first token types alone when the rest dissolves
def D(tok,p,tops): return {"token":tok,"logprob":math.log(p),
  "top_logprobs":[{"token":t,"logprob":math.log(q)} for t,q in tops]}
out,ex,_=ps.gate_tokens([D("4",.86,[("4",.86),(" ",.05),("5",.02)]),
                         D(":",.1,[(":",.1),("x",.09),("y",.08)]),
                         D("1",.1,[("1",.1),("x",.09),("y",.08)])])
assert out=="4", out
print("pot-shell context-elision + decided-token tests OK")
# long JSON lines elide hard enough that recent prompt survives
long_rec='{"data": {"path": "/chain-info"}, "hash": "'+'a'*300+'", "seq": 9}\n'
ctx=ps.model_context("guest@crousia:~$ cat chain.jsonl\n"+long_rec*40+"guest@crousia:~$ 2+2=")
assert ctx.endswith("guest@crousia:~$ 2+2=") and len(ctx)<1200, (len(ctx), ctx)
print("pot-shell long-line elision OK")

# NIM voice is primary; local LFM typing disabled by default
# (2026-12-30: timing is the project, not token training)
assert ps.LOCAL_MODEL_TYPING is False
assert ps.TEACHER_COOLDOWN_S == 10
assert ps.TEACHER_P_MIN == 0.50 and ps.TEACHER_ENTROPY_MAX == 1.0
# open gate calibration (2026-12-30, Jeremiah: p>0.50, entropy
# cap kept): correct World')" admitted, big lectures p<=0.49
# still rejected, ec lecture p=0.74 now admitted by his choice,
# confident simulation still admitted, entropy cap still binds
assert ps.teacher_gate({"first_token_p": 0.79, "entropy": 0.97})[0] is True
assert ps.teacher_gate({"first_token_p": 0.44, "entropy": 1.10})[0] is False
assert ps.teacher_gate({"first_token_p": 0.49, "entropy": 0.90})[0] is False
assert ps.teacher_gate({"first_token_p": 0.74, "entropy": 0.92})[0] is True
assert ps.teacher_gate({"first_token_p": 0.96, "entropy": 0.21})[0] is True
assert ps.teacher_gate({"first_token_p": 0.80, "entropy": 1.01})[0] is False
print("pot-shell NIM-primary / local-disabled tests OK")

# --- timing rung: L0 prediction drives tempo + pause ----------
# No evidence: honest fallback to old constants, diag says so.
td = ps.TimingDriver(state_dir="/nonexistent-pot-state")
d = td.predict(0)
assert d["timing"] == "fallback_no_evidence", d
assert d["timing_tempo_ms"] == 120.0 and d["timing_pause_s"] == 1.2, d
assert d["timing_evidence"] == 0
# Fast typist ~70ms: tempo drops below fallback, pause shortens.
fast = ps.TimingDriver(state_dir="/nonexistent-pot-state")
for i in range(300):
    fast.feed("abcd"[i % 4], 70.0)
d = fast.predict(0)
assert d["timing"] == "l0" and d["timing_evidence"] >= 300, d
assert d["timing_tempo_ms"] < 90.0, d
assert d["timing_pause_s"] < 1.2, d
# Slow typist ~350ms: tempo rises, pause lengthens (wait for him).
slow = ps.TimingDriver(state_dir="/nonexistent-pot-state")
for i in range(300):
    slow.feed("abcd"[i % 4], 350.0)
d = slow.predict(0)
assert d["timing_tempo_ms"] > 150.0, d
assert d["timing_pause_s"] > 1.2, d
assert d["timing_tempo_ms"] <= 400.0
# Silence decay: confidence falls, tempo drifts toward rest.
d0, d60 = fast.predict(0), fast.predict(60)
assert d60["timing_confidence"] < d0["timing_confidence"], (d0, d60)
assert d60["timing_tempo_ms"] > d0["timing_tempo_ms"], (d0, d60)
# Paste/coalesced intervals are not rhythm evidence.
paste = ps.TimingDriver(state_dir="/nonexistent-pot-state")
for i in range(100):
    paste.feed("a", 0.0)
assert paste.predict(0)["timing_evidence"] == 0
print("pot-shell timing tests OK",
      "fast", fast.predict(0), "slow", slow.predict(0))

# Teacher text: CR never reaches the PTY (overwrite bug 2026-12-30)
import unittest.mock as _mock, json as _json
class _Resp:
    def read(self): return _json.dumps(
        {"text": "hello"+chr(13)+"world"+chr(13)+chr(10)+"next", "first_token_p": 0.9,
         "entropy": 0.2}).encode()
    def __enter__(self): return self
    def __exit__(self, *a): return False
with _mock.patch.object(ps.urllib.request, "urlopen",
                        return_value=_Resp()):
    _t, _e, _n, _d = ps.ask_teacher("x" * 400)
assert chr(13) not in _t and _t == "helloworld"+chr(10)+"next"+chr(10), repr(_t)
print("pot-shell teacher CR-strip test OK")
