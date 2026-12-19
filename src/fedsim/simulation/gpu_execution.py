"""Single-worker GPU execution pool with VRAM-resident datasets and vmap batching."""

import asyncio
import logging
import os
import threading
from collections import defaultdict
from typing import Any

import numpy as np
import ray
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.func import functional_call, grad_and_value, vmap

from fedsim.clients.actor import VirtualClient, estimate_fit_duration
from fedsim.clients.handle import ClientHandle
from fedsim.learning import Net, TensorBatchLoader, random_permutation

GPU_POOL_NAME = "fedsim-gpu-execution-v1"
_pool_lock = threading.Lock()
_STARTUP_TIMEOUT = 30
_DEFAULT_GPU_BATCH_SIZE = 16
_logger = logging.getLogger(__name__)


def execution_backend_mode() -> str:
    """Return configured execution backend mode: 'auto', 'gpu', or 'cpu'."""
    value = os.environ.get("FEDSIM_EXECUTION_BACKEND", "auto").strip().lower()
    if value not in {"auto", "gpu", "cpu"}:
        raise ValueError("fedsim_invalid_execution_backend")
    return value


def gpu_batch_size_limit() -> int:
    """Return maximum number of clients stacked into one vmap GPU step."""
    value = os.environ.get("FEDSIM_GPU_BATCH_SIZE")
    if value is None:
        return _DEFAULT_GPU_BATCH_SIZE
    try:
        limit = int(value)
    except ValueError:
        raise ValueError("fedsim_invalid_gpu_batch_size") from None
    if limit < 1:
        raise ValueError("fedsim_invalid_gpu_batch_size")
    return limit


def gpu_compile_enabled() -> bool:
    return os.environ.get("FEDSIM_GPU_COMPILE", "off").strip().lower() == "on"


def _build_vmap_step(template_net: nn.Module):
    """Build a functional vmap(grad_and_value) step over K independent client models."""

    def _single_client_loss(params, images, labels, mask):
        logits = functional_call(template_net, params, (images,))
        per_example = F.cross_entropy(logits, labels, reduction="none")
        denom = mask.sum().clamp(min=1.0)
        return (per_example * mask).sum() / denom

    step_fn = vmap(grad_and_value(_single_client_loss), in_dims=(0, 0, 0, 0))
    if gpu_compile_enabled():
        try:
            return torch.compile(step_fn, mode="reduce-overhead")
        except Exception:
            _logger.warning("torch.compile unavailable for vmap step; using eager vmap")
    return step_fn


