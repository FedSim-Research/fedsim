"""Execution policy shared by HierFL and Spyker."""

import logging

import ray

from fedsim.simulation.cpu_execution import get_cpu_execution_pool
from fedsim.simulation.gpu_execution import execution_backend_mode, get_gpu_execution_pool

_logger = logging.getLogger(__name__)


def select_execution_pool(gpu_budget: float | None):
    """Return the client pool and Ray options for the run's periodic evaluator."""
    mode = execution_backend_mode()
    requested = float(gpu_budget or 0.0)
    if mode == "cpu" or (mode == "auto" and requested <= 0):
        return get_cpu_execution_pool(), {}

    available = float(ray.available_resources().get("GPU", 0.0))
    # An explicit GPU override without a positive budget uses the available capacity.
    budget = min(requested, available) if requested > 0 else available
    if budget <= 1e-3:
        if mode == "gpu":
            raise ValueError("fedsim_requires_available_gpu: insufficient GPU capacity")
        _logger.warning("Insufficient GPU capacity for this run, using CPU workers")
        return get_cpu_execution_pool(), {}

    # The worker reserves up to half the budget. A small allocation must still
    # leave room for the evaluator, which runs in its own Ray actor.
    evaluator_gpus = min(budget / 2, 0.1, max(0.05, budget * 0.2))
    _logger.info("GPU execution budget=%s, evaluator_gpus=%s", budget, evaluator_gpus)
    return get_gpu_execution_pool(gpu_budget=budget), {"num_gpus": evaluator_gpus}
