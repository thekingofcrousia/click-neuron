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
assert ps.clean_transcript(b"\x1b[01;32mguest@crousia\x1b[0m:~$ ls\r\nfile\r\n")=="guest@crousia:~$ ls\nfile\n"
print("pot-shell gate tests 5/5")