def train_vmap_batch(
    template_net: nn.Module,
    initial_params_list: list[list[np.ndarray]],
    images_list: list[torch.Tensor],
    labels_list: list[torch.Tensor],
    generators: list[torch.Generator | None],
    epochs_list: list[int],
    lrs: list[float],
    batch_size: int,
    device: torch.device,
    *,
    momentum: float = 0.9,
    weight_decay: float = 1e-4,
    vmap_fn=None,
) -> tuple[list[list[np.ndarray]], list[float]]:
    """Train K independent clients simultaneously in fused vmap CUDA/CPU kernels.

    Matches torch.optim.SGD(lr=lr_k, momentum=0.9, weight_decay=1e-4) mathematically,
    including per-client starting weights, per-client learning rates, partial last
    batches, and uneven partition sizes or epoch counts.
    """
    k_count = len(initial_params_list)
    if k_count < 1:
        return [], []
    if batch_size < 1:
        batch_size = 32

    param_items = list(template_net.named_parameters())
    param_names = [name for name, _ in param_items]
    expected_count = len(param_items)

    for k in range(k_count):
        if int(labels_list[k].shape[0]) == 0 or epochs_list[k] < 1:
            raise ValueError("training_requires_examples")
        params = initial_params_list[k]
        if len(params) != expected_count:
            raise ValueError("client_parameter_count_mismatch")
        for (name, target), value in zip(param_items, params, strict=True):
            if np.asarray(value).shape != tuple(target.shape):
                raise ValueError(f"client_parameter_shape_mismatch: {name}")

    # Fast path when all clients share identical initial weights (e.g., HierFL):
    # copy weights to GPU once and broadcast inside VRAM.
    shared_initial = all(params is initial_params_list[0] for params in initial_params_list)
    stacked_params: dict[str, torch.Tensor] = {}
    if shared_initial:
        for (name, target), value in zip(param_items, initial_params_list[0], strict=True):
            array = np.asarray(value)
            if not array.flags.writeable:
                array = array.copy()
            base = torch.from_numpy(array).to(device=device, dtype=target.dtype)
            stacked_params[name] = base.unsqueeze(0).expand(k_count, *base.shape).clone()
    else:
        for index, (name, target) in enumerate(param_items):
            stacked_np = np.stack(
                [np.asarray(params[index]) for params in initial_params_list], axis=0
            )
            stacked_params[name] = torch.from_numpy(stacked_np).to(
                device=device, dtype=target.dtype
            )

    # Concatenate VRAM-resident client partitions so each step gathers all K*B
    # examples with one vectorized indexing kernel.
    gpu_images = [
        imgs if imgs.device == device else imgs.to(device, non_blocking=device.type == "cuda")
        for imgs in images_list
    ]
    gpu_labels = [
        lbls if lbls.device == device else lbls.to(device, non_blocking=device.type == "cuda")
        for lbls in labels_list
    ]
    all_images = torch.cat(gpu_images, dim=0)
    all_labels = torch.cat(gpu_labels, dim=0)

    offsets = []
    running_offset = 0
    for lbls in gpu_labels:
        offsets.append(running_offset)
        running_offset += int(lbls.shape[0])

    # Advance each client's CPU shuffle generator identically to TensorBatchLoader.
    client_steps: list[list[torch.Tensor]] = []
    total_examples: list[int] = []
    for k in range(k_count):
        n_k = int(gpu_labels[k].shape[0])
        gen_k = generators[k]
        steps_k: list[torch.Tensor] = []
        for _ in range(epochs_list[k]):
            perm = random_permutation(n_k, gen_k)
            for start in range(0, n_k, batch_size):
                steps_k.append(perm[start : start + batch_size])
        client_steps.append(steps_k)
        total_examples.append(n_k * epochs_list[k])

    max_steps = max(len(steps) for steps in client_steps)
    step_indices = torch.zeros((max_steps, k_count, batch_size), dtype=torch.long)
    step_masks = torch.zeros((max_steps, k_count, batch_size), dtype=torch.float32)
    step_active = torch.zeros((max_steps, k_count), dtype=torch.bool)
    for k, steps_k in enumerate(client_steps):
        offset = offsets[k]
        for step_idx, idx in enumerate(steps_k):
            count = int(idx.shape[0])
            step_indices[step_idx, k, :count] = idx + offset
            if count < batch_size:
                step_indices[step_idx, k, count:] = offset
            step_masks[step_idx, k, :count] = 1.0
            step_active[step_idx, k] = True

    step_all_active = step_active.all(dim=1).tolist()
    non_blocking = device.type == "cuda"
    step_indices_dev = step_indices.to(device, non_blocking=non_blocking)
    step_masks_dev = step_masks.to(device, non_blocking=non_blocking)
    step_active_dev = step_active.to(device, non_blocking=non_blocking)
    step_counts_dev = step_masks_dev.sum(dim=2).to(torch.float64)

    momentum_bufs = {name: torch.zeros_like(param) for name, param in stacked_params.items()}
    uniform_lr = all(lr == lrs[0] for lr in lrs)
    scalar_lr = float(lrs[0])
    lrs_tensor = torch.tensor(lrs, dtype=torch.float32, device=device)
    lr_views = {
        name: lrs_tensor.view(k_count, *([1] * (param.ndim - 1)))
        for name, param in stacked_params.items()
    }
    running_losses = torch.zeros((k_count,), dtype=torch.float64, device=device)

    step_grad_and_value = _build_vmap_step(template_net) if vmap_fn is None else vmap_fn
    template_net.train()

    for step_idx in range(max_steps):
        idx = step_indices_dev[step_idx]
        mask = step_masks_dev[step_idx]
        batch_imgs = all_images[idx]
        batch_lbls = all_labels[idx]
        grads, step_losses = step_grad_and_value(stacked_params, batch_imgs, batch_lbls, mask)
        with torch.no_grad():
            running_losses += step_losses.detach().to(torch.float64) * step_counts_dev[step_idx]
            if step_all_active[step_idx]:
                p_list = [stacked_params[name] for name in param_names]
                g_list = [grads[name] for name in param_names]
                b_list = [momentum_bufs[name] for name in param_names]
                if weight_decay != 0.0:
                    d_p_list = torch._foreach_add(g_list, p_list, alpha=weight_decay)
                else:
                    d_p_list = g_list
                torch._foreach_mul_(b_list, momentum)
                torch._foreach_add_(b_list, d_p_list)
                if uniform_lr:
                    torch._foreach_add_(p_list, b_list, alpha=-scalar_lr)
                else:
                    for name, p, buf in zip(param_names, p_list, b_list, strict=True):
                        p.sub_(buf * lr_views[name])
            else:
                active_k = step_active_dev[step_idx]
                for name in param_names:
                    p = stacked_params[name]
                    g = grads[name]
                    d_p = g.add(p, alpha=weight_decay) if weight_decay != 0.0 else g
                    buf = momentum_bufs[name]
                    active_view = active_k.view(k_count, *([1] * (p.ndim - 1)))
                    new_buf = buf * momentum + d_p
                    buf.copy_(torch.where(active_view, new_buf, buf))
                    p.copy_(torch.where(active_view, p - buf * lr_views[name], p))

    losses_cpu = running_losses.detach().cpu().tolist()
    mean_losses = [losses_cpu[k] / total_examples[k] for k in range(k_count)]
    param_arrays_cpu = [stacked_params[name].detach().cpu().numpy() for name in param_names]
    updated_params_list = [[array[k].copy() for array in param_arrays_cpu] for k in range(k_count)]
    return updated_params_list, mean_losses


