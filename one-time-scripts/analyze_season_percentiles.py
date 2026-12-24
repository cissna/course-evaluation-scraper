#!/usr/bin/env python3
"""Read-only counterfactual: remove summer/intersession from percentile benchmarks.

Consumes a saved database snapshot. Never opens a database connection or updates
the application's benchmark. Seasonal shares allocate each entity's benchmark
mass in proportion to that metric's responses, so contributions add exactly.
"""
import argparse
from collections import Counter, defaultdict
import csv
import json
import math
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.course_grouping_service import CourseGroupingService
from backend.instructor_names import recorded_instructor_name
from backend.percentiles import METRICS, PERIOD, build_benchmark, midranks

SEASONS = ("SP", "FA", "SU", "IN")
ANCHORS = (10, 25, 50, 75, 90, 95, 99)
MODES = {"equal": "percentiles", "size_weighted": "size_weighted_percentiles"}
SCOPES = {"courses": "metrics", "professors": "professor_metrics"}


def valid_answers(record, metric, mapping):
    field = metric if metric.endswith("_frequency") else metric + "_frequency"
    for label, count in (record.get(field) or {}).items():
        if label not in mapping or not isinstance(count, (int, float)) or isinstance(count, bool):
            continue
        if not math.isfinite(count) or count <= 0 or count != int(count):
            continue
        yield mapping[label] * count, count


def aggregate(records):
    service = CourseGroupingService()
    codes = {code for _, code, record in records if isinstance(record, dict)}
    groups = {
        code: tuple(sorted(set(service.get_group_info(code).get("courses") or [code]) & codes))
        for code in codes
    }
    entities = {scope: {} for scope in SCOPES}
    raw = {metric: {s: [0, 0] for s in SEASONS} for metric in METRICS}
    report_counts = Counter()
    for key, code, record in records:
        period = PERIOD.search(key)
        if not isinstance(record, dict) or not period:
            continue
        term = period[0].replace(".", "")
        season = term[:2]
        report_counts[season] += 1
        identities = [("courses", groups[code])]
        professor = recorded_instructor_name(record)
        if professor:
            identities.append(("professors", professor))
        current = []
        for scope, identity in identities:
            if identity not in entities[scope]:
                entities[scope][identity] = {
                    "terms": set(),
                    "seasons": set(),
                    "metrics": {m: {s: [0, 0] for s in SEASONS} for m in METRICS},
                }
            entity = entities[scope][identity]
            entity["terms"].add(term)
            entity["seasons"].add(season)
            current.append(entity)
        for metric, mapping in METRICS.items():
            for total, count in valid_answers(record, metric, mapping):
                raw[metric][season][0] += total
                raw[metric][season][1] += count
                for entity in current:
                    entity["metrics"][metric][season][0] += total
                    entity["metrics"][metric][season][1] += count
    return entities, raw, report_counts


def masses_for(entities, scope, metric, mode):
    masses = [0.0] * 401
    score_sum = 0.0
    count = 0
    for entity in entities[scope].values():
        total = sum(v[0] for v in entity["metrics"][metric].values())
        n = sum(v[1] for v in entity["metrics"][metric].values())
        if n <= 0:
            continue
        mean = total / n
        mass = n / len(entity["terms"]) if mode == "size_weighted" else 1.0
        masses[math.floor(mean * 100 + 0.5) - 100] += mass
        score_sum += mass * mean
        count += 1
    return masses, score_sum / sum(masses), count


def cutoff(masses, percentile):
    threshold = sum(masses) * percentile / 100
    cumulative = 0.0
    for index, mass in enumerate(masses):
        cumulative += mass
        if cumulative >= threshold:
            return (index + 100) / 100
    return 5.0


