"""Part 4b: validate the discrete FN loss identity and test numerical stability."""
import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

from monte_carlo import Config, mean_ci, simulate, solve

TRUE_K = 20.0
REFINEMENT_K = 15.0
ASSUMED_K = (10., 15., 20., 25., 30.)
SEED = 20261014
OUTPUT = Path(__file__).resolve().parent / 'results'


def benchmark_config(**kwargs):
    """The shared solver's constrained, symmetric diffusion-only benchmark."""
    return replace(Config(event_mass=0., lambda_u=0.), **kwargs)


def check_compatible(true_policy, policy):
    """Only k may differ; action indices must refer to the same quote grid."""
    g, h = true_policy['grid'], policy['grid']
    if (g.c != replace(h.c, k=g.c.k) or g.c.event_mass != 0 or g.c.lambda_u != 0
            or true_policy['name'] != 'fn' or policy['name'] != 'fn'
            or not np.array_equal(g.db, h.db) or not np.array_equal(g.da, h.da)):
        raise ValueError('Expected matching diffusion-only configurations except for k')


def fixed_policy_value(true_policy, policy):
    """Backward Euler/Bellman evaluation with fixed actions and true intensities.

    Select the bid/ask distances and rates once, rather than constructing every
    candidate Hamiltonian at every step. This is the same fixed-action update
    as Grid.terms(..., event=False), using regime 0 (news never arrives).
    """
    check_compatible(true_policy, policy)
    g = true_policy['grid']
    c = g.c
    a = policy['actions'][:, 0]
    pidx = np.arange(c.np_)[None, :, None]
    db, da = g.db[pidx, a[..., 0]], g.da[pidx, a[..., 1]]
    lb, la = g.lb[pidx, a[..., 0]], g.la[pidx, a[..., 1]]
    lb[..., -1] = 0.
    la[..., 0] = 0.
    value = -c.gamma_T * g.p[:, None] * (1-g.p[:, None]) * g.q[None, :]**2
    risk = c.gamma * g.var[:, None] * g.q[None, :]**2
    for i in range(c.nt-1, -1, -1):
        gen = np.zeros_like(value)
        gen[1:-1] = .5*g.rate[1:-1, None]*(value[2:]-2*value[1:-1]+value[:-2])
        gen -= risk
        buy = np.zeros_like(value)
        sell = np.zeros_like(value)
        buy[:, :-1] = value[:, 1:]-value[:, :-1]
        sell[:, 1:] = value[:, :-1]-value[:, 1:]
        value += g.dt*(gen + lb[i]*(db[i]+buy) + la[i]*(da[i]+sell))
    return float(value[c.np_//2, c.qmax])


def gap_collector(true_policy, policy, paths):
    """Accumulate true-model Hamiltonian gaps at pre-transition path states."""
    check_compatible(true_policy, policy)
    g = true_policy['grid']
    gaps = np.zeros((2, paths))

    def record(i, pidx, regime, inventory):
        # The Euler update uses V at t_(i+1), not t_i.
        _, hb, ha = g.terms(true_policy['value_history'][i], i, event=False)
        qi = inventory[0] + g.c.qmax
        actions = policy['actions'][i, regime, pidx, qi]
        for side, h in enumerate((hb, ha)):
            best = h.max(axis=-1)[regime, pidx, qi]
            chosen = h[regime, pidx, qi, actions[:, side]]
            gaps[side] += g.dt*(best-chosen)

    return gaps, record


def experiment(true_policy, policy, paths, seed, backward=None):
    """Return deterministic objective loss and the CI for loss minus mean gap."""
    c = true_policy['grid'].c
    if backward is None:
        backward = fixed_policy_value(true_policy, policy)
    loss = true_policy['value'] - backward
    if loss < -1e-10 or (c.k == policy['grid'].c.k and abs(loss) > 1e-10):
        raise AssertionError(f'Unexpected fixed-policy loss: {loss}')
    gaps, callback = gap_collector(true_policy, policy, paths)
    # Reuse Lane's simulator; its unrelated summary metrics are not reported.
    simulate([policy], c, paths=paths, seed=seed, save=False,
             tag=f'nt{c.nt}_k{policy["grid"].c.k:g}_M{paths}', step_callback=callback)
    total = gaps.sum(axis=0)
    gap = mean_ci(total)
    difference = mean_ci(loss-total)
    match = difference['low'] <= 0. <= difference['high']
    return {'k': c.k, 'k_hat': policy['grid'].c.k, 'nt': c.nt, 'dt': 1/c.nt,
            'paths': paths, 'seed': seed, 'true_value': true_policy['value'],
            'backward_value': backward, 'backward_loss': loss, 'gap': gap,
            'difference': difference, 'match_95ci': match}


def export_policy(policy, output):
    """Save a readable NumPy policy table with coordinates and candidate distances."""
    g = policy['grid']
    np.savez_compressed(output, t=g.t, p=g.p, q=g.q, k=g.c.k,
                        bid_distances=g.db, ask_distances=g.da,
                        actions=policy['actions'][:, 0])


def plot_sweep(sweep, output):
    x = [r['k_hat'] for r in sweep]
    fig, ax = plt.subplots(figsize=(7, 4.5))
    ax.plot(x, [r['backward_loss'] for r in sweep], 'o-', label='Backward-valued loss')
    ax.errorbar(x, [r['gap']['mean'] for r in sweep],
                yerr=[1.96*r['gap']['se'] for r in sweep], fmt='s', capsize=3,
                label='Hamiltonian gap (95% CI)')
    ax.axvline(TRUE_K, color='gray', linestyle='--', linewidth=1, label='True k = 20')
    ax.set(xlabel=r'Assumed intensity parameter $\hat{k}$', ylabel='Objective loss',
           title='Loss from misspecified fill intensity')
    ax.legend()
    fig.tight_layout()
    fig.savefig(output/'k_sweep.png', dpi=180)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--paths', type=int, default=5000)
    parser.add_argument('--path-counts', type=int, nargs='+', default=[10000, 30000])
    parser.add_argument('--seed', type=int, default=SEED)
    parser.add_argument('--output-dir', type=Path, default=OUTPUT)
    parser.add_argument('--save-policies', action='store_true')
    parser.add_argument('--quick', action='store_true', help='Small-grid smoke test; not report results')
    args = parser.parse_args()
    if min([args.paths]+args.path_counts) < 2:
        parser.error('All path counts must be at least two')
    output = args.output_dir
    if args.quick:
        output = output/'quick'
    output.mkdir(parents=True, exist_ok=True)
    cfg = benchmark_config(np_=21, nt=500, qmax=2, action_step=.02) if args.quick else benchmark_config()
    times = (cfg.nt//2, cfg.nt, cfg.nt*2)
    paths = min(args.paths, 200) if args.quick else args.paths
    counts = [400, 800] if args.quick else args.path_counts
    results = {'config': asdict(cfg), 'quick': args.quick,
               'criterion': '95% normal-approximation CI for backward_loss minus path gap contains zero',
               'sweep': [], 'time_refinement': [], 'path_refinement': []}
    true = solve(cfg, 'fn', store_value_history=True)
    reference_policy = None
    for k_hat in ASSUMED_K:
        policy = true if k_hat == cfg.k else solve(replace(cfg, k=k_hat), 'fn')
        r = experiment(true, policy, paths, args.seed)
        results['sweep'].append(r)
        if k_hat == REFINEMENT_K:
            reference_policy = policy
            reference = r
        if args.save_policies:
            export_policy(policy, output/f'policy_k{k_hat:g}.npz')
    results['path_refinement'].append(reference)
    for count in sorted(set(counts)-{paths}):
        results['path_refinement'].append(experiment(true, reference_policy, count, args.seed,
                                                     backward=reference['backward_value']))
    results['path_refinement'].sort(key=lambda r: r['paths'])
    del true, policy, reference_policy
    for nt in times:
        if nt == cfg.nt:
            results['time_refinement'].append(reference)
            continue
        c = replace(cfg, nt=nt)
        true = solve(c, 'fn', store_value_history=True)
        policy = solve(replace(c, k=REFINEMENT_K), 'fn')
        results['time_refinement'].append(experiment(true, policy, paths, args.seed))
        del true, policy
    (output/'loss_validation.json').write_text(json.dumps(results, indent=2, allow_nan=False)+'\n')
    plot_sweep(results['sweep'], output)
    for group in ('sweep', 'time_refinement', 'path_refinement'):
        print(f'\n{group}:')
        for r in results[group]:
            d = r['difference']
            print(f"N={r['nt']:5d} M={r['paths']:5d} k_hat={r['k_hat']:g}: "
                  f"loss={r['backward_loss']:.8f}, gap={r['gap']['mean']:.8f}, "
                  f"difference CI=[{d['low']:.8g}, {d['high']:.8g}], "
                  f"match={r['match_95ci']}")
    print(f'\nResults saved in {output}')


if __name__ == '__main__':
    main()