def _configure_cuda_backend() -> None:
    """Enable fast cuDNN kernel autotuning and TF32 matmul/conv on CUDA workers."""
    cudnn = getattr(torch.backends, "cudnn", None)
    if cudnn is not None:
        cudnn.benchmark = True
        cudnn.allow_tf32 = True
    cuda_backends = getattr(torch.backends, "cuda", None)
    if cuda_backends is not None:
        cuda_backends.matmul.allow_tf32 = True


@ray.remote(num_cpus=1)
class GpuExecutionWorker:
    """Execute logical clients on a single dedicated GPU process with vmap batching."""

    def __init__(self, max_batch_clients: int | None = None):
        self._clients: dict[tuple[str, str], VirtualClient] = {}
        self._contexts: dict[str, Any] = {}
        self._device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
        if self._device.type == "cuda":
            _configure_cuda_backend()
        self._model = Net().to(self._device)
        self._vmap_fn = _build_vmap_step(self._model)
        self._max_batch_clients = (
            gpu_batch_size_limit() if max_batch_clients is None else int(max_batch_clients)
        )

    def ready(self) -> bool:
        # A GPU reservation in Ray does not guarantee a CUDA-enabled PyTorch build.
        return self._device.type == "cuda"

    def _get_or_create_client(self, handle: ClientHandle) -> VirtualClient:
        key = (handle.execution_id, handle.client_id)
        if key not in self._clients:
            if handle.execution_id not in self._contexts:
                context = (
                    ray.get(handle.context_ref)
                    if isinstance(handle.context_ref, ray.ObjectRef)
                    else handle.context_ref
                )
                if context.execution_id != handle.execution_id:
                    raise ValueError("Client execution identity does not match its context")
                self._contexts[handle.execution_id] = context
            client = VirtualClient(
                handle.client_id,
                handle.client_config,
                self._contexts[handle.execution_id],
                model=self._model,
                device=self._device,
            )
            self._clients[key] = client
        return self._clients[key]

    def call(self, actor, method, args, kwargs):
        if isinstance(actor, ClientHandle):
            if method != "handle_event":
                raise ValueError("Unsupported logical client method")
            client = self._get_or_create_client(actor)
            kwargs = dict(kwargs)
            if isinstance(kwargs.get("direct_refs"), ray.ObjectRef):
                kwargs["direct_refs"] = ray.get(kwargs["direct_refs"])
            return client.handle_event(*args, **kwargs)
        return ray.get(getattr(actor, method).remote(*args, **kwargs))

    def call_batch(self, requests: list[tuple[ClientHandle, dict, Any]]) -> list[list[tuple]]:
        """Execute a batch of START_FIT requests, vectorizing compatible groups via vmap."""
        if not requests:
            return []

        # Deduplicate Ray ObjectRefs so shared server weights (e.g., HierFL) are fetched once.
        ref_cache: dict[Any, list[np.ndarray]] = {}
        resolved_params: list[list[np.ndarray]] = []
        clients: list[VirtualClient] = []
        for handle, _, direct_refs in requests:
            clients.append(self._get_or_create_client(handle))
            if isinstance(direct_refs, ray.ObjectRef):
                if direct_refs not in ref_cache:
                    ref_cache[direct_refs] = ray.get(direct_refs)
                resolved_params.append(ref_cache[direct_refs])
            else:
                resolved_params.append(direct_refs)

        results: list[list[tuple] | None] = [None] * len(requests)
        vmap_groups: dict[int, list[int]] = defaultdict(list)

        for idx, ((_, payload, _), client) in enumerate(zip(requests, clients, strict=True)):
            if payload.get("event_type") != "START_FIT":
                results[idx] = client.handle_event(payload, direct_refs=resolved_params[idx])
                continue
            client.inner_client._ensure_data_loaded()
            if not isinstance(client.inner_client.trainloader, TensorBatchLoader):
                results[idx] = client.handle_event(payload, direct_refs=resolved_params[idx])
                continue
            config = payload["data"]["config"]
            batch_size = int(config.get("batch_size", 32))
            if batch_size < 1:
                batch_size = 32
            vmap_groups[batch_size].append(idx)

        for batch_size, group_indices in vmap_groups.items():
            for start in range(0, len(group_indices), self._max_batch_clients):
                chunk = group_indices[start : start + self._max_batch_clients]
                if len(chunk) == 1:
                    idx = chunk[0]
                    _, payload, _ = requests[idx]
                    results[idx] = clients[idx].handle_event(
                        payload, direct_refs=resolved_params[idx]
                    )
                    continue

                chunk_clients = [clients[idx] for idx in chunk]
                chunk_payloads = [requests[idx][1] for idx in chunk]
                chunk_params = [resolved_params[idx] for idx in chunk]
                images_list = [c.inner_client.trainloader.dataset.images for c in chunk_clients]
                labels_list = [c.inner_client.trainloader.dataset.labels for c in chunk_clients]
                generators = [c.inner_client.trainloader.generator for c in chunk_clients]
                epochs_list = [int(p["data"]["config"].get("epochs", 1)) for p in chunk_payloads]
                lrs = [float(p["data"]["config"].get("lr", 0.01)) for p in chunk_payloads]

                updated_list, losses = train_vmap_batch(
                    self._model,
                    chunk_params,
                    images_list,
                    labels_list,
                    generators,
                    epochs_list,
                    lrs,
                    batch_size,
                    self._device,
                    vmap_fn=self._vmap_fn,
                )

                for local_idx, req_idx in enumerate(chunk):
                    client = chunk_clients[local_idx]
                    payload = chunk_payloads[local_idx]
                    data = payload["data"]
                    trigger_time = payload.get("trigger_time", 0.0)
                    client.current_virtual_time = trigger_time
                    server_id = data["server_id"]
                    server_ref = data["server_ref"]
                    config = data["config"]
                    num_examples = int(labels_list[local_idx].shape[0])
                    res_arrays = updated_list[local_idx]

                    if "precomputed_duration" in data:
                        total_virtual_duration = float(data["precomputed_duration"])
                    else:
                        model_bytes = sum(a.nbytes for a in chunk_params[local_idx])
                        res_bytes = sum(a.nbytes for a in res_arrays)
                        total_virtual_duration = estimate_fit_duration(
                            context=client.context,
                            client_id=client.client_id,
                            server_id=server_id,
                            config=config,
                            dataset_size=num_examples,
                            model_size_bytes=model_bytes,
                            random_streams=client.random_streams,
                            response_size_bytes=res_bytes,
                        )

                    metrics = {
                        "train_loss": losses[local_idx],
                        "simulation_duration": total_virtual_duration,
                        "client_id": client.client_id,
                        "ref_model_age": config.get("model_age", 0),
                    }
                    weights_ref = ray.put(res_arrays)
                    results[req_idx] = [
                        (
                            total_virtual_duration,
                            server_ref,
                            "handle_event",
                            {
                                "event_type": "CLIENT_UPDATE",
                                "trigger_time": trigger_time + total_virtual_duration,
                                "data": {
                                    "client_id": client.client_id,
                                    "server_id": server_id,
                                    "num_examples": num_examples,
                                    "metrics": metrics,
                                },
                            },
                            weights_ref,
                        )
                    ]

        return [item if item is not None else [] for item in results]

    def release_clients(self, execution_id: str):
        self._clients = {
            key: client for key, client in self._clients.items() if key[0] != execution_id
        }
        self._contexts.pop(execution_id, None)
        if self._device.type == "cuda":
            torch.cuda.empty_cache()


