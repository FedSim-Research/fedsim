from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import ray
import torch
from datasets import Dataset
from PIL import Image
from torch.utils.data import DataLoader

from fedsim.clients import training
from fedsim.clients.actor import VirtualClient
from fedsim.clients.handle import ClientHandle
from fedsim.learning import (
    Net,
    TensorBatchLoader,
    TensorSplit,
    apply_transforms,
    materialize_hf_split,
)
from fedsim.simulation import execution, gpu_execution, orchestrator
from fedsim.simulation.context import SimulationContext
from fedsim.simulation.gpu_execution import (
    GpuExecutionWorker,
    execution_backend_mode,
    gpu_batch_size_limit,
    train_vmap_batch,
)
from fedsim.specs.client_spec import ClientSpec
from fedsim.specs.network_metrics import Network
from fedsim.specs.performance_metrics import Performance
from fedsim.specs.server_spec import ServerSpec


def _synthetic_hf_dataset(size: int = 15, image_size: tuple[int, int] = (32, 32)):
    return Dataset.from_dict(
        {
            "sample_id": list(range(size)),
            "img": [
                Image.new("RGB", image_size, ((index * 17) % 256, (index * 31) % 256, 40))
                for index in range(size)
            ],
            "label": [index % 10 for index in range(size)],
        }
    )


@pytest.mark.parametrize("image_size", [(32, 32), (28, 28)])
def test_tensor_batch_loader_matches_dataloader_batches_and_generator_state(image_size):
    raw = _synthetic_hf_dataset(size=11, image_size=image_size)
    ref_gen = torch.Generator().manual_seed(123)
    fast_gen = torch.Generator().manual_seed(123)

    ref_loader = DataLoader(
        raw.with_transform(apply_transforms), batch_size=4, shuffle=True, generator=ref_gen
    )
    fast_loader = TensorBatchLoader(
        materialize_hf_split(raw), batch_size=4, shuffle=True, generator=fast_gen
    )

    assert len(fast_loader) == len(ref_loader) == 3
    for _ in range(2):
        ref_batches = list(ref_loader)
        fast_batches = list(fast_loader)
        assert len(fast_batches) == len(ref_batches)
        for fast_batch, ref_batch in zip(fast_batches, ref_batches, strict=True):
            torch.testing.assert_close(fast_batch["img"], ref_batch["img"], rtol=0, atol=0)
            assert torch.equal(fast_batch["label"], ref_batch["label"])
            assert torch.equal(fast_batch["sample_id"], ref_batch["sample_id"])
    assert torch.equal(fast_gen.get_state(), ref_gen.get_state())


@pytest.mark.parametrize("shared_initial", [True, False])
def test_vmap_batch_training_matches_independent_training_clients(monkeypatch, shared_initial):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    device = torch.device("cpu")
    client_sizes = [10, 7, 13]
    lrs = [0.01, 0.01, 0.01] if shared_initial else [0.01, 0.005, 0.02]
    epochs_list = [2, 2, 2] if shared_initial else [1, 2, 1]
    batch_size = 4

    base_params = [v.detach().cpu().numpy().copy() for v in Net(seed=42).state_dict().values()]
    if shared_initial:
        initial_params_list = [base_params for _ in client_sizes]
    else:
        initial_params_list = [
            [v.detach().cpu().numpy().copy() for v in Net(seed=10 + idx).state_dict().values()]
            for idx in range(len(client_sizes))
        ]

    images_list = []
    labels_list = []
    ref_results = []
    vmap_generators = []
    ref_generators = []

    for idx, count in enumerate(client_sizes):
        data_gen = torch.Generator().manual_seed(500 + idx)
        imgs = torch.randn((count, 3, 32, 32), generator=data_gen)
        lbls = torch.randint(0, 10, (count,), generator=data_gen)
        images_list.append(imgs)
        labels_list.append(lbls)

        ref_gen = torch.Generator().manual_seed(900 + idx)
        vmap_gen = torch.Generator().manual_seed(900 + idx)
        ref_generators.append(ref_gen)
        vmap_generators.append(vmap_gen)

        split = TensorSplit(imgs.clone(), lbls.clone(), label_key="label")
        ref_loader = TensorBatchLoader(
            split, batch_size=batch_size, shuffle=True, generator=ref_gen
        )
        client = training.TrainingClient(idx, len(client_sizes), seed=900 + idx)
        client.trainloader = ref_loader
        client.testloader = ref_loader
        ref_results.append(
            client.fit(
                initial_params_list[idx],
                {"epochs": epochs_list[idx], "lr": lrs[idx], "batch_size": batch_size},
            )
        )

    template = Net(seed=42).to(device)
    vmap_params, vmap_losses = train_vmap_batch(
        template,
        initial_params_list,
        images_list,
        labels_list,
        vmap_generators,
        epochs_list,
        lrs,
        batch_size,
        device,
    )

    for idx, ref in enumerate(ref_results):
        assert vmap_losses[idx] == pytest.approx(ref["metrics"]["train_loss"], rel=1e-4, abs=1e-5)
        for observed, expected in zip(vmap_params[idx], ref["parameters"], strict=True):
            np.testing.assert_allclose(observed, expected, rtol=1e-4, atol=1e-5)
        assert torch.equal(vmap_generators[idx].get_state(), ref_generators[idx].get_state())


