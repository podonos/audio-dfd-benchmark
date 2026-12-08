"""
Score submitted predictions against the private gold labels, on all three tracks.

  track   dataset             prediction file                  summary
  studio  dataset/            predictions_<model>.csv          benchmark_summary.csv
  nb8k    dataset_8k_nb/      predictions_<model>_8k_nb.csv    benchmark_summary_8k_nb.csv
  wb16k   dataset_16k_wb/     predictions_<model>_16k_wb.csv   benchmark_summary_16k_wb.csv

Metrics: Accuracy, F1, FPR, FNR, latency, real-time factor and rejection ratio, plus a
per-format (studio) or per-codec (telephony) breakdown printed to the console.

  python scripts/compute_metrics.py                    # every track, results/ -> results/
  python scripts/compute_metrics.py --track nb8k       # one track
  # Read-only scoring of files kept elsewhere (e.g. a scratch dir), registry overridden:
  python scripts/compute_metrics.py --track wb16k --results-dir DIR --out-dir DIR --models a,b
"""
import argparse
import csv
import os
import statistics
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
DFD = os.path.join(HERE, "..")
LABELS_CSV = os.path.join(DFD, "dataset", "labels_speech.csv")
RESULTS_DIR = os.path.join(DFD, "results")

TRACKS = {
    "studio": dict(title="Studio", suffix="", summary="benchmark_summary.csv", group_by="format"),
    "nb8k": dict(title="Narrowband telephony, 8 kHz", suffix="_8k_nb", summary="benchmark_summary_8k_nb.csv",
                 gt=os.path.join(DFD, "dataset_8k_nb", "labels.csv"), group_by="codec"),
    "wb16k": dict(title="Wideband telephony, 16 kHz", suffix="_16k_wb", summary="benchmark_summary_16k_wb.csv",
                  gt=os.path.join(DFD, "dataset_16k_wb", "labels.csv"), group_by="codec"),
}

STUDIO_MODELS = [
    # Open-source baselines (legacy, ASVspoof 2019 LA era)
    "aasist", "rawnet2", "lcnn", "wav2vec2",
    # Open-source baselines (modern, 2024+ training)
    "aasist_asvspoof5", "ast_asvspoof5", "ast_voxcelebspoof",
    "wav2vec2_garystafford", "melodymachine_v2",
    # Commercial APIs and commercially licensed systems
    "neuraldefend_arcas_290m", "neuraldefend_arcas_90m", "fennura_nov", "whispeak_v81",
    "deetech", "shama_ai", "resemble_detect_world", "pella_research_v3", "hiya", "raid_ai",
    "aurigin_v2", "resemble", "spiron_synvoi", "momenta", "spellbreaker_v1", "karna_verify",
    "pindrop", "detectifai", "nii_synthetiq", "corsound", "hive", "reality_defender",
    # Open weights, submitted by its authors
    "nii_antideepfake",
]
ALL_MODELS = STUDIO_MODELS  # older name for the studio registry

# Telephony registries, one per track: a key here is scored when its
# predictions_<key>_8k_nb.csv / predictions_<key>_16k_wb.csv is in results/.
NB8K_MODELS = ["neuraldefend_arcas_90m", "fennura_nov", "whispeak_v81", "spellbreaker_v1"]
WB16K_MODELS = ["neuraldefend_arcas_90m", "fennura_nov", "whispeak_v81", "karna_verify", "spellbreaker_v1",
                "saras_integrity"]

MODELS = {"studio": STUDIO_MODELS, "nb8k": NB8K_MODELS, "wb16k": WB16K_MODELS}

VALID_LABELS = {"real", "fake", "NOT_APPLICABLE", "error"}
SUMMARY_FIELDS = ["model", "n", "rejection_ratio", "accuracy", "f1", "fpr", "fnr", "avg_latency_ms", "avg_rtf"]


