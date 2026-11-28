"""Part 4c: minimize worst-case absolute loss over finite k grids."""
import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

from fn_loss_validation import benchmark_config, fixed_policy_value, export_policy
from monte_carlo import solve

OUTPUT = Path(__file__).resolve().parent/'results'
DEFAULT_GRID = np.linspace(15., 25., 21).tolist()


def robust_sweep(true_grid, assumed_grid, config, policy_output=None):
    true_grid = np.asarray(true_grid, dtype=float)
    assumed_grid = np.asarray(assumed_grid, dtype=float)
    for grid in (true_grid, assumed_grid):
        if (grid.ndim != 1 or not grid.size or not np.all(np.isfinite(grid))
                or np.any(grid <= 0) or len(set(grid)) != len(grid)):
            raise ValueError('k grids must be nonempty, unique, finite and positive')
    policies = {}
    for k in sorted(set(true_grid)|set(assumed_grid)):
        policies[k] = solve(replace(config, k=float(k)), 'fn')
        if policy_output is not None:
            export_policy(policies[k], policy_output/f'policy_k{k:g}.npz')
    values = np.empty((len(true_grid), len(assumed_grid)))
    optima = np.array([policies[k]['value'] for k in true_grid])
    for i, k in enumerate(true_grid):
        for j, k_hat in enumerate(assumed_grid):
            values[i,j] = fixed_policy_value(policies[k], policies[k_hat])
        print(f'Evaluated true k={k:g}', flush=True)
    losses = optima[:,None]-values
    tolerance = 1e-10  # deterministic floating-point sanity check, not a CI
    if np.any(losses < -tolerance):
        raise AssertionError('Negative objective loss')
    diagonal = true_grid[:,None] == assumed_grid[None,:]
    if np.any(np.abs(losses[diagonal]) > tolerance):
        raise AssertionError('Nonzero loss when k = k_hat')
    worst = losses.max(axis=0)
    best = int(np.argmin(worst))
    return {'config': asdict(config), 'true_k': true_grid.tolist(),
            'assumed_k': assumed_grid.tolist(), 'true_optimal_values': optima.tolist(),
            'policy_values_under_true_k': values.tolist(), 'losses': losses.tolist(),
            'worst_case_loss': worst.tolist(), 'robust_k': float(assumed_grid[best]),
            'minimax_loss': float(worst[best]),
            'worst_true_k_for_robust': true_grid[np.isclose(losses[:,best], worst[best],
                                                          atol=tolerance, rtol=0)].tolist()}


def plot_results(result, output):
    true, assumed = result['true_k'], result['assumed_k']
    losses = np.array(result['losses'])
    fig, ax = plt.subplots(figsize=(7, 5.5))
    im = ax.imshow(losses, aspect='auto', origin='lower', cmap='viridis')
    for axis, grid in ((ax.xaxis, assumed), (ax.yaxis, true)):
        idx = np.unique(np.linspace(0, len(grid)-1, min(len(grid), 6), dtype=int))
        axis.set_ticks(idx, [f'{grid[i]:g}' for i in idx])
    ax.set(xlabel=r'Assumed $\hat{k}$', ylabel='True k', title='Objective loss matrix')
    fig.colorbar(im, ax=ax, label='Objective loss')
    fig.tight_layout()
    fig.savefig(output/'loss_matrix.png', dpi=180)
    plt.close(fig)
    order = np.argsort(assumed)
    fig, ax = plt.subplots(figsize=(7, 4.5))
    ax.plot(np.array(assumed)[order], np.array(result['worst_case_loss'])[order], 'o-')
    ax.scatter(result['robust_k'], result['minimax_loss'], zorder=3,
               label=f"Grid minimizer: {result['robust_k']:g}")
    ax.set(xlabel=r'Assumed $\hat{k}$', ylabel='Worst-case objective loss',
           title='Minimax calibration on finite parameter grids')
    ax.legend()
    fig.tight_layout()
    fig.savefig(output/'worst_case_loss.png', dpi=180)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--true-k', nargs='+', type=float, default=DEFAULT_GRID)
    parser.add_argument('--assumed-k', nargs='+', type=float, default=DEFAULT_GRID)
    parser.add_argument('--output-dir', type=Path, default=OUTPUT)
    parser.add_argument('--save-policies', action='store_true')
    parser.add_argument('--quick', action='store_true', help='Small-grid smoke test; not report results')
    args = parser.parse_args()
    output = args.output_dir/'quick' if args.quick else args.output_dir
    output.mkdir(parents=True, exist_ok=True)
    cfg = benchmark_config(np_=21, nt=500, qmax=2, action_step=.02) if args.quick else benchmark_config()
    true = [15.,20.,25.] if args.quick else args.true_k
    assumed = [15.,20.,25.] if args.quick else args.assumed_k
    result = robust_sweep(true, assumed, cfg, output if args.save_policies else None)
    result['quick'] = args.quick
    (output/'robust_k.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    plot_results(result, output)
    print(f"Robust k = {result['robust_k']:g}; worst loss = {result['minimax_loss']:.8f}")
    print(f'Results saved in {output}')


if __name__ == '__main__':
    main()