def test_gpu_worker_call_batch_deduplicates_shared_refs_and_releases_clients(monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    clients = {
        f"c{i}": ClientSpec(f"c{i}", f"c{i}", Performance(500, 0.0), 100, 100) for i in range(3)
    }
    links = {cid: Network(10, 0, 0.0, 0.0) for cid in clients}
    server = ServerSpec("s0", "s0", Performance(1000, 0.0), links, 100, 100)
    context = SimulationContext(None, clients, {"s0": server}, seed=42)

    def fake_load_data(partition_id, num_partitions, seed=None, **kwargs):
        gen = torch.Generator().manual_seed(200 + partition_id)
        imgs = torch.randn((8, 3, 32, 32), generator=gen)
        lbls = torch.randint(0, 10, (8,), generator=gen)
        split = TensorSplit(imgs, lbls)
        loader = TensorBatchLoader(
            split, batch_size=32, shuffle=True, generator=torch.Generator().manual_seed(seed)
        )
        return loader, loader

    monkeypatch.setattr(training, "load_data", fake_load_data)
    monkeypatch.setattr(ray, "put", lambda arrays: [arr.copy() for arr in arrays])

    worker = GpuExecutionWorker.__ray_metadata__.modified_class(max_batch_clients=2)
    assert not worker.ready()
    initial_weights = [v.detach().cpu().numpy().copy() for v in Net(seed=42).state_dict().values()]
    handles = [
        ClientHandle(
            context.execution_id,
            f"c{i}",
            {"dataset_partition_id": i, "total_partitions": 3, "seed": 42 + i},
            context,
        )
        for i in range(3)
    ]
    requests = [
        (
            handle,
            {
                "event_type": "START_FIT",
                "trigger_time": 0.0,
                "data": {
                    "server_id": "s0",
                    "server_ref": "srv",
                    "config": {"epochs": 1, "lr": 0.01, "batch_size": 4, "model_age": 0},
                },
            },
            initial_weights,
        )
        for handle in handles
    ]

    results = worker.call_batch(requests)
    assert len(results) == 3
    for i, item in enumerate(results):
        assert len(item) == 1
        delay, target, method, payload, weights = item[0]
        assert delay > 0
        assert target == "srv"
        assert method == "handle_event"
        assert payload["data"]["client_id"] == f"c{i}"
        assert payload["data"]["num_examples"] == 8
        assert len(weights) == len(initial_weights)

    assert len(worker._clients) == 3
    worker.release_clients(context.execution_id)
    assert worker._clients == {}
    assert worker._contexts == {}


@pytest.mark.parametrize("event_order", ["completion", "parent"])
def test_orchestrator_lookahead_matches_baseline_and_batches_desynchronized_clients(
    monkeypatch, event_order
):
    monkeypatch.setenv("FEDSIM_EVENT_LOG", "off")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)

    def run_scenario(lookahead_on: bool, use_batch_pool: bool):
        monkeypatch.setenv("FEDSIM_LOOKAHEAD", "on" if lookahead_on else "off")
        clients = {
            f"c{i}": ClientSpec(
                f"c{i}", f"c{i}", Performance(50 + i * 25, 0.05), 50 + i * 10, 50 + i * 10
            )
            for i in range(4)
        }
        links = {cid: Network(10 + i * 5, 1.0, 0.0, 0.0) for i, cid in enumerate(clients)}
        server_spec = ServerSpec("s0", "s0", Performance(1000, 0.0), links, 100, 100)
        context = SimulationContext(None, clients, {"s0": server_spec}, seed=7)

        initial_weights = [np.zeros(1024, dtype=np.float32)]
        handles = {
            f"c{i}": ClientHandle(
                context.execution_id,
                f"c{i}",
                {"dataset_partition_id": i, "total_partitions": 4, "seed": 7 + i},
                context,
            )
            for i in range(4)
        }

        # Lightweight deterministic VirtualClients without PyTorch training overhead.
        vc_map = {}
        for cid, handle in handles.items():
            inner = Mock()
            inner.fit.side_effect = lambda parameters, config, idx=int(cid[1:]): {
                "parameters": [parameters[0] + (idx + 1) * 0.1],
                "num_examples": 20,
                "metrics": {"train_loss": 0.5},
            }
            monkeypatch.setattr("fedsim.clients.actor.TrainingClient", Mock(return_value=inner))
            vc_map[cid] = VirtualClient(cid, handle.client_config, context)

        monkeypatch.setattr(ray, "put", lambda arrs: [a.copy() for a in arrs])

        server_weights = [initial_weights[0].copy()]
        server_updates = []
        fit_calls = 0
        batch_sizes_seen = []

        class FakeServer:
            def handle_event_remote(self, payload, direct_refs=None):
                nonlocal server_weights
                data = payload["data"]
                cid = data["client_id"]
                server_updates.append((round(payload["trigger_time"], 9), cid))
                server_weights = [0.5 * server_weights[0] + 0.5 * direct_refs[0]]
                return (
                    "srv-fut",
                    [
                        (
                            0.0,
                            handles[cid],
                            "handle_event",
                            {
                                "event_type": "START_FIT",
                                "trigger_time": payload["trigger_time"],
                                "data": {
                                    "server_id": "s0",
                                    "server_ref": server_actor,
                                    "config": {
                                        "epochs": 1,
                                        "lr": 0.01,
                                        "model_age": len(server_updates),
                                    },
                                },
                            },
                            [server_weights[0].copy()],
                        )
                    ],
                )

        fake_server = FakeServer()
        future_results = {}
        future_seq = 0

        def wrap_result(value):
            nonlocal future_seq
            future_seq += 1
            key = f"fut-{future_seq}"
            future_results[key] = value
            return key

        server_actor = SimpleNamespace(
            handle_event=SimpleNamespace(
                remote=lambda payload, direct_refs=None: wrap_result(
                    fake_server.handle_event_remote(payload, direct_refs)[1]
                )
            )
        )

        def pool_call(actor, method, args, kwargs):
            nonlocal fit_calls
            fit_calls += 1
            return wrap_result(vc_map[actor.client_id].handle_event(*args, **kwargs))

        def pool_call_batch(requests):
            nonlocal fit_calls
            fit_calls += len(requests)
            batch_sizes_seen.append(len(requests))
            return wrap_result(
                [
                    vc_map[handle.client_id].handle_event(pld, direct_refs=rfs)
                    for handle, pld, rfs in requests
                ]
            )

        if use_batch_pool:
            pool = SimpleNamespace(
                call=SimpleNamespace(remote=pool_call),
                call_batch=SimpleNamespace(remote=pool_call_batch),
            )
        else:
            pool = SimpleNamespace(call=SimpleNamespace(remote=pool_call))

        monkeypatch.setattr(orchestrator.ray, "wait", lambda refs, **kw: ([refs[0]], refs[1:]))
        monkeypatch.setattr(orchestrator.ray, "get", lambda ref: future_results[ref])

        kernel = orchestrator.SimulationOrchestrator.__ray_metadata__.modified_class(
            cpu_pool=pool, event_order=event_order
        )
        for cid, handle in handles.items():
            kernel.add_event(
                0.0,
                handle,
                "handle_event",
                {
                    "event_type": "START_FIT",
                    "trigger_time": 0.0,
                    "data": {
                        "server_id": "s0",
                        "server_ref": server_actor,
                        "config": {"epochs": 1, "lr": 0.01, "model_age": 0},
                    },
                },
                [initial_weights[0].copy()],
            )

        kernel.run_until(1.5)
        return (
            kernel.get_execution_summary(),
            server_updates,
            server_weights[0],
            fit_calls,
            batch_sizes_seen,
        )

    base_summary, base_updates, base_weights, base_fits, _ = run_scenario(False, False)
    la_summary, la_updates, la_weights, la_fits, _ = run_scenario(True, False)
    gpu_summary, gpu_updates, gpu_weights, gpu_fits, gpu_batches = run_scenario(True, True)

    assert la_summary["order_sha256"] == base_summary["order_sha256"]
    assert gpu_summary["order_sha256"] == base_summary["order_sha256"]
    assert la_updates == base_updates
    assert gpu_updates == base_updates
    np.testing.assert_allclose(la_weights, base_weights, rtol=1e-6, atol=1e-6)
    np.testing.assert_allclose(gpu_weights, base_weights, rtol=1e-6, atol=1e-6)
    # Lookahead avoids running tail START_FITs whose updates would arrive past target_time.
    assert la_fits < base_fits
    assert gpu_fits == la_fits
    # Batched GPU pool should execute multiple desynchronized clients per call_batch.
    assert any(size > 1 for size in gpu_batches[1:])