def load_gold_labels(track="studio"):
    """filename -> {"label", "group"}; group is the container format (studio) or the codec (telephony)."""
    gold = {}
    if track == "studio":
        if not os.path.exists(LABELS_CSV):
            raise FileNotFoundError(
                f"Gold-standard labels not found at {LABELS_CSV}.\n"
                "The benchmark gold labels are private. "
                "Submit your predictions.csv to the leaderboard host for scoring.")
        with open(LABELS_CSV) as f:
            for row in csv.DictReader(f):
                gold[row["filename"]] = {"label": row["label"], "group": row["format"].lower()}
        return gold

    cfg = TRACKS[track]
    if not os.path.exists(cfg["gt"]):
        raise FileNotFoundError(
            f"Gold-standard labels for the {track} track not found at {cfg['gt']}.\n"
            "The benchmark gold labels are private. "
            "Submit your predictions.csv to the leaderboard host for scoring.")
    # The per-file codec assignment is private; without it the breakdown is one group.
    codec = {}
    if cfg.get("manifest") and os.path.exists(cfg["manifest"]):
        with open(cfg["manifest"]) as f:
            codec = {row["filename"]: row["codec"] for row in csv.DictReader(f)}
    with open(cfg["gt"]) as f:
        for row in csv.DictReader(f):
            gold[row["filename"]] = {"label": row["label"], "group": codec.get(row["filename"], "all")}
    return gold


def prediction_path(model_name, track="studio", results_dir=RESULTS_DIR):
    return os.path.join(results_dir, f"predictions_{model_name}{TRACKS[track]['suffix']}.csv")


def load_predictions(model_name, track="studio", results_dir=RESULTS_DIR):
    path = prediction_path(model_name, track, results_dir)
    if not os.path.exists(path):
        return None
    preds = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            latency = row.get("latency_ms", "")
            duration = row.get("audio_duration_sec", "")
            preds[row["filename"]] = {
                "label": row["label"],
                "latency_ms": float(latency) if latency else None,
                "audio_duration_sec": float(duration) if duration else None,
            }
    bad = sorted({p["label"] for p in preds.values()} - VALID_LABELS)
    if bad:
        # An unknown label would silently drop out of every count and shrink N.
        raise ValueError(f"{path}: labels must be real, fake, NOT_APPLICABLE or error; found {bad}")
    return preds


def check_submission(gold, preds, track):
    """(errors, warnings) for one prediction file.

    Errors mean the file would mis-score and is not scored without --force: rows missing,
    filenames from another track, or durations showing it was run on another track's folder.
    A system that declines a file must still list it, as NOT_APPLICABLE or error.
    """
    errors, warnings = [], []
    missing = len(set(gold) - set(preds))
    extra = len(set(preds) - set(gold))
    if missing:
        errors.append(f"{missing} of {len(gold)} files have no row")
    if extra:
        errors.append(f"{extra} filenames are not in the {track} track")
    path, key = TRACKS[track].get("durations") or (None, None)
    if path and os.path.exists(path):
        with open(path) as f:
            ref = {row[key]: float(row["duration_sec"]) for row in csv.DictReader(f)}
        diffs = [abs(p["audio_duration_sec"] - ref[k]) for k, p in preds.items()
                 if k in ref and p["audio_duration_sec"] is not None]
        # The three tracks are shuffled independently, so a file run on the wrong
        # track has durations that do not line up with this track's clips.
        if len(diffs) >= 100 and statistics.median(diffs) > 0.05:
            errors.append(f"audio_duration_sec does not match the {track} track (median gap "
                          f"{statistics.median(diffs):.2f} s): was it run on another track's folder?")
        elif len(diffs) < 100 and track != "studio":
            # Both telephony tracks use 0.wav ... 4523.wav, so durations are the only
            # way to tell a narrowband file from a wideband one.
            warnings.append("too few audio_duration_sec values to confirm which telephony track this file was run on")
    if sum(1 for p in preds.values() if p["latency_ms"] is None):
        warnings.append("some rows have no latency_ms")
    return errors, warnings


