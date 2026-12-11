"""Measure consultation speech timing in PriMock57 and compare text-to-time models.

PriMock57 (CC BY 4.0) has 57 mock primary-care consultations. Each has one Praat
TextGrid per speaker, with an interval per utterance: start time, end time and text.
Fetch the transcripts only; the audio is not needed:

    GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 --filter=blob:none --sparse \
        https://github.com/savkov/primock57.git primock57
    git -C primock57 sparse-checkout set transcripts

Then, from the repository root:

    uv run python -m twinhospital.tools.primock57_timing primock57/transcripts --output primock57_timing.json

The output has speaking rates and turn lengths, and a leave-one-out comparison of
models that predict a consultation's duration from its transcript alone.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import statistics
from pathlib import Path
from typing import cast

INTERVAL = re.compile(r'intervals \[\d+\]:\s*xmin = ([\d.eE+-]+)\s*xmax = ([\d.eE+-]+)\s*text = "((?:[^"]|"")*)"', re.S)
TAG = re.compile(r"</?[A-Za-z]+/?>")
WORD = re.compile(r"[A-Za-z0-9]+(?:['\-][A-Za-z0-9]+)*")
FILLERS = frozenset(
    {"um", "umm", "uh", "uhh", "er", "erm", "hmm", "hm", "mm", "mmm", "mhm", "ah", "ahh", "eh", "uh-huh"}
)
ROLES = ("doctor", "patient")
# emergency-v1 charges 30 seconds per patient answer (clinical.DEFAULT_TIMING['patient_answer']).
DEFAULT_SECONDS_PER_PATIENT_TURN = 30.0


def count_words(text):
    """Return (all words, content words). Content words exclude fillers; tags are never words."""
    tokens = WORD.findall(TAG.sub(" ", text))
    return len(tokens), sum(1 for token in tokens if token.lower() not in FILLERS)


def read_tier(path, role):
    raw = Path(path).read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    utterances = []
    for start, end, body in INTERVAL.findall(text):
        body = body.replace('""', '"').strip()
        if not body:
            continue
        words, content = count_words(body)
        utterances.append(
            {
                "role": role,
                "start": float(start),
                "end": float(end),
                "words": words,
                "content_words": content,
                "unintelligible": "<UNIN/>" in body,
            }
        )
    return utterances


def merge_turns(utterances):
    """Join consecutive utterances of one speaker, ordered by start time, into turns."""
    turns = []
    for row in sorted(utterances, key=lambda r: (r["start"], r["end"])):
        if turns and turns[-1]["role"] == row["role"]:
            turn = turns[-1]
            turn["end"] = max(turn["end"], row["end"])
            turn["words"] += row["words"]
            turn["content_words"] += row["content_words"]
        else:
            turns.append(dict(row))
    return turns


def consultation(folder, name):
    utterances = [row for role in ROLES for row in read_tier(Path(folder) / f"{name}_{role}.TextGrid", role)]
    if not utterances:
        raise ValueError(f"{name} has no transcribed utterances")
    turns = merge_turns(utterances)
    start = min(row["start"] for row in utterances)
    end = max(row["end"] for row in utterances)
    record = {
        "consultation": name,
        "seconds": end - start,
        "content_words": sum(row["content_words"] for row in utterances),
        "turns": len(turns),
        "gaps": [b["start"] - a["end"] for a, b in zip(turns, turns[1:])],  # noqa: B905
    }
    for role in ROLES:
        mine = [row for row in utterances if row["role"] == role]
        clear = [row for row in mine if not row["unintelligible"]]
        record[role] = {
            "utterances": len(mine),
            "turns": sum(1 for turn in turns if turn["role"] == role),
            "words": sum(row["words"] for row in clear),
            "content_words": sum(row["content_words"] for row in mine),
            "clear_content_words": sum(row["content_words"] for row in clear),
            "clear_seconds": sum(row["end"] - row["start"] for row in clear),
            "talk_seconds": sum(row["end"] - row["start"] for row in mine),
            "turn_content_words": [turn["content_words"] for turn in turns if turn["role"] == role],
        }
    return record


def read_corpus(folder):
    names = sorted({path.name.rsplit("_", 1)[0] for path in Path(folder).glob("*_doctor.TextGrid")})
    if not names:
        raise ValueError(f"No *_doctor.TextGrid files in {folder}")
    return [consultation(folder, name) for name in names]


def describe(values, digits=2):
    values = sorted(values)
    if not values:
        return None
    if len(values) == 1:
        q1 = median = q3 = values[0]
    else:
        q1, median, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return {
        key: round(value, digits)
        for key, value in {
            "n": len(values),
            "median": median,
            "q1": q1,
            "q3": q3,
            "min": values[0],
            "max": values[-1],
            "mean": statistics.fmean(values),
        }.items()
    }


def rates(records):
    """Speaking rates in content words per minute, plus the measures that qualify them."""
    gaps = [gap for record in records for gap in record["gaps"]]
    summary = {
        "consultations": len(records),
        "minutes": describe([r["seconds"] / 60 for r in records]),
        "dialogue_content_wpm": describe([60 * r["content_words"] / r["seconds"] for r in records]),
        "turn_gap_seconds": describe(gaps),
        "overlapping_turn_changes": round(sum(gap < 0 for gap in gaps) / len(gaps), 3) if gaps else None,
    }
    for role in ROLES:
        rows = [r[role] for r in records]
        words = sum(row["words"] for row in rows)
        content = sum(row["clear_content_words"] for row in rows)
        seconds = sum(row["clear_seconds"] for row in rows)
        summary[role] = {
            "pooled_content_wpm": round(60 * content / seconds, 1),
            "filler_share": round(1 - content / words, 3) if words else None,
            "content_wpm": describe(
                [60 * row["clear_content_words"] / row["clear_seconds"] for row in rows if row["clear_seconds"] > 0]
            ),
            "talk_share": describe([row["talk_seconds"] / r["seconds"] for row, r in zip(rows, records)]),  # noqa: B905
            "content_words_per_turn": describe([n for row in rows for n in row["turn_content_words"]]),
            "turns": describe([row["turns"] for row in rows]),
        }
    return summary


def _least_squares(xs, ys):
    """Coefficients of y = b . x without intercept, for one or two predictors."""
    k = len(xs[0])
    if k == 1:
        return [sum(x[0] * y for x, y in zip(xs, ys)) / sum(x[0] ** 2 for x in xs)]  # noqa: B905
    a11 = sum(x[0] * x[0] for x in xs)
    a12 = sum(x[0] * x[1] for x in xs)
    a22 = sum(x[1] * x[1] for x in xs)
    b1 = sum(x[0] * y for x, y in zip(xs, ys))  # noqa: B905
    b2 = sum(x[1] * y for x, y in zip(xs, ys))  # noqa: B905
    det = a11 * a22 - a12 * a12
    if det == 0:
        raise ValueError("Predictors are collinear")
    return [(b1 * a22 - b2 * a12) / det, (a11 * b2 - a12 * b1) / det]


MODELS = {
    # Fixed cost per turn: the form of clinical.DEFAULT_TIMING, with the cost fitted to data.
    "seconds_per_turn": lambda r: [r["turns"]],
    # One dialogue rate: both speakers' content words.
    "dialogue_rate": lambda r: [r["content_words"]],
    # Separate physician and patient rates.
    "speaker_rates": lambda r: [r["doctor"]["content_words"], r["patient"]["content_words"]],
    # Words plus a fixed cost per turn.
    "words_and_turns": lambda r: [r["content_words"], r["turns"]],
}


def leave_one_out(records):
    """Predict each consultation's duration from a model fitted on the others."""
    actual = [r["seconds"] for r in records]
    predictions = {}
    for name, features in MODELS.items():
        xs = [features(r) for r in records]
        predicted = []
        for i in range(len(records)):
            coef = _least_squares(xs[:i] + xs[i + 1 :], actual[:i] + actual[i + 1 :])
            predicted.append(sum(c * x for c, x in zip(coef, xs[i])))  # noqa: B905
        predictions[name] = {"predicted": predicted, "full_fit": _least_squares(xs, actual)}
    predictions["default_timing_uncalibrated"] = {
        "predicted": [DEFAULT_SECONDS_PER_PATIENT_TURN * r["patient"]["turns"] for r in records],
        "full_fit": [DEFAULT_SECONDS_PER_PATIENT_TURN],
    }
    results = {}
    for name, item in predictions.items():
        predicted = item["predicted"]
        errors = [abs(p - a) / a for p, a in zip(predicted, actual)]  # noqa: B905
        pairs = [(i, j) for i, j in itertools.combinations(range(len(records)), 2) if actual[i] != actual[j]]
        ordered = sum((predicted[i] - predicted[j]) * (actual[i] - actual[j]) > 0 for i, j in pairs)
        results[name] = {
            "coefficients_full_fit": [round(c, 4) for c in item["full_fit"]],
            "absolute_percentage_error": describe([100 * e for e in errors], 1),
            "mean_signed_percentage_error": round(
                100 * statistics.fmean((p - a) / a for p, a in zip(predicted, actual)),  # noqa: B905
                1,
            ),
            "pairs_ordered_correctly": round(ordered / len(pairs), 3) if pairs else None,
            "pairs": len(pairs),
        }
    return results