@pytest.mark.parametrize(
    "mode, requested, available, worker, evaluator",
    [
        ("auto", 1.0, 1.0, 0.5, 0.1),
        ("auto", 0.04, 1.0, 0.02, 0.02),
        ("auto", 1.0, 0.04, 0.02, 0.02),
        ("gpu", 0.0, 0.5, 0.25, 0.1),
    ],
)
def test_gpu_worker_and_evaluator_fit_the_budget(
    monkeypatch, mode, requested, available, worker, evaluator
):
    monkeypatch.setenv("FEDSIM_EXECUTION_BACKEND", mode)
    monkeypatch.setattr(ray, "available_resources", lambda: {"GPU": available})
    monkeypatch.setattr(ray, "get_actor", Mock(side_effect=ValueError("missing")))
    monkeypatch.setattr(ray, "get", Mock(return_value=1))
    factory = Mock()
    monkeypatch.setattr(gpu_execution.GpuExecutionPool, "options", factory)

    pool, options = execution.select_execution_pool(requested)

    factory.return_value.remote.assert_called_once_with(worker)
    assert pool is factory.return_value.remote.return_value
    assert options == {"num_gpus": evaluator}


def test_gpu_reservation_without_cuda_fails_and_releases_pool(monkeypatch):
    pool = Mock()
    monkeypatch.setattr(ray, "get_actor", Mock(return_value=pool))
    monkeypatch.setattr(ray, "get", Mock(side_effect=[0, None]))
    kill = Mock()
    monkeypatch.setattr(ray, "kill", kill)
    with pytest.raises(RuntimeError, match="cannot use CUDA"):
        gpu_execution.get_gpu_execution_pool(1.0)
    pool.close.remote.assert_called_once_with()
    kill.assert_called_once_with(pool, no_restart=True)


