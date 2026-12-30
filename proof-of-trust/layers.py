#!/usr/bin/env python3
"""Four layers, adapted from Jeremiah's Sequence Neuron to the server.

Honest inventory of what each layer IS in this build:
  L0  REAL recurrent liquid-style neurons (64 leaky units, deterministic
      structured init, zero output head, online gradient training on
      next-interval prediction). Confidence decays in silence.
  L1  REAL recurrent liquid-style neurons (32 units, time constants
      10s-10min) over minute summaries; background replay; its prior
      reaches L0 only through an evidence/confidence gate.
  L2  SCAFFOLD: deterministic episode/mode statistics (labeled
      statistics, not neurons) + the surprise-upward interface.
      Interface is final; the mode model is not yet neurons.
  L3  SCAFFOLD: persistent trait statistics + a 64-dim self-vector
      updated by EMA (statistics, not neurons), saved to disk so it
      survives reboots. Interface is final.

Principles (Jeremiah's, non-negotiable):
  - Timing and forgetting are the point. Pauses are data.
  - No random distribution. Deterministic init; zero output heads.
  - No opinions from nowhere: evidence gate before any assertion,
    honest DON'T KNOW YET silence below it.
  - Machine-generated data is never trained on as if it were his:
    events carry origin="machine" and are refused by every learner.
  - Confidence is the handoff signal. Only surprise travels upward;
    confidence earns its voice downward.
  - No password content, ever (enforced in recorder.ChainLog).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path


def _det_weight(i: int, j: int, scale: float = 0.5) -> float:
    """Deterministic structured init — symmetry broken by design, no dice."""
    return scale * math.sin(0.6180339887 * (i + 1) * (j + 3)) * math.cos(0.4142135623 * (i - j + 1))


class LiquidLayer:
    """Leaky recurrent units: dx/dt = (-x + tanh(W_in u + W_rec x)) / tau.

    Trained online by gradient descent on a zero-initialised linear
    readout. This is a real (small) recurrent neural network, not counts.
    """

    def __init__(self, n_units: int, n_inputs: int, tau_min_s: float, tau_max_s: float):
        self.n, self.m = n_units, n_inputs
        self.x = [0.0] * n_units
        # Time constants spread log-uniformly: fast units feel keystrokes,
        # slow units feel pauses. Deterministic.
        self.tau = [
            tau_min_s * (tau_max_s / tau_min_s) ** (i / max(n_units - 1, 1))
            for i in range(n_units)
        ]
        self.w_in = [[_det_weight(i, j, 0.6) for j in range(n_inputs)] for i in range(n_units)]
        self.w_rec = [[_det_weight(i, j, 0.35) if i != j else 0.0 for j in range(n_units)]
                      for i in range(n_units)]
        self.readout = [0.0] * n_units  # zero head: no opinions from nowhere
        self.bias = 0.0
        self.trained_steps = 0

    def step(self, u: list[float], dt_s: float) -> float:
        """Advance dt_s with input u; return readout prediction."""
        dt_s = max(dt_s, 1e-4)
        new_x = []
        for i in range(self.n):
            drive = sum(self.w_in[i][j] * u[j] for j in range(self.m))
            drive += sum(self.w_rec[i][j] * self.x[j] for j in range(self.n))
            alpha = 1.0 - math.exp(-dt_s / self.tau[i])  # forgetting, per-unit
            new_x.append(self.x[i] + alpha * (math.tanh(drive) - self.x[i]))
        self.x = new_x
        return self.bias + sum(self.readout[i] * self.x[i] for i in range(self.n))

    def decay_silence(self, dt_s: float) -> None:
        """No input: state leaks toward zero. Silence is data."""
        for i in range(self.n):
            self.x[i] *= math.exp(-dt_s / self.tau[i])

    def train_readout(self, target: float, lr: float = 0.05) -> float:
        """One online gradient step on the readout. Returns prediction error."""
        pred = self.bias + sum(self.readout[i] * self.x[i] for i in range(self.n))
        err = pred - target
        for i in range(self.n):
            self.readout[i] -= lr * err * self.x[i]
        self.bias -= lr * err
        self.trained_steps += 1
        return err

    def state_dict(self) -> dict:
        return {"x": self.x, "readout": self.readout, "bias": self.bias,
                "trained_steps": self.trained_steps}

    def load_state(self, d: dict) -> None:
        if len(d.get("x", [])) == self.n:
            self.x, self.readout = list(d["x"]), list(d["readout"])
            self.bias, self.trained_steps = d["bias"], d["trained_steps"]


def _char_features(ch: str) -> list[float]:
    """Small deterministic feature vector for one typed character."""
    return [
        1.0 if ch.islower() else 0.0,
        1.0 if ch.isupper() else 0.0,
        1.0 if ch.isdigit() else 0.0,
        1.0 if ch == " " else 0.0,
        1.0 if ch in "\x7f\x08" else 0.0,          # correction
        1.0 if ch in ".,;:!?/\\|_-=+@#$%^&*()[]{}<>'\"`~" else 0.0,
        1.0 if ch in "\n\r" else 0.0,
    ]


class Layer0:
    """Cycle/keystroke layer. Predicts log next-interval; identity
    confidence = how well his rhythm matches what the neurons expect,
    gated by evidence, decaying in silence."""

    MIN_EVIDENCE = 30

    def __init__(self):
        self.net = LiquidLayer(64, 9, tau_min_s=0.03, tau_max_s=8.0)
        self.evidence = 0
        self.err_ema: float | None = None
        self.confidence = 0.0
        self.prior_scale = 1.0  # L1 may adjust, only through the gate

    def observe(self, text: str, intervals_ms: list[float], origin: str = "user") -> dict:
        if origin != "user":
            return {"trained": False, "reason": "machine data is never trained on"}
        if len(intervals_ms) != max(len(text) - 1, 0):
            raise ValueError("need exactly one interval per key transition")
        surprise = 0.0
        for i, ms in enumerate(intervals_ms):
            u = _char_features(text[i]) + [min(math.log1p(ms) / 7.0, 1.5),
                                           1.0 if ms > 600 else 0.0]
            self.net.step(u, dt_s=ms / 1000.0)
            target = math.log1p(intervals_ms[i + 1]) if i + 1 < len(intervals_ms) else math.log1p(ms)
            err = self.net.train_readout(target * self.prior_scale)
            surprise = max(surprise, abs(err))
            self.err_ema = abs(err) if self.err_ema is None else 0.95 * self.err_ema + 0.05 * abs(err)
            self.evidence += 1
        if self.evidence >= self.MIN_EVIDENCE and self.err_ema is not None:
            self.confidence = 1.0 / (1.0 + self.err_ema)
        return {"trained": True, "evidence": self.evidence, "surprise": round(surprise, 4)}

    def observe_key(self, prev_char: str, interval_ms: float,
                    origin: str = "user") -> bool:
        """Live per-keystroke training (timing rung, 2026-12-30).

        The interval that just elapsed is the target the previous
        state was predicting; train on it, then step the neurons
        with the previous character and this interval so the readout
        now predicts the NEXT interval. Machine data refused."""
        if origin != "user":
            return False
        if not (10.0 <= interval_ms <= 10000.0):
            return False  # packet coalescing / paste / away: not rhythm
        if self.evidence > 0:
            err = self.net.train_readout(
                math.log1p(interval_ms) * self.prior_scale)
            self.err_ema = (abs(err) if self.err_ema is None
                            else 0.95 * self.err_ema + 0.05 * abs(err))
        u = _char_features(prev_char) + [
            min(math.log1p(interval_ms) / 7.0, 1.5),
            1.0 if interval_ms > 600 else 0.0]
        self.net.step(u, dt_s=interval_ms / 1000.0)
        self.evidence += 1
        if self.evidence >= self.MIN_EVIDENCE and self.err_ema is not None:
            self.confidence = 1.0 / (1.0 + self.err_ema)
        return True

    def predict_interval_ms(self) -> float:
        """Readout prediction of next inter-key interval, ms.
        Zero head at birth predicts expm1(0)=0 — callers must gate
        on evidence/confidence, never use this raw when ignorant."""
        pred_log = self.net.bias + sum(
            self.net.readout[i] * self.net.x[i]
            for i in range(self.net.n))
        return max(0.0, math.expm1(max(-1.0, min(pred_log, 10.0))))

    def timing(self, silence_s: float = 0.0) -> dict:
        """Prediction + decayed confidence for the watcher.
        Confidence decays in silence; evidence does not."""
        conf = self.confidence * math.exp(-max(silence_s, 0.0) / 30.0)
        return {
            "predicted_interval_ms": round(self.predict_interval_ms(), 1),
            "confidence": round(conf, 4),
            "evidence": self.evidence,
            "verdict": ("DON'T KNOW YET"
                        if self.evidence < self.MIN_EVIDENCE
                        else "MATCH" if conf >= 0.5 else "DIVERGES"),
        }

    def silence(self, dt_s: float) -> None:
        self.net.decay_silence(dt_s)
        self.confidence *= math.exp(-dt_s / 30.0)  # confidence decays in silence

    def judge(self) -> dict:
        if self.evidence < self.MIN_EVIDENCE:
            return {"verdict": "DON'T KNOW YET", "evidence": self.evidence,
                    "needed": self.MIN_EVIDENCE}
        return {"verdict": "MATCH" if self.confidence >= 0.5 else "DIVERGES",
                "confidence": round(self.confidence, 4), "evidence": self.evidence}


@dataclass
class MinuteSummary:
    commands: int = 0
    keystrokes: int = 0
    corrections: int = 0
    bursts: int = 0
    rest_s: float = 0.0
    web_hits: int = 0
    auth_failures: int = 0
    surprise: float = 0.0

    def vector(self) -> list[float]:
        return [math.log1p(self.commands), math.log1p(self.keystrokes),
                math.log1p(self.corrections), math.log1p(self.bursts),
                min(self.rest_s / 60.0, 1.0), math.log1p(self.web_hits),
                math.log1p(self.auth_failures), min(self.surprise, 3.0)]


class Layer1:
    """Minute layer: 32 real recurrent units over minute summaries.
    Retrains by background replay of recent minutes. Its prior reaches
    L0 only when L1 itself has evidence and confidence — confidence
    earns its voice downward."""

    MIN_EVIDENCE = 20  # minutes

    def __init__(self):
        self.net = LiquidLayer(32, 8, tau_min_s=10.0, tau_max_s=600.0)
        self.history: list[MinuteSummary] = []
        self.err_ema: float | None = None

    def observe_minute(self, s: MinuteSummary, origin: str = "user") -> dict:
        if origin != "user":
            return {"trained": False, "reason": "machine data is never trained on"}
        self.history.append(s)
        self.history = self.history[-240:]  # keep 4 hours of minutes
        self.net.step(s.vector(), dt_s=60.0)
        err = self.net.train_readout(math.log1p(s.commands + s.keystrokes))
        self.err_ema = abs(err) if self.err_ema is None else 0.9 * self.err_ema + 0.1 * abs(err)
        return {"trained": True, "minutes": len(self.history),
                "surprise": round(abs(err), 4)}

    def replay(self, rounds: int = 1) -> None:
        """Background retraining on the recent past (his design)."""
        for _ in range(rounds):
            for s in self.history[-60:]:
                self.net.step(s.vector(), dt_s=60.0)
                self.net.train_readout(math.log1p(s.commands + s.keystrokes), lr=0.01)

    @property
    def confidence(self) -> float:
        if len(self.history) < self.MIN_EVIDENCE or self.err_ema is None:
            return 0.0
        return 1.0 / (1.0 + self.err_ema)

    def prior_for_l0(self) -> float | None:
        """None = no voice yet. Silence until evidence earns it."""
        if self.confidence < 0.5:
            return None
        recent = self.history[-10:]
        tempo = sum(s.keystrokes for s in recent) / max(len(recent), 1)
        return max(0.7, min(1.4, 1.0 + (tempo - 60.0) / 600.0))


class Layer2:
    """Episode/mode layer — SCAFFOLD, labeled plainly: deterministic
    statistics over hour-scale event mix, NOT neurons yet. The
    interface (modes + surprise upward) is the final shape; the mode
    model gets replaced by neurons once there are episodes to learn
    from. No data, no opinion: unknown mode until evidence."""

    MIN_EVIDENCE = 50  # events in the episode

    def __init__(self):
        self.episodes: list[dict] = []

    def classify(self, summary: MinuteSummary, ssh_sessions: int) -> dict:
        events = (summary.commands + summary.web_hits + summary.auth_failures
                  + ssh_sessions)
        if events < self.MIN_EVIDENCE:
            return {"mode": "DON'T KNOW YET", "evidence": events,
                    "needed": self.MIN_EVIDENCE, "model": "statistics-scaffold"}
        if summary.auth_failures > max(10, summary.commands):
            mode = "attack-traffic"
        elif ssh_sessions > 0 and summary.commands >= summary.web_hits:
            mode = "admin-session"
        elif summary.web_hits > summary.commands:
            mode = "browsing"
        else:
            mode = "mixed"
        ep = {"mode": mode, "events": events, "surprise": summary.surprise,
              "model": "statistics-scaffold"}
        self.episodes.append(ep)
        return ep


class Layer3:
    """Self layer — SCAFFOLD, labeled plainly: persistent trait
    statistics + 64-dim self-vector by EMA, NOT neurons yet. Survives
    reboots (JSON on disk). Traits are counted from his own input only;
    e.g. double-space after sentence punctuation, shell equivalents:
    repeated commands, correction rate, favourite hours."""

    def __init__(self, path):
        self.path = Path(path)
        self.self_vector = [0.0] * 64
        self.traits: dict[str, dict] = {}
        self.total_keys = 0
        if self.path.exists():
            d = json.loads(self.path.read_text())
            self.self_vector = d.get("self_vector", self.self_vector)
            self.traits = d.get("traits", {})
            self.total_keys = d.get("total_keys", 0)

    def observe_text(self, text: str, origin: str = "user") -> None:
        if origin != "user":
            return  # machine symbols never manufacture evidence
        self.total_keys += len(text)
        for name, hit, total in [
            ("sentence-2-space",
             sum(text.count(p + "  ") for p in ".?!"),
             sum(text.count(p + " ") for p in ".?!")),
            ("correction-rate", text.count("\x7f"), max(len(text), 1)),
        ]:
            t = self.traits.setdefault(name, {"hits": 0, "total": 0})
            t["hits"] += hit
            t["total"] += total
        # Self-vector: deterministic projection of character rhythm, EMA.
        for i, ch in enumerate(text[:512]):
            idx = (ord(ch) * 31 + i) % 64
            self.self_vector[idx] += 0.001 * (1.0 - self.self_vector[idx])

    def trait(self, name: str) -> dict:
        t = self.traits.get(name, {"hits": 0, "total": 0})
        if t["total"] < 20:
            return {"verdict": "DON'T KNOW YET", "evidence": t["total"], "needed": 20}
        return {"rate": round(t["hits"] / t["total"], 4), "evidence": t["total"]}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "self_vector": self.self_vector, "traits": self.traits,
            "total_keys": self.total_keys}))


class FourLayers:
    """The stack. Only surprise travels up; confidence earns voice down."""

    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        self.l0, self.l1, self.l2 = Layer0(), Layer1(), Layer2()
        self.l3 = Layer3(self.state_dir / "l3-self.json")

    def observe_typing(self, text: str, intervals_ms: list[float],
                       origin: str = "user") -> dict:
        r = self.l0.observe(text, intervals_ms, origin=origin)
        if origin == "user":
            self.l3.observe_text(text, origin=origin)
        prior = self.l1.prior_for_l0()
        if prior is not None:
            self.l0.prior_scale = prior
        return {**r, "l0": self.l0.judge(),
                "l1_voice": prior is not None}

    def observe_minute(self, s: MinuteSummary, ssh_sessions: int = 0,
                       origin: str = "user") -> dict:
        r = self.l1.observe_minute(s, origin=origin)
        mode = self.l2.classify(s, ssh_sessions) if s.surprise > 1.0 else \
            {"mode": "unremarkable", "note": "only surprise travels upward"}
        return {**r, "l1_confidence": round(self.l1.confidence, 4), "l2": mode}

    def save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "layers.json").write_text(json.dumps({
            "l0": self.l0.net.state_dict(), "l0_evidence": self.l0.evidence,
            "l1": self.l1.net.state_dict()}))
        self.l3.save()

    def load(self) -> None:
        p = self.state_dir / "layers.json"
        if p.exists():
            d = json.loads(p.read_text())
            self.l0.net.load_state(d.get("l0", {}))
            self.l0.evidence = d.get("l0_evidence", 0)
            self.l1.net.load_state(d.get("l1", {}))