def bootstrap(records, model="words_and_turns", resamples=2000, seed=0):
    """Percentile intervals of a model's coefficients, resampling consultations with replacement."""
    import random

    rng = random.Random(seed)
    features = MODELS[model]
    rows = [(features(r), r["seconds"]) for r in records]
    draws = []
    for _ in range(resamples):
        sample = [rows[rng.randrange(len(rows))] for _ in rows]
        draws.append(_least_squares([x for x, _ in sample], [y for _, y in sample]))
    out = []
    for i in range(len(draws[0])):
        values = sorted(d[i] for d in draws)
        out.append(
            {
                "p2.5": round(values[int(0.025 * (len(values) - 1))], 4),
                "p50": round(values[(len(values) - 1) // 2], 4),
                "p97.5": round(values[int(0.975 * (len(values) - 1))], 4),
            }
        )
    return {"model": model, "resamples": resamples, "seed": seed, "coefficients": out}


def main(argv=None):
    parser = argparse.ArgumentParser(description=cast(str, __doc__).split("\n\n")[0])
    parser.add_argument("transcripts", type=Path, help="PriMock57 transcripts folder")
    parser.add_argument("--output", type=Path, help="Write the full result as JSON")
    args = parser.parse_args(argv)
    records = read_corpus(args.transcripts)
    result = {
        "rates": rates(records),
        "duration_models": leave_one_out(records),
        "words_and_turns_bootstrap": bootstrap(records),
        "consultations": [
            {
                "consultation": r["consultation"],
                "seconds": round(r["seconds"], 2),
                "content_words": r["content_words"],
                "turns": r["turns"],
            }
            for r in records
        ],
    }
    if args.output:
        args.output.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("rates", "duration_models", "words_and_turns_bootstrap")}, indent=1))
    return result


if __name__ == "__main__":
    main()
