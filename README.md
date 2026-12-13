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