def retained_comparison(all_entities, reduced_entities, scope, metric, mode):
    """Separate removing entities, changing retained means, and reweighting."""
    full_ids_by_code = {
        code: identity
        for identity in all_entities["courses"]
        for code in identity
    }
    old_masses = [0.0] * 401
    new_means_old_weights = [0.0] * 401
    rows = []
    for identity, reduced_entity in reduced_entities[scope].items():
        if scope == "courses":
            parent_ids = {full_ids_by_code[code] for code in identity}
            assert len(parent_ids) == 1, "Reduced course grouping unexpectedly merges distinct old groups"
            old_identity = parent_ids.pop()
        else:
            old_identity = identity
        entity = all_entities[scope][old_identity]
        after_total = sum(v[0] for v in reduced_entity["metrics"][metric].values())
        after_n = sum(v[1] for v in reduced_entity["metrics"][metric].values())
        if not after_n:
            continue
        before_total = sum(v[0] for v in entity["metrics"][metric].values())
        before_n = sum(v[1] for v in entity["metrics"][metric].values())
        before_mean, after_mean = before_total / before_n, after_total / after_n
        old_weight = before_n / len(entity["terms"]) if mode == "size_weighted" else 1.0
        new_weight = after_n / len(reduced_entity["terms"]) if mode == "size_weighted" else 1.0
        old_index = math.floor(before_mean * 100 + 0.5) - 100
        new_index = math.floor(after_mean * 100 + 0.5) - 100
        old_masses[old_index] += old_weight
        new_means_old_weights[new_index] += old_weight
        rows.append((before_mean, after_mean, old_weight, new_weight, old_index != new_index))
    old_mass = sum(r[2] for r in rows)
    new_mass = sum(r[3] for r in rows)
    changes = [r[1] - r[0] for r in rows]
    changed = [r for r in rows if abs(r[1] - r[0]) > 1e-12]
    summary = {
        "scope": scope, "metric": metric, "weighting": mode,
        "retained_entities": len(rows),
        "entities_with_changed_average": len(changed),
        "pct_entities_with_changed_average": len(changed) / len(rows) * 100,
        "pct_old_mass_with_changed_average": sum(r[2] for r in changed) / old_mass * 100,
        "pct_new_mass_with_changed_average": sum(r[3] for r in changed) / new_mass * 100,
        "entities_with_changed_rounded_average": sum(r[4] for r in rows),
        "pct_entities_with_changed_rounded_average": sum(r[4] for r in rows) / len(rows) * 100,
        "retained_mean_before_old_weights": sum(r[0] * r[2] for r in rows) / old_mass,
        "retained_mean_after_old_weights": sum(r[1] * r[2] for r in rows) / old_mass,
        "retained_mean_after_new_weights": sum(r[1] * r[3] for r in rows) / new_mass,
        "mean_score_change_old_weights": sum((r[1] - r[0]) * r[2] for r in rows) / old_mass,
        "mean_absolute_score_change_old_weights": sum(abs(r[1] - r[0]) * r[2] for r in rows) / old_mass,
        "mean_score_change_new_weights": sum((r[1] - r[0]) * r[3] for r in rows) / new_mass,
        "mean_absolute_score_change_new_weights": sum(abs(r[1] - r[0]) * r[3] for r in rows) / new_mass,
        "median_score_change": statistics.median(changes),
        "max_absolute_score_change": max(abs(c) for c in changes),
        "mean_absolute_change_among_changed_entities": sum(abs(r[1] - r[0]) for r in changed) / len(changed) if changed else 0,
        "entities_with_changed_weight": sum(abs(r[3] - r[2]) > 1e-12 for r in rows),
    }
    return midranks(old_masses), midranks(new_means_old_weights), summary


