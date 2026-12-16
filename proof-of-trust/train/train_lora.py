#!/usr/bin/env python3
"""LoRA fine-tune LFM2.5-1.2B on stream examples.

Verified path (Liquid's own docs + official LoRA adapter):
Transformers + PEFT, target modules q/k/v/out_proj (attention),
w1/w2/w3 (MLP), in/out_proj (conv). Raw completion training —
no chat template, no instruction costume. The stream is the text.

Where it runs:
  Free GPU (Kaggle T4 / Colab T4): ~30-60 min for a few
    thousand examples, 2-3 epochs. This is the intended path.
  CPU on the crousia box (ARM, no GPU): honest estimate
    DAYS for the same job, and it would starve the live
    machine. Documented so nobody pretends otherwise.
    --cpu-small trains on a tiny subset to prove the loop.

Usage:
  pip install transformers peft torch datasets accelerate
  train_lora.py examples.jsonl --out adapter/
  train_lora.py examples.jsonl --out adapter/ --merge merged/
Then convert merged/ to GGUF with llama.cpp convert_hf_to_gguf.py
and quantize Q4_K_M; eval before promoting (eval.py).
"""
import argparse
import json


def load_examples(path):
    rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
    # Honor the weight field (chain x5, control drills x2) by
    # repetition. It was silently ignored before 2026-12-16, so
    # weighted examples trained at weight 1 like everything else.
    weighted = []
    for r in rows:
        weighted.extend([r] * max(1, round(r.get("weight", 1.0))))
    print(f"{len(rows)} examples ({len(weighted)} after weighting), "
          f"{sum(len(r['text']) for r in rows)} chars, "
          f"sources: {sorted({r['source'].split(':')[0] for r in rows})}")
    return weighted


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("examples")
    ap.add_argument("--out", default="adapter")
    ap.add_argument("--merge", default=None)
    ap.add_argument("--model", default="LiquidAI/LFM2.5-1.2B-Instruct")
    ap.add_argument("--epochs", type=float, default=3.0)
    ap.add_argument("--lr", type=float, default=5e-5)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--cpu-small", action="store_true")
    args = ap.parse_args()

    rows = load_examples(args.examples)
    if args.cpu_small:
        rows = rows[:50]
        args.epochs = 1.0
        print("cpu-small: 50 examples, 1 epoch — proves the loop only")

    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import (AutoModelForCausalLM, AutoTokenizer,
                              DataCollatorForLanguageModeling, Trainer,
                              TrainingArguments)

    tok = AutoTokenizer.from_pretrained(args.model)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    ds = Dataset.from_list([{"text": r["text"]} for r in rows])
    ds = ds.map(lambda b: tok(b["text"], truncation=True, max_length=1024),
                batched=True, remove_columns=["text"])

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        dtype=torch.bfloat16 if torch.cuda.is_available()
        else torch.float32)
    model = get_peft_model(model, LoraConfig(
        r=args.rank, lora_alpha=32, lora_dropout=0.05, task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "out_proj",
                        "w1", "w2", "w3", "in_proj"]))
    model.print_trainable_parameters()

    Trainer(
        model=model, train_dataset=ds,
        data_collator=DataCollatorForLanguageModeling(tok, mlm=False),
        args=TrainingArguments(
            output_dir=args.out, per_device_train_batch_size=2,
            gradient_accumulation_steps=4, num_train_epochs=args.epochs,
            learning_rate=args.lr, logging_steps=10, save_strategy="no",
            bf16=torch.cuda.is_available(), report_to=[]),
    ).train()
    model.save_pretrained(args.out)
    tok.save_pretrained(args.out)
    print(f"adapter saved to {args.out}")

    if args.merge:
        merged = model.merge_and_unload()
        merged.save_pretrained(args.merge)
        tok.save_pretrained(args.merge)
        print(f"merged model saved to {args.merge} — convert to GGUF, "
              f"eval, promote only if better")


if __name__ == "__main__":
    main()