@pytest.mark.parametrize("mode, budget", [("auto", None), ("auto", 0.0), ("cpu", 1.0)])
def test_cpu_selection_does_not_require_gpu_probe(monkeypatch, mode, budget):
    monkeypatch.setenv("FEDSIM_EXECUTION_BACKEND", mode)
    probe = Mock()
    monkeypatch.setattr(ray, "available_resources", probe)
    monkeypatch.setattr(execution, "get_cpu_execution_pool", lambda: "cpu")
    assert execution.select_execution_pool(budget) == ("cpu", {})
    probe.assert_not_called()


def test_missing_gpu_only_allows_fallback_in_auto_mode(monkeypatch):
    monkeypatch.setattr(ray, "available_resources", lambda: {})
    monkeypatch.setattr(execution, "get_cpu_execution_pool", lambda: "cpu")
    monkeypatch.setenv("FEDSIM_EXECUTION_BACKEND", "auto")
    assert execution.select_execution_pool(1.0) == ("cpu", {})
    monkeypatch.setenv("FEDSIM_EXECUTION_BACKEND", "gpu")
    with pytest.raises(ValueError, match="fedsim_requires_available_gpu"):
        execution.select_execution_pool(1.0)


@pytest.mark.parametrize("value", ["invalid", "tpu", ""])
def test_invalid_execution_backend_mode_is_rejected(monkeypatch, value):
    monkeypatch.setenv("FEDSIM_EXECUTION_BACKEND", value)
    with pytest.raises(ValueError, match="fedsim_invalid_execution_backend"):
        execution_backend_mode()


@pytest.mark.parametrize("value", ["0", "-4", "abc"])
def test_invalid_gpu_batch_size_is_rejected(monkeypatch, value):
    monkeypatch.setenv("FEDSIM_GPU_BATCH_SIZE", value)
    with pytest.raises(ValueError, match="fedsim_invalid_gpu_batch_size"):
        gpu_batch_size_limit()