def compute_metrics(gold, preds, subset_files=None):
    tp = fp = tn = fn = 0
    latencies = []
    rtfs = []
    files = subset_files if subset_files else gold.keys()

    n_skipped = 0
    n_not_applicable = 0
    n_error = 0
    n_missing = 0
    for fname in files:
        true_label = gold[fname]["label"]
        pred_data = preds.get(fname)
        if not pred_data:
            n_missing += 1
            n_skipped += 1
            continue
        if pred_data["label"] == "NOT_APPLICABLE":
            n_not_applicable += 1
            n_skipped += 1
            continue
        if pred_data["label"] == "error":
            n_error += 1
            n_skipped += 1
            continue
        pred_label = pred_data["label"]

        if true_label == "fake" and pred_label == "fake":
            tp += 1
        elif true_label == "real" and pred_label == "fake":
            fp += 1
        elif true_label == "real" and pred_label == "real":
            tn += 1
        elif true_label == "fake" and pred_label == "real":
            fn += 1

        if pred_data["latency_ms"] is not None:
            latencies.append(pred_data["latency_ms"])
        if pred_data["latency_ms"] is not None and pred_data["audio_duration_sec"] and pred_data["audio_duration_sec"] > 0:
            rtf = (pred_data["latency_ms"] / 1000.0) / pred_data["audio_duration_sec"]
            rtfs.append(rtf)

    total = tp + fp + tn + fn
    if total == 0:
        return None

    accuracy = (tp + tn) / total
    precision = tp / (tp + fp) if (tp + fp) else 0
    recall = tp / (tp + fn) if (tp + fn) else 0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0
    fpr = fp / (fp + tn) if (fp + tn) else 0
    fnr = fn / (fn + tp) if (fn + tp) else 0
    avg_latency = sum(latencies) / len(latencies) if latencies else None
    avg_rtf = sum(rtfs) / len(rtfs) if rtfs else None

    # Rejection ratio = (NOT_APPLICABLE + error) / attempted
    # Attempted = files the API was actually called on (excludes missing/not-yet-run).
    n_attempted = total + n_not_applicable + n_error
    n_rejected = n_not_applicable + n_error
    rejection_ratio = n_rejected / n_attempted if n_attempted > 0 else 0
    return {
        "total": total,
        "tp": tp, "fp": fp, "tn": tn, "fn": fn,
        "accuracy": accuracy,
        "f1": f1,
        "precision": precision,
        "recall": recall,
        "fpr": fpr,
        "fnr": fnr,
        "avg_latency_ms": avg_latency,
        "avg_rtf": avg_rtf,
        "n_errors": n_error,
        "n_not_applicable": n_not_applicable,
        "n_missing": n_missing,
        "n_skipped": n_skipped,
        "n_attempted": n_attempted,
        "rejection_ratio": rejection_ratio,
    }


def print_model(model_name, m, gold, preds, group_by, warnings):
    print(f"{'='*70}")
    print(f"  {model_name.upper()}")
    print(f"{'='*70}")
    for w in warnings:
        print(f"  WARNING: {w}")
    print(f"  Accuracy:          {m['accuracy']*100:6.2f}%")
    print(f"  F1 Score:          {m['f1']:.4f}")
    print(f"  Precision:         {m['precision']:.4f}")
    print(f"  Recall:            {m['recall']:.4f}")
    print(f"  FPR:               {m['fpr']*100:.2f}%")
    print(f"  FNR:               {m['fnr']*100:.2f}%")
    print(f"  Avg Latency:       " + (f"{m['avg_latency_ms']:.1f} ms/file" if m["avg_latency_ms"] is not None else "N/A"))
    print(f"  Real-time Factor:  " + (f"{m['avg_rtf']:.4f}" if m["avg_rtf"] is not None else "N/A"))
    print(f"  Files processed:   {m['total']} (errors: {m['n_errors']}, not applicable: {m['n_not_applicable']})")
    print()

    groups = defaultdict(list)
    for fname, info in gold.items():
        groups[info["group"]].append(fname)
    head = "Format" if group_by == "format" else "Codec"
    print(f"  {head:<12} {'Acc%':>6} {'F1':>6} {'FPR%':>6} {'FNR%':>6} {'Lat(ms)':>8} {'RTF':>7} {'N':>5}")
    print(f"  {'-'*59}")
    for g in sorted(groups):
        fm = compute_metrics(gold, preds, groups[g])
        if fm is None:
            continue
        lat_str = f"{fm['avg_latency_ms']:.1f}" if fm["avg_latency_ms"] else "N/A"
        rtf_str = f"{fm['avg_rtf']:.4f}" if fm["avg_rtf"] else "N/A"
        label = f".{g}" if group_by == "format" else g
        print(f"  {label:<12} {fm['accuracy']*100:5.1f}% {fm['f1']:.4f} {fm['fpr']*100:5.1f}% {fm['fnr']*100:5.1f}% "
              f"{lat_str:>8} {rtf_str:>7} {fm['total']:>5}")
    print()


