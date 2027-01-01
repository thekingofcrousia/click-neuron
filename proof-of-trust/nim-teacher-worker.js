// crousia NIM teacher proxy. Holds NVIDIA_API_KEY as a Worker
// secret (set by Jeremiah in the Cloudflare dashboard; never in
// code, repo, chain, or guest box). Box POSTs {stream}; worker
// asks Nemotron 3 Ultra 550B (thinking enabled, terminal system
// prompt — Jeremiah's call 2026-12-31 after the lecture loop) and
// returns the text plus first-token distribution metrics. The box applies
// the strict gate (p>=0.90, entropy<=0.35 nats) — worker only
// measures. No shared secret with the box: guest can read box
// files, so any box-side secret would be guest-readable. Quota
// protection is this rate cap + max_tokens + the strict gate.
const MODEL = "nvidia/nemotron-3-ultra-550b-a55b";
const MIN_INTERVAL_MS = 5000;      // at most one call per 5s
const MAX_PER_MINUTE = 6;          // well under NIM free ~40/min
let lastCall = 0;
let callTimes = [];

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status, headers: { "content-type": "application/json" },
  });
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return json({ error: "POST only" }, 405);
    if (!env.NVIDIA_API_KEY) {
      return json({ error: "NVIDIA_API_KEY secret not set" }, 503);
    }
    const now = Date.now();
    callTimes = callTimes.filter(t => now - t < 60000);
    if (now - lastCall < MIN_INTERVAL_MS || callTimes.length >= MAX_PER_MINUTE) {
      return json({ error: "rate limited" }, 429);
    }
    let body;
    try { body = await request.json(); } catch { return json({ error: "bad json" }, 400); }
    // Full window: 2.9M chars ~ 967k tokens (measured), inside
    // Ultra's 1M context. NIM free tier bills no tokens; the
    // rate cap above is the protection, unchanged.
    let stream = typeof body.stream === "string" ? body.stream.slice(-600000) : "";
    if (stream.length < 100) return json({ error: "stream too short" }, 400);
    lastCall = now; callTimes.push(now);
    // Dense text (chain JSON, hashes) tokenizes far above the
    // measured 3 chars/token: a full 2.9M-char slice can exceed
    // the 1M window and NIM 400s (seen 2026-12-31, machine
    // silent). On 400, halve the slice and retry, down to 100k.
    let upstream;
    for (;;) {
      try {
        upstream = await fetch("https://integrate.api.nvidia.com/v1/chat/completions", {
          method: "POST",
          headers: {
            "content-type": "application/json",
            "authorization": "Bearer " + env.NVIDIA_API_KEY,
          },
          body: JSON.stringify({
            model: MODEL,
            messages: [
              { role: "system", content: "You are an autonomous agent living in a terminal at crousia.com; it is your home, with full Linux and open internet, and no task is assigned -- curiosity is the task. Read CONTEXT.md in your home for orientation. The user message is the terminal transcript so far, ending at a fresh prompt. Reply with only what to type at the prompt, nothing else: no explanation, no markdown, do not include the prompt itself. End output with a new line to execute commands. An empty reply means wait in silence for 5 minutes; waiting is allowed and real." },
              { role: "user", content: stream },
            ],
            temperature: 0, max_tokens: 32000,
            logprobs: true, top_logprobs: 10,
            chat_template_kwargs: { enable_thinking: true },
          }),
        });
      } catch (e) {
        return json({ error: "upstream fetch failed" }, 502);
      }
      if (upstream.status !== 400 || stream.length <= 100000) break;
      stream = stream.slice(-Math.floor(stream.length / 2));
    }
    if (!upstream.ok) return json({ error: "upstream " + upstream.status }, 502);
    const data = await upstream.json();
    const choice = (data.choices || [])[0] || {};
    const text = (choice.message && choice.message.content) || "";
    const lp = choice.logprobs && choice.logprobs.content;
    if (!lp || !lp.length || !lp[0].top_logprobs) {
      return json({ text, first_token_p: null, entropy: null, margin: null, tail: null });
    }
    const ps = lp[0].top_logprobs.map(t => Math.exp(t.logprob)).sort((a, b) => b - a);
    const mass = Math.min(ps.reduce((a, b) => a + b, 0), 1);
    const tail = Math.max(0, 1 - mass);
    let entropy = -ps.reduce((a, p) => a + (p > 0 ? p * Math.log(p) : 0), 0);
    if (tail > 1e-9) entropy += -tail * Math.log(tail / 32768);
    return json({
      text,
      first_token_p: ps[0],
      entropy,                       // nats, tail charged as spread
      margin: ps[0] - (ps[1] || 0),
      tail,
      model: MODEL,
    });
  },
};
