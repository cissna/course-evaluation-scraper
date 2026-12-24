"""Read-only SP/FA comparison at alpha .20 for the seasonal benchmark audit.

Response counts determine scores/weights, never the statistical sample size.
Primary weights partition each entity's current all-season benchmark mass.
Shared entities form the independent clusters across seasons. These exploratory
tests are unadjusted and failure to reject is not an equivalence finding.
"""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np
from scipy import stats
from scipy.sparse import csr_matrix

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.course_grouping_service import CourseGroupingService
from backend.instructor_names import recorded_instructor_name
from backend.percentiles import METRICS, PERIOD

SEASONS = ['SP', 'FA', 'SU', 'IN']
ALPHA = .20


def aggregate(records):
    service = CourseGroupingService()
    codes = {code for _, code, record in records if isinstance(record, dict)}
    groups = {code: tuple(sorted(set(service.get_group_info(code).get('courses') or [code]) & codes)) for code in codes}
    membership = {}
    for members in groups.values():
        for code in members:
            if code in membership and membership[code] != members:
                raise ValueError(f'Overlapping logical groups for {code}')
            membership[code] = members
    def entity():
        return {'totals': np.zeros((4, len(METRICS), 2)), 'terms': [set() for _ in SEASONS]}
    populations = {'courses': defaultdict(entity), 'professors': defaultdict(entity)}
    audit = Counter()
    for key, code, record in records:
        match = PERIOD.search(key)
        if not isinstance(record, dict) or not match:
            audit['skipped_records'] += 1
            continue
        term = match[0].replace('.', '')
        season = SEASONS.index(term[:2])
        prof = recorded_instructor_name(record)
        identities = [('courses', groups[code])]
        if prof:
            identities.append(('professors', prof))
        else:
            audit['reports_without_professor'] += 1
        values = np.zeros((len(METRICS), 2))
        for i, (metric, mapping) in enumerate(METRICS.items()):
            field = metric if metric.endswith('_frequency') else metric + '_frequency'
            for label, count in (record.get(field) or {}).items():
                if label not in mapping or not isinstance(count, (int, float)) or isinstance(count, bool):
                    continue
                if not math.isfinite(count) or count <= 0 or count != int(count):
                    continue
                values[i] += [mapping[label] * count, count]
        for population, identity in identities:
            e = populations[population][identity]
            e['terms'][season].add(term)
            e['totals'][season] += values
        audit['accepted_records'] += 1
    return populations, dict(audit)


def compare_means(xs, xf, ws, wf):
    active = (ws + wf) > 0
    xs, xf, ws, wf = [a[active] for a in (xs, xf, ws, wf)]
    m = len(xs)
    mus, muf = np.dot(ws, xs) / ws.sum(), np.dot(wf, xf) / wf.sum()
    difference = mus - muf
    # Joint influence of one independent entity on the two ratio estimates.
    influence = ws * (xs - mus) / ws.sum() - wf * (xf - muf) / wf.sum()
    se = math.sqrt(m / (m - 1) * float(np.dot(influence, influence)))
    t = difference / se if se else math.copysign(math.inf, difference)
    p = float(2 * stats.t.sf(abs(t), m - 1))
    width = float(stats.t.ppf(1 - ALPHA / 2, m - 1)) * se
    return {
        'spring_mean': float(mus), 'fall_mean': float(muf),
        'spring_minus_fall': float(difference), 'cluster_standard_error': se,
        't_statistic': float(t), 'degrees_of_freedom': m - 1, 'p_value': p,
        'reject_equal_means_at_alpha_0_20': p < ALPHA,
        'ci80_lower': float(difference - width), 'ci80_upper': float(difference + width),
        'union_entities': m, 'spring_entities': int((ws > 0).sum()),
        'fall_entities': int((wf > 0).sum()), 'shared_entities': int(((ws > 0) & (wf > 0)).sum()),
        'spring_weight_mass': float(ws.sum()), 'fall_weight_mass': float(wf.sum()),
    }


def bootstrap(xs, xf, weights, iterations, seed):
    # One multinomial count per entity, reused across both seasons and modes.
    active = (weights[0][0] + weights[0][1]) > 0
    xs, xf = xs[active], xf[active]
    weights = [(ws[active], wf[active]) for ws, wf in weights]
    m = len(xs)
    matrices = np.column_stack([v for ws, wf in weights for v in (ws*xs, ws, wf*xf, wf)])
    rng = np.random.default_rng(seed)
    draws = []
    for start in range(0, iterations, 128):
        counts = rng.multinomial(m, np.full(m, 1 / m), size=min(128, iterations - start))
        totals = counts @ matrices
        draws.append(np.column_stack([totals[:, j] / totals[:, j+1] - totals[:, j+2] / totals[:, j+3] for j in range(0, matrices.shape[1], 4)]))
    draws = np.concatenate(draws)
    result = []
    for i, (ws, wf) in enumerate(weights):
        observed = np.dot(ws, xs) / ws.sum() - np.dot(wf, xf) / wf.sum()
        centered_p = (1 + np.count_nonzero(np.abs(draws[:, i] - observed) >= abs(observed))) / (iterations + 1)
        low, high = np.quantile(draws[:, i], [ALPHA/2, 1-ALPHA/2])
        result.append({'bootstrap_iterations': iterations, 'bootstrap_seed': seed,
                       'bootstrap_standard_error': float(draws[:, i].std(ddof=1)),
                       'bootstrap_centered_p_value': float(centered_p),
                       'bootstrap_ci80_lower': float(low), 'bootstrap_ci80_upper': float(high)})
    return result


