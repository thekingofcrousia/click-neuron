# Train the machine

The model knows Linux as literature, not as a place you move
around in — because nobody types CTRL, they push control, so
text data never had the keystrokes. This pipeline trains it
on streams that do.

## Data, plainly

1. **asciinema casts** — public terminal recordings: real
   keystrokes, timing, control keys. `fetch_casts.py` grabs
   chosen public casts by ID, cached, one per second.
   `convert_cast.py` turns them into stream examples:
   input and output one stream, `<CTRL-C>` tokens, `<WAIT>`
   for pauses. Casts are their authors' work; keep the
   sample modest, attribution rides in the source field.
2. **Control drills** — `control_examples.py`, honest labeled
   drills (`source="control-drills"`, weight 2): nano write →
   `<CTRL-X>` → save prompt → prompt returns; long-running
   process → `<CTRL-C>` → prompt returns. Added 2026-12-16
   after the first asciinema LoRA tied 1/3 and never emitted
   either token. Append to examples.jsonl before training.
3. **The chain** — Jeremiah's own stream, the only dataset
   with his tempo. `chain_to_stream.py` runs where the chain
   lives and writes examples locally. **Nothing uploads the
   chain anywhere.** Human stream primary, machine-typed
   excluded (never train on machine output as human).

## Where training runs

- **Free GPU (Kaggle/Colab T4)** — intended path, ~30–60 min.
  `train_free_gpu.ipynb`. The one account step: Jeremiah
  signs into Kaggle or Colab once. Asciinema-only training
  can run there with no personal data at all. Adding chain
  examples means uploading Jeremiah's stream to that GPU —
  his explicit call, never default.
- **CPU on the box** — honest estimate: days, and it starves
  the live machine. `--cpu-small` proves the loop only.

## Method

LoRA on LFM2.5-1.2B-Instruct via Transformers + PEFT —
Liquid's own documented path, their published target modules.
Raw completion on stream text. No chat template, no
instruction costume.

## Promote only if better

`eval.py` probes 2+2=4, nano save (`<CTRL-X>`), Ctrl-C own
process, and mean entropy. Run it against the current model
and the candidate; `--compare` says PROMOTE or KEEP OLD.
Rollback is doing nothing — the old GGUF is never overwritten.

## What Jeremiah must do

Ideally nothing until the account step: one Kaggle or Colab
sign-in when he wants the GPU run, and the yes/no on whether
chain examples travel to it. Everything else is machine work.