def json_write(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")


def csv_write(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def analyze(snapshot, output):
    records = snapshot["records"]
    reduced_records = [r for r in records if PERIOD.search(r[0]) and PERIOD.search(r[0])[0].replace(".", "")[:2] in {"SP", "FA"}]
    baseline = build_benchmark(records)
    reduced = build_benchmark(reduced_records)
    all_entities, raw, report_counts = aggregate(records)
    reduced_entities, _, _ = aggregate(reduced_records)
    contribution_rows = []
    raw_rows = []
    mapping_rows = []
    anchor_rows = []
    distribution_rows = []
    retained_rows = []
    output.mkdir(parents=True, exist_ok=True)

    for metric in METRICS:
        total_answers = sum(v[1] for v in raw[metric].values())
        for label, seasons in [(s, [s]) for s in SEASONS] + [("IN_SU", ["IN", "SU"]), ("SP_FA", ["SP", "FA"])]:
            total = sum(raw[metric][s][0] for s in seasons)
            n = sum(raw[metric][s][1] for s in seasons)
            reports = sum(report_counts[s] for s in seasons)
            raw_rows.append({
                "metric": metric,
                "season": label,
                "reports": reports,
                "report_share_pct": reports / sum(report_counts.values()) * 100,
                "valid_answers": n,
                "answer_share_pct": n / total_answers * 100,
                "response_weighted_mean": total / n if n else None,
            })

    for scope, benchmark_key in SCOPES.items():
        for metric in METRICS:
            for mode, mapping_key in MODES.items():
                masses, mean, n = masses_for(all_entities, scope, metric, mode)
                after_masses, after_mean, after_n = masses_for(reduced_entities, scope, metric, mode)
                before_lookup = baseline[benchmark_key][metric][mapping_key]
                after_lookup = reduced[benchmark_key][metric][mapping_key]
                drop_only_lookup, means_changed_lookup, retained_summary = retained_comparison(all_entities, reduced_entities, scope, metric, mode)
                retained_rows.append(retained_summary)
                # Independently reconstructed histograms must match production exactly.
                assert max(abs(a - b) for a, b in zip(midranks(masses), before_lookup)) < 1e-9
                assert max(abs(a - b) for a, b in zip(midranks(after_masses), after_lookup)) < 1e-9
                seasonal = {s: [0.0, 0.0] for s in SEASONS}
                for entity in all_entities[scope].values():
                    values = entity["metrics"][metric]
                    answer_count = sum(v[1] for v in values.values())
                    if answer_count <= 0:
                        continue
                    denominator = len(entity["terms"]) if mode == "size_weighted" else answer_count
                    for season, (score_total, season_n) in values.items():
                        seasonal[season][0] += score_total / denominator
                        seasonal[season][1] += season_n / denominator
                assert abs(sum(v[1] for v in seasonal.values()) - sum(masses)) < 1e-6
                assert abs(sum(v[0] for v in seasonal.values()) / sum(masses) - mean) < 1e-10
                for label, seasons in [(s, [s]) for s in SEASONS] + [("IN_SU", ["IN", "SU"]), ("SP_FA", ["SP", "FA"])]:
                    total = sum(seasonal[s][0] for s in seasons)
                    mass = sum(seasonal[s][1] for s in seasons)
                    contribution_rows.append({
                        "scope": scope,
                        "metric": metric,
                        "weighting": mode,
                        "season": label,
                        "mean": total / mass if mass else None,
                        "benchmark_mass": mass,
                        "benchmark_share_pct": mass / sum(masses) * 100,
                        "total_benchmark_mass": sum(masses),
                    })
                deltas = [new - old for old, new in zip(before_lookup, after_lookup)]
                largest = max(range(401), key=lambda index: abs(deltas[index]))
                saved = snapshot.get("saved_benchmark", {}).get(benchmark_key, {}).get(metric, {}).get(mapping_key)
                distribution_rows.append({
                    "scope": scope,
                    "metric": metric,
                    "weighting": mode,
                    "entities_before": n,
                    "entities_after": after_n,
                    "mean_before": mean,
                    "mean_after": after_mean,
                    "mean_delta": after_mean - mean,
                    "benchmark_mass_before": sum(masses),
                    "benchmark_mass_after": sum(after_masses),
                    "largest_mapping_shift_pp": deltas[largest],
                    "largest_shift_raw_score": (largest + 100) / 100,
                    "max_saved_vs_fresh_difference_pp": max(abs(a - b) for a, b in zip(saved, before_lookup)) if saved else None,
                })
                for index, (old, new) in enumerate(zip(before_lookup, after_lookup)):
                    mapping_rows.append({
                        "scope": scope, "metric": metric, "weighting": mode,
                        "raw_score": (index + 100) / 100,
                        "percentile_before": old, "percentile_after": new,
                        "change_pp": new - old,
                        "drop_only_percentile": drop_only_lookup[index],
                        "means_changed_old_weights_percentile": means_changed_lookup[index],
                        "drop_entities_component_pp": drop_only_lookup[index] - old,
                        "change_retained_means_component_pp": means_changed_lookup[index] - drop_only_lookup[index],
                        "recompute_weights_component_pp": new - means_changed_lookup[index],
                        "mass_before": masses[index], "mass_after": after_masses[index],
                    })
                for target in ANCHORS:
                    before_score = cutoff(masses, target)
                    after_score = cutoff(after_masses, target)
                    index = round(before_score * 100) - 100
                    anchor_rows.append({
                        "scope": scope, "metric": metric, "weighting": mode,
                        "target_quantile_pct": target,
                        "raw_cutoff_before": before_score,
                        "raw_cutoff_after": after_score,
                        "raw_cutoff_change": after_score - before_score,
                        "fixed_raw_score": before_score,
                        "fixed_score_percentile_before": before_lookup[index],
                        "fixed_score_percentile_after": after_lookup[index],
                        "fixed_score_change_pp": after_lookup[index] - before_lookup[index],
                        "drop_entities_component_pp": drop_only_lookup[index] - before_lookup[index],
                        "change_retained_means_component_pp": means_changed_lookup[index] - drop_only_lookup[index],
                        "recompute_weights_component_pp": after_lookup[index] - means_changed_lookup[index],
                    })

    membership = {}
    for scope, entities in all_entities.items():
        counts = Counter()
        for entity in entities.values():
            seasons = entity["seasons"]
            counts["SP_FA_only" if not seasons & {"SU", "IN"} else "IN_SU_only" if not seasons & {"SP", "FA"} else "mixed"] += 1
        membership[scope] = dict(counts)
    metadata = {
        "snapshot_read_at": snapshot.get("read_at"),
        "saved_benchmark_generated_at": snapshot.get("saved_benchmark", {}).get("generated_at"),
        "pending_evaluations": snapshot.get("pending_evaluations"),
        "report_count": len(records),
        "report_count_after": len(reduced_records),
        "reports_by_season": dict(report_counts),
        "entity_season_membership": membership,
        "metrics": list(METRICS),
        "scopes": list(SCOPES),
        "weighting_modes": list(MODES),
        "validation": "All 24 reconstructed full and 24 reduced percentile arrays match production build_benchmark to less than 1e-9 percentile points. All seasonal contributions reconcile benchmark total mass and unrounded mean.",
        "methodology": [
            "Counterfactual removes every IN/SU report, then rebuilds course groups, response-weighted entity averages, distinct terms, and average-size weights using the production benchmark function.",
            "Both before and after use the same fresh snapshot. The saved live benchmark can be slightly older; its drift is reported separately.",
            "Overall percentile lookup comparisons hold the displayed raw score fixed. Separate aggregate summaries describe how recalculating retained entity means changes the population; no named entity examples are output.",
            "Weighting off gives each entity one unit. Weighting on gives each entity valid responses for that metric / distinct observed terms, including metric-missing terms. Professor weights pool all concurrent courses and sections per term.",
            "Because an entity can span seasons, seasonal benchmark shares are attributed by its valid response fractions. Off: season mass = season answers / all answers. On: season mass = season answers / all observed terms.",
            "Season mean = sum(season score totals / the same denominator) / sum(season mass). These attributed seasonal means and shares exactly reconcile the full benchmark mean. They are not simple averages of report means or independent season-only rebuilds.",
            "Raw report shares and valid-response shares are separate descriptive counts; toggling weighting does not change these counts.",
            "Quantile cutoffs are inverse empirical CDF cutoffs of entity means rounded to hundredths. Fixed-score percentile values use the application's midrank lookup. Ties mean a target quantile's cutoff need not display that exact percentile, especially at5.00.",
            "Sequential decomposition: first drop entities with no remaining SP/FA metric answers while preserving retained all-season means and weights; second recalculate retained means using SP/FA while preserving old weights; third recompute SP/FA average-size weights. Components sum to the full mapping shift, but depend on this stated order.",
            "Quality, instructor effectiveness, intellectual challenge, and TA frequency map Poor..Excellent to1..5. Workload maps Much lighter..Much heavier to1..5. Feedback maps Disagree strongly..Agree strongly to1..5.",
        ],
    }
    for name, rows in [
        ("season_contributions", contribution_rows), ("raw_season_counts", raw_rows),
        ("percentile_mapping_shifts", mapping_rows), ("percentile_anchors", anchor_rows),
        ("distribution_summary", distribution_rows),
        ("retained_mean_changes", retained_rows),
    ]:
        csv_write(output / (name + ".csv"), rows)
        json_write(output / (name + ".json"), rows)
    json_write(output / "analysis_metadata.json", metadata)
    print(json.dumps({"output": str(output), "reports": len(records), "remaining_reports": len(reduced_records), "contribution_rows": len(contribution_rows), "mapping_rows": len(mapping_rows), "anchor_rows": len(anchor_rows), "validation": metadata["validation"]}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=ROOT / "overnight-review/season-percentiles-2026-10-29/database_snapshot.json")
    parser.add_argument("--output", type=Path, default=ROOT / "overnight-review/season-percentiles-2026-10-29")
    args = parser.parse_args()
    analyze(json.loads(args.snapshot.read_text()), args.output)


if __name__ == "__main__":
    main()
