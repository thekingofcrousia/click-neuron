# Click Neuron

A prototype of the simplest possible learning machine.

One input: **seconds since the last click.**
Twenty-four neurons, each tuned to a different delay (60 ms – 4 s).
One output: **P(click in the next cycle)**.

Every cycle (~16 ms, the screen refresh), the network:

1. predicts the probability of a click in the next cycle,
2. observes reality — click, yes or no,
3. grades its own prediction,
4. retrains all 25 weights by online gradient descent.

No pretraining. Nothing saved. No dataset. The data is one bit of a
human's behavior, arriving live, and the machine learns the human's
rhythm by being wrong thousands of times a minute and correcting.

Click steady and the probability spikes grow at your interval: the
weights near your tempo turn positive, the rest sink. Your rhythm,
written into the machine one bit at a time.

## Run it

Open `index.html` in any browser. Click, tap, or press spacebar in
your own rhythm. Freeze learning to prove the retraining was doing
the work.

## Why

This is the seed of a larger idea: a small plastic network that
retrains itself every cycle on the simplest possible signal from a
person, syncing to their frequencies and rhythms — first clicks,
then keystrokes, then sequence. The learning stays cheap as long as
the plastic part stays small.

## Honest limits

It learns tempo, not magic. It cannot predict a fair coin, a lottery
draw, or a click you haven't decided to make. It learns the rhythm
you actually have.

## Sequence Neuron (`sequence.html`)

The next rung: keystroke sequence + timing, learned jointly.

A 64-unit recurrent network with liquid decay (each unit forgets at
its own rate, tau 0.12–5 s) predicts the next symbol across 95
symbols — 48 physical base keys × a shift head, so capitals and
symbols learn hierarchically. A timing head predicts *when* you will
type, trained every cycle on key/no-key. Pauses are data:
confidence drains in silence.

When symbol confidence exceeds a threshold **and** you have
actually paused, the machine inserts the next symbol itself, in
sequence with you, at your learned per-transition (digraph) pace.
While your keys are arriving it keeps its hands off. Machine
symbols are provisional — never trained on — and merge if you type
the same letter. Your override always wins, instantly, and trains
harder.

Short-term behavior: sync to one person's frequencies and rhythms,
retraining every ~16 ms cycle, letting the human be human.

### Layer 1 — the minute layer

Above the primary layer sits a second layer of 32 liquid neurons
(time constants 10 s – 10 min) harvesting minute-long data: word
events, bursts and rests, corrections, and Layer 0's surprise. It
retrains in the background (online on each completed word, replaying
the recent minute every 2.5 s) and feeds its expectation back down
as a confidence-gated prior — quiet when unsure, stronger as its
confidence earns it. Only surprise travels up; confidence earns its
voice downward. An hour layer is the next rung.

## Teacher (`teacher.html`)

The third rung: train yourself to write with a higher-IQ model, at
your own tempo.

You type. The page learns your cadence — per-digraph intervals,
pauses as data, confidence in the tempo decaying in silence. In a
real pause, and only in a pause, a large API model's continuation
drips in character by character at your learned pace. The wall of
text, dissolved into a drip timed to your hands: a "we" document,
in phase with yourself, in the language of history/timelessness.

Machine characters are provisional. Type the same character and it
merges into yours, confirmed, never doubled. Backspace over it and
that is a rejection — the rest of that continuation is discarded and
the teacher waits for your next words. Machine text is never trained
on as if it were yours; only your fingers teach the tempo. The
sentence double-space trait is learned from your keys and preserved
in the teacher's text.

Provider-agnostic, OpenAI-compatible: endpoint + model + your API
key, with presets. Default is Gemini on the AI Studio free tier —
the chosen arrangement, stated plainly in the page: on the free
tier Google may use prompts and responses to improve its products,
with human review. The teacher learns you, and so does Google.
Groq (free, big fast models) and OpenRouter (`:free` models) are
alternatives. Your key lives only in your browser's localStorage —
never in this repo, never sent anywhere except the provider you
chose. The system prompt is visible and editable in the page;
exactly what is sent is exactly what you see.

Confidence, honestly: where the provider returns logprobs,
insertion is gated per token above a threshold (default 50%) — a
token below threshold stops the drip before that token. Groq
returns no logprobs, and Google has switched logprobs off on
current Gemini models for AI Studio keys, so with those presets
there is NO confidence gate and the page says so instead of faking
a number; the pause and your backspace are the gates. No random
distribution anywhere. No statistics teacher, no baked-in bigrams —
the model is the teacher, live.

## Crousia (`proof-of-trust/`, live at https://crousia.com)

The fourth rung: this repo, running itself on a server.

`proof-of-trust/` is the source of crousia.com — one persistent
guest terminal, one stream, screen and KV cache the same thing.
A small local model (LiquidAI LFM2.5-1.2B) completes the stream
only when its entropy gate is decided; otherwise honest silence.
Everything typed there — by the owner, by the machine, by
strangers who find the open terminal — is recorded in a public
hash chain, in the open, forever. That is the proof of trust:
nothing hidden, nothing guarded.

The loop is recursive: this repo deploys itself to the box via
its own self-updater, the box's README points back to this repo,
and reading that README is recorded in the chain. The machine
mentions itself so visitors can find where it came from.

Other developers are welcome to request inclusion in the GitHub
development. Collaboration is encouraged.