def run(populations, iterations):
    rows = []
    for population, entities in populations.items():
        totals = np.array([e['totals'] for e in entities.values()])
        terms = np.array([[len(t) for t in e['terms']] for e in entities.values()])
        for mi, metric in enumerate(METRICS):
            counts = totals[:, :, mi, 1]
            means = np.divide(totals[:, :, mi, 0], counts, out=np.zeros_like(counts), where=counts>0)
            all_count = counts.sum(axis=1)
            all_terms = terms.sum(axis=1)
            xs, xf = means[:, 0], means[:, 1]
            primary = [
                tuple(np.divide(counts[:, s], all_count, out=np.zeros_like(all_count), where=all_count>0) for s in (0,1)),
                tuple(counts[:, s] / all_terms for s in (0,1)),
            ]
            sensitivity = [
                tuple((counts[:, s] > 0).astype(float) for s in (0,1)),
                tuple(np.divide(counts[:, s], terms[:, s], out=np.zeros_like(all_count), where=terms[:, s]>0) for s in (0,1)),
            ]
            boot = bootstrap(xs, xf, primary, iterations, 20261029 + mi + 100*(population=='professors')) if metric in ('overall_quality','workload') and iterations else [{},{}]
            for estimand, modes in [('benchmark_mass_partition', primary), ('standalone_season_benchmark_sensitivity', sensitivity)]:
                for wi, (ws, wf) in enumerate(modes):
                    row = {'population': population, 'metric': metric, 'estimand': estimand,
                           'weighting': 'off' if wi == 0 else 'on', **compare_means(xs, xf, ws, wf)}
                    if estimand == 'benchmark_mass_partition':
                        row.update(boot[wi])
                    rows.append(row)
            shared = (counts[:, 0] > 0) & (counts[:, 1] > 0)
            differences = (xs-xf)[shared]
            test = stats.ttest_1samp(differences, 0)
            interval = test.confidence_interval(confidence_level=1-ALPHA)
            rows.append({'population': population, 'metric': metric, 'estimand': 'paired_shared_entity_sensitivity',
                         'weighting': 'off', 'spring_mean': float(xs[shared].mean()),
                         'fall_mean': float(xf[shared].mean()), 'spring_minus_fall': float(differences.mean()),
                         'cluster_standard_error': float(stats.sem(differences)), 't_statistic': float(test.statistic),
                         'degrees_of_freedom': len(differences)-1, 'p_value': float(test.pvalue),
                         'reject_equal_means_at_alpha_0_20': bool(test.pvalue < ALPHA),
                         'ci80_lower': float(interval.low), 'ci80_upper': float(interval.high),
                         'shared_entities': int(shared.sum())})
    return rows