def score_track(track, models, results_dir, out_dir, force=False):
    cfg = TRACKS[track]
    gold = load_gold_labels(track)
    print(f"\n{'#'*70}\n  TRACK: {cfg['title']} ({track}), {len(gold)} files\n{'#'*70}\n")

    summary_rows, skipped = [], []
    for model_name in models:
        preds = load_predictions(model_name, track, results_dir)
        if preds is None:
            continue
        errors, warnings = check_submission(gold, preds, track)
        if errors and not force:
            msg = f"  SKIPPED {model_name} ({track}): " + "; ".join(errors) + " (rerun with --force to score anyway)"
            print(msg + "\n")
            print(msg, file=sys.stderr)
            skipped.append(model_name)
            continue
        warnings = [f"FORCED: {e}" for e in errors] + warnings
        m = compute_metrics(gold, preds)
        if m is None:
            print(f"  SKIPPED {model_name} ({track}): no filename matches the track", file=sys.stderr)
            skipped.append(model_name)
            continue
        print_model(model_name, m, gold, preds, cfg["group_by"], warnings)
        summary_rows.append({
            "model": model_name,
            "n": m["total"],
            "rejection_ratio": m["rejection_ratio"],
            "accuracy": m["accuracy"],
            "f1": m["f1"],
            "fpr": m["fpr"],
            "fnr": m["fnr"],
            "avg_latency_ms": m["avg_latency_ms"],
            "avg_rtf": m["avg_rtf"],
        })

    # Stable sort: ties keep registry order.
    summary_rows.sort(key=lambda x: x["accuracy"], reverse=True)
    if summary_rows:
        print(f"\n{'='*70}")
        print(f"  LEADERBOARD: {cfg['title']} (sorted by accuracy)")
        print(f"{'='*70}")
        print(f"  {'#':<3} {'Model':<24} {'N':>6} {'Rej%':>6} {'Acc%':>7} {'F1':>7} {'FPR%':>7} {'FNR%':>7} {'Lat(ms)':>9} {'RTF':>7}")
        print(f"  {'-'*86}")
        for i, row in enumerate(summary_rows, 1):
            lat_str = f"{row['avg_latency_ms']:.0f}" if row["avg_latency_ms"] else "N/A"
            rtf_str = f"{row['avg_rtf']:.4f}" if row["avg_rtf"] else "N/A"
            print(f"  {i:<3} {row['model']:<24} {row['n']:>6} {row['rejection_ratio']*100:5.1f}% {row['accuracy']*100:6.2f}% "
                  f"{row['f1']:.4f} {row['fpr']*100:5.1f}% {row['fnr']*100:5.1f}% {lat_str:>9} {rtf_str:>7}")

    os.makedirs(out_dir, exist_ok=True)
    summary_path = os.path.join(out_dir, cfg["summary"])
    with open(summary_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        writer.writerows(summary_rows)
    print(f"\nSummary saved to {summary_path}")
    return skipped


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--track", choices=[*TRACKS, "all"], default="all")
    ap.add_argument("--results-dir", default=RESULTS_DIR, help="where the predictions_*.csv files are")
    ap.add_argument("--out-dir", default=None, help="where to write the summary CSVs (default: --results-dir)")
    ap.add_argument("--models", default=None, help="comma-separated keys, overriding the registry")
    ap.add_argument("--force", action="store_true",
                    help="score files that fail the submission checks (missing rows, wrong track)")
    args = ap.parse_args()
    if args.models and not args.out_dir:
        # A --models run would otherwise overwrite the canonical summary with a partial one.
        ap.error("--models needs --out-dir")
    out_dir = args.out_dir or args.results_dir
    skipped = []
    for track in (TRACKS if args.track == "all" else [args.track]):
        models = args.models.split(",") if args.models else MODELS[track]
        skipped += score_track(track, models, args.results_dir, out_dir, force=args.force)
    if skipped:
        sys.exit(f"{len(skipped)} prediction file(s) were not scored; see SKIPPED above")


if __name__ == "__main__":
    main()