@ray.remote(num_cpus=0, num_gpus=0)
class GpuExecutionPool:
    """Named GPU execution pool compatible with CpuExecutionPool plus batched fits."""

    def __init__(self, worker_num_gpus: float):
        if worker_num_gpus <= 0:
            raise ValueError("GPU worker reservation must be positive")
        self._worker = GpuExecutionWorker.options(num_gpus=worker_num_gpus).remote()
        self._lock = asyncio.Lock()
        self._closed_executions: set[str] = set()
        self._ready = False
        self._startup_lock = asyncio.Lock()

    async def ready(self) -> int:
        async with self._startup_lock:
            if not self._ready:
                self._ready = await self._worker.ready.remote()
        return int(self._ready)

    async def call(self, actor, method, args, kwargs):
        async with self._lock:
            if isinstance(actor, ClientHandle) and actor.execution_id in self._closed_executions:
                raise RuntimeError("Client execution has already been released")
            return await self._worker.call.remote(actor, method, args, kwargs)

    async def call_batch(self, requests: list[tuple[ClientHandle, dict, Any]]):
        async with self._lock:
            for handle, _, _ in requests:
                if handle.execution_id in self._closed_executions:
                    raise RuntimeError("Client execution has already been released")
            return await self._worker.call_batch.remote(requests)

    async def release_clients(self, execution_id: str):
        self._closed_executions.add(execution_id)
        async with self._lock:
            await self._worker.release_clients.remote(execution_id)

    def close(self):
        ray.kill(self._worker, no_restart=True)


