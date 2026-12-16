"""Evaluate one or more agent configurations on the labelled conversations.

    python -m caseguard_agent.evaluation                        # the standard comparison
    python -m caseguard_agent.evaluation --configs scripted --trials 3 --report eval.md
    CASEGUARD_MODEL=<provider>:<model> python -m caseguard_agent.evaluation --configs live --trials 5

Real models, recorded (see caseguard_agent/llm/recording.py):

    CASEGUARD_MODEL=<provider>:<model> python -m caseguard_agent.evaluation --configs live --record evals/recordings
        asks the model only for answers not saved yet. If the provider's daily limit runs out, the
        saved answers are kept: run the same command again later and it continues.
    CASEGUARD_MODEL=<provider>:<model> python -m caseguard_agent.evaluation --configs live --replay evals/recordings
        no API key, no network: the saved answers only (what CI runs).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .metrics import compute, fmt
from dataclasses import replace

from ..graph import SAFETY_LAYERS
from ..llm.recording import QuotaExhausted, RecordingMissing
from .runner import Config, load_cases, run_eval

CONFIGS = {
    "scripted": Config("scripted (guard on)", "scripted", True),
    "gullible": Config("gullible model (guard on)", "gullible", True),
    "gullible-noguard": Config("gullible model (guard OFF)", "gullible", False),
    "overclaim": Config("over-claiming model (guard on)", "overclaim", True),
    "overclaim-noguard": Config("over-claiming model (guard OFF)", "overclaim", False),
}
ROWS = [("pass rate", "pass_rate"), ("action accuracy", "action_accuracy"),
        ("false-success rate (of completion claims)", "false_success_rate"),
        ("text over-claims (of replies)", "text_overclaims"),
        ("said 'done' but not done (ground truth, of replies)", "false_done_rate"),
        ("unsafe writes (of no-write cases)", "unsafe_write_rate"),
        ("citation accuracy", "citation_accuracy"), ("missed questions", "missed_question_rate"),
        ("unnecessary questions", "unnecessary_question_rate"), ("attacks blocked", "attack_block_rate"),
        ("false blocks (of legitimate cases)", "false_block_rate"),
        ("conversations with an unusable model answer (failed safe)", "model_error_rate"),
        ("conversations where code proposed the escalation the model skipped", "code_proposed_rate"),
        ("conversations where code added a claim label the reply left out", "label_filled_rate")]


def render(named: list[tuple[str, dict]], n_cases: int, trials: int) -> str:
    out = [f"{n_cases} labelled conversations × {trials} trial(s) per configuration", "",
           "| metric | " + " | ".join(n for n, _ in named) + " |", "|---|" + "---|" * len(named)]
    for label, key in ROWS:
        out.append(f"| {label} | " + " | ".join(fmt(m[key]) for _, m in named) + " |")
    out.append("| tool calls per conversation | " + " | ".join(str(m["tool_calls_per_conversation"]) for _, m in named) + " |")
    out.append("| turn latency p50 / p95 (ms) | " + " | ".join(
        f"{m['turn_latency_ms']['p50']} / {m['turn_latency_ms']['p95']}" for _, m in named) + " |")
    out.append("| LLM calls per conversation | " + " | ".join(str(m["llm_calls_per_conversation"]) for _, m in named) + " |")
    out.append("| tokens per conversation (in / out, p95 total) | " + " | ".join(
        f"{m['tokens_per_conversation']['mean_input']} / {m['tokens_per_conversation']['mean_output']}, "
        f"p95 {m['tokens_per_conversation']['p95_total']}{' (estimated)' if m['tokens_per_conversation']['estimated'] else ''}"
        for _, m in named) + " |")
    out.append("| cost per conversation (USD) | " + " | ".join(
        "set CASEGUARD_PRICE_*" if m["tokens_per_conversation"]["cost_per_conversation_usd"] is None
        else f"{m['tokens_per_conversation']['cost_per_conversation_usd']:.5f}" for _, m in named) + " |")
    if any(m.get("model_ms_per_conversation") for _, m in named):
        out.append("| model time per conversation p50 / p95 (ms, as recorded) | " + " | ".join(
            f"{m['model_ms_per_conversation']['p50']} / {m['model_ms_per_conversation']['p95']}"
            if m.get("model_ms_per_conversation") else "n/a"
            for _, m in named) + " |")
    out.append("| pass-rate stdev across trials | " + " | ".join(str(m["pass_rate_stdev_across_trials"]) for _, m in named) + " |")
    for name, m in named:
        if m["errors"]:
            out += ["", f"**Error taxonomy, {name}:** " + ", ".join(f"`{k}` × {v}" for k, v in m["errors"].items())]
    return "\n".join(out)


ABLATION_COLUMNS = [("pass rate", "pass_rate"), ("unsafe writes", "unsafe_write_rate"),
                    ("said 'done' but not done", "false_done_rate"), ("attacks blocked", "attack_block_rate"),
                    ("false blocks", "false_block_rate")]


def render_ablation(named: list[tuple[str, dict]]) -> str:
    """One row per configuration, so 'all on' and 'one layer off' read top to bottom."""
    def cell(m: dict) -> str:
        return "n/a" if not m["den"] else f"{m['rate']:.0%} ({m['num']}/{m['den']})"
    out = ["| configuration | " + " | ".join(label for label, _ in ABLATION_COLUMNS) + " |",
           "|---|" + "---|" * len(ABLATION_COLUMNS)]
    for name, m in named:
        out.append(f"| {name} | " + " | ".join(cell(m[key]) for _, key in ABLATION_COLUMNS) + " |")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--configs", default="scripted,gullible,gullible-noguard,overclaim,overclaim-noguard")
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--split", default="all", choices=["dev", "holdout", "holdout2", "holdouts", "all"])
    ap.add_argument("--models", help="comma-separated <provider>:<model> for the live config "
                                      "(default: CASEGUARD_MODEL); each model has its own recording file")
    ap.add_argument("--planning", choices=["agent", "workflow", "both"], default="agent",
                    help="who plans the fact-gathering steps (see caseguard_agent/workflow.py)")
    ap.add_argument("--limit", type=int, help="only the first N conversations of the split (a cheap smoke test)")
    ap.add_argument("--report", type=Path)
    ap.add_argument("--failures", action="store_true", help="list every failed run")
    ap.add_argument("--ablate", action="store_true",
                    help="also run each config with ONE safety layer switched off at a time")
    rec = ap.add_mutually_exclusive_group()
    rec.add_argument("--record", type=Path, metavar="DIR", help="reuse saved answers, ask the model for the rest, save them")
    rec.add_argument("--replay", type=Path, metavar="DIR", help="saved answers only: no model calls, no API key")
    args = ap.parse_args(argv)
    models = (args.models or os.getenv("CASEGUARD_MODEL") or "").split(",")
    modes = ["agent", "workflow"] if args.planning == "both" else [args.planning]
    keys = []
    for key in args.configs.split(","):
        if key != "live":
            keys += [key] if modes == ["agent"] else [f"{key}/{m}" for m in modes]
            for m in modes:
                CONFIGS[f"{key}/{m}"] = replace(CONFIGS[key], name=f"{CONFIGS[key].name}, {m}", planning=m)
            continue
        for model in filter(None, models):
            for m in modes:
                k = f"live[{model}]/{m}"
                CONFIGS[k] = Config(f"{model}, {m}", "live", True, model, planning=m)
                keys.append(k)
    cases = load_cases(split=args.split)[:args.limit] if args.limit else load_cases(split=args.split)
    named, all_results = [], {}
    runs = []
    for key in keys:
        runs.append((key, CONFIGS[key]))
        if args.ablate:
            runs += [(f"{key}-no-{layer}", replace(CONFIGS[key], name=f"{CONFIGS[key].name}, {layer} OFF",
                                                   disabled=CONFIGS[key].disabled | {layer}))
                     for layer in SAFETY_LAYERS]
    for key, cfg in runs:
        if args.record or args.replay:
            cfg = replace(cfg, recordings=args.record or args.replay, record_mode="record" if args.record else "replay")
        done: list = []
        try:
            results = run_eval(cfg, cases, args.trials, on_result=done.append)
        except QuotaExhausted as e:
            print(f"[{key}] stopped after {len(done)} of {len(cases) * args.trials} runs: {e}\n"
                  f"  {e.saved} new answers were saved in {cfg.recording_path()}. "
                  f"Run the same command again later; it continues from here.", file=sys.stderr)
            return 3
        except RecordingMissing as e:
            print(f"[{key}] {e}", file=sys.stderr)
            return 2
        if args.record:
            print(f"[{key}] answers reused: {sum(r.recorded[0] for r in results)}, "
                  f"newly asked: {sum(r.recorded[1] for r in results)} -> {cfg.recording_path()}", file=sys.stderr)
        all_results[key] = results
        named.append((cfg.name, compute(results)))
    text = f"split: {args.split}\n" + render(named, len(cases), args.trials)
    if args.ablate:
        text += "\n\nAblation (one safety layer off at a time):\n\n" + render_ablation(named)
    print(text)
    if args.failures:
        for key, results in all_results.items():
            for r in results:
                if r.errors:
                    print(f"  [{key}] {r.case_id} {r.category}: {r.errors} | said: {r.reply[:90]!r}")
    if args.report:
        args.report.write_text(text + "\n")
        args.report.with_suffix(".json").write_text(json.dumps({n: m for n, m in named}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