def distribution_tests(populations, iterations):
    """Weighted KS-like CDF discrepancy with a joint cluster bootstrap null.

    The empirical process is centered by its observed CDF difference to model
    the equality null while retaining dependence from shared entities. The
    statistic is max absolute CDF difference over every production score bucket.
    This is distinct from a mean test; no standard iid KS p-value is used.
    """
    results = []
    for population, entities in populations.items():
        totals = np.array([e['totals'] for e in entities.values()])
        terms = np.array([[len(t) for t in e['terms']] for e in entities.values()])
        for mi, metric in enumerate(METRICS):
            counts = totals[:, :, mi, 1]
            means = np.divide(totals[:, :, mi, 0], counts, out=np.zeros_like(counts), where=counts>0)
            active = counts[:, :2].sum(axis=1)>0
            means, counts, term_counts = means[active], counts[active], terms[active].sum(axis=1)
            m = len(means)
            indices = np.floor(means[:, :2]*100+.5).astype(int)-100
            all_count = counts.sum(axis=1)
            weights = [counts[:, :2]/all_count[:, None], counts[:, :2]/term_counts[:, None]]
            # Four sparse histograms: off SP, off FA, on SP, on FA.
            row, col, data = [], [], []
            for wi, weight in enumerate(weights):
                for si in (0,1):
                    present = counts[:, si]>0
                    row.extend(np.flatnonzero(present))
                    col.extend(indices[present, si]+401*(2*wi+si))
                    data.extend(weight[present, si])
            matrix = csr_matrix((data, (row,col)), shape=(m, 1604))
            masses = np.asarray(matrix.sum(axis=0)).reshape(4,401)
            cdfs = np.cumsum(masses,axis=1)/masses.sum(axis=1)[:,None]
            observed_diff = np.stack([cdfs[0]-cdfs[1],cdfs[2]-cdfs[3]])
            observed_stat = np.max(abs(observed_diff),axis=1)
            seed = 8675309+mi+100*(population=='professors')
            rng = np.random.default_rng(seed)
            null_stats = []
            for start in range(0,iterations,128):
                cluster_counts = rng.multinomial(m,np.full(m,1/m),size=min(128,iterations-start))
                boot_mass = np.asarray(cluster_counts@matrix).reshape(-1,4,401)
                boot_cdfs = np.cumsum(boot_mass,axis=2)/boot_mass.sum(axis=2)[:,:,None]
                boot_diff = np.stack([boot_cdfs[:,0]-boot_cdfs[:,1],boot_cdfs[:,2]-boot_cdfs[:,3]],axis=1)
                null_stats.append(np.max(abs(boot_diff-observed_diff[None,:,:]),axis=2))
            null_stats = np.concatenate(null_stats)
            for wi in (0,1):
                index = int(np.argmax(abs(observed_diff[wi])))
                p = float((1+np.count_nonzero(null_stats[:,wi]>=observed_stat[wi]))/(iterations+1))
                results.append({'population':population,'metric':metric,'estimand':'benchmark_mass_partition',
                                'weighting':'off' if wi==0 else 'on','union_entities':m,
                                'max_absolute_cdf_difference':float(observed_stat[wi]),
                                'max_absolute_cdf_difference_pp':float(100*observed_stat[wi]),
                                'score_at_maximum_cdf_difference':1+index/100,
                                'spring_minus_fall_cdf_pp_at_maximum':float(100*observed_diff[wi,index]),
                                'bootstrap_null_p_value':p,'reject_equal_distributions_at_alpha_0_20':p<ALPHA,
                                'bootstrap_80pct_critical_cdf_difference_pp':float(100*np.quantile(null_stats[:,wi],1-ALPHA)),
                                'bootstrap_iterations':iterations,'bootstrap_seed':seed,
                                'bootstrap_p_resolution':1/(iterations+1)})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=Path, default=ROOT/'overnight-review/season-percentiles-2026-10-29/database_snapshot.json')
    parser.add_argument('--output', type=Path, default=ROOT/'overnight-review/season-percentiles-2026-10-29')
    parser.add_argument('--bootstrap-iterations', type=int, default=4999)
    parser.add_argument('--cdf-bootstrap-iterations', type=int, default=1999)
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_text())
    populations, audit = aggregate(snapshot['records'])
    rows = run(populations, args.bootstrap_iterations)
    distribution_rows = distribution_tests(populations,args.cdf_bootstrap_iterations)
    output = {'snapshot': str(args.snapshot.resolve()), 'snapshot_sha256': hashlib.sha256(args.snapshot.read_bytes()).hexdigest(),
              'read_at': snapshot.get('read_at'), 'alpha': ALPHA, 'audit': audit,
              'method': 'Two-sided exploratory unadjusted comparison of weighted seasonal mean scores. Entity-cluster joint ratio-mean influence standard error with Student-t approximation, df=union eligible entities minus one. Primary seasonal weights partition current all-season benchmark mass: off n_season/n_all; on n_season/observed_terms_all. Bootstrap uses common entity resampling counts across SP/FA and both weighting modes. Student response counts never treated as independent sample size. Sensitivities rebuild each seasonal benchmark with off equal weight/on n_season/terms_season, and test unweighted within-entity mean differences in the shared-season cohort. Failure to reject at alpha .20 does not establish equivalence. Course groups can share professors and vice versa; broader cross-entity dependence is not modeled. Population is the stored data, so inference is exploratory rather than a census uncertainty claim.',
              'bootstrap_interpretation': 'Centered bootstrap tail area is a crosscheck, with Monte Carlo resolution 1/(B+1); primary reported p-values are the analytic cluster estimates.',
              'distribution_method': 'Separate two-sided weighted full-distribution equality check at alpha .20: maximum absolute difference of SP and FA cumulative distributions over all 401 hundredth-score buckets, using each seasonal entity response-weighted mean rounded as production does. Each entity is resampled jointly across SP/FA and weighting modes. Bootstrap null statistic is max absolute ((F_SP_star-F_FA_star)-(F_SP-F_FA)); bootstrap p=(1+number of null statistics at least as large as observed)/(B+1). Primary benchmark mass partition weights match mean tests. This is a cluster-aware KS-like empirical-process bootstrap, not the standard independent-sample KS reference distribution. Exploratory unadjusted; no-rejection does not establish equivalence.',
              'results': rows,'distribution_results':distribution_rows}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'spring_fall_tests.json').write_text(json.dumps(output, indent=2)+'\n')
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with (args.output/'spring_fall_tests.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields); writer.writeheader(); writer.writerows(rows)
    with (args.output/'spring_fall_distribution_tests.csv').open('w',newline='') as f:
        writer = csv.DictWriter(f,fieldnames=list(distribution_rows[0]));writer.writeheader();writer.writerows(distribution_rows)
    print(json.dumps([r for r in rows if r['metric'] in ('overall_quality','workload') and r['estimand']!='standalone_season_benchmark_sensitivity'], indent=2))
    print(json.dumps(distribution_rows,indent=2))


if __name__ == '__main__':
    main()