def get_gpu_execution_pool(gpu_budget: float | None = None):
    """Get one shared GPU execution pool per Ray namespace."""
    with _pool_lock:
        try:
            pool = ray.get_actor(GPU_POOL_NAME)
        except ValueError:
            available_gpu = float(ray.available_resources().get("GPU", 0.0))
            if available_gpu <= 1e-3:
                raise ValueError(
                    "fedsim_requires_available_gpu: at least one available GPU is required"
                ) from None
            # Reserve at most half of one GPU so periodic evaluators can co-locate on 1-GPU hosts.
            requested = available_gpu if gpu_budget is None else min(available_gpu, gpu_budget)
            worker_gpus = min(0.5, requested * 0.5)
            pool = GpuExecutionPool.options(name=GPU_POOL_NAME, get_if_exists=True).remote(
                worker_gpus
            )
        try:
            if not ray.get(pool.ready.remote(), timeout=_STARTUP_TIMEOUT):
                raise RuntimeError(
                    "fedsim_gpu_workers_unavailable: Ray assigned a GPU but the worker "
                    "cannot use CUDA. Check the driver and PyTorch installation."
                )
        except (ray.exceptions.RayError, RuntimeError) as exc:
            try:
                ray.get(pool.close.remote(), timeout=5)
            except ray.exceptions.RayError:
                _logger.exception("Could not close GPU worker after startup failure")
            try:
                ray.kill(pool, no_restart=True)
            except ray.exceptions.RayError:
                _logger.exception("Could not terminate GPU pool after startup failure")
            if not isinstance(exc, ray.exceptions.GetTimeoutError):
                raise
            raise RuntimeError(
                "fedsim_gpu_workers_unavailable: GPU worker could not start within "
                f"{_STARTUP_TIMEOUT} seconds; check the cluster's free GPU capacity"
            ) from exc
        return pool
