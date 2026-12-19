import numpy as np
import ray
import torch

from fedsim.clients.training import TrainingClient
from fedsim.simulation.compute_model import estimate_training_time
from fedsim.simulation.context import SimulationContext
from fedsim.simulation.network_model import estimate_transmission_time
from fedsim.simulation.randomness import RandomStreams


def estimate_fit_duration(
    context: SimulationContext,
    client_id: str,
    server_id: str,
    config: dict,
    dataset_size: int,
    model_size_bytes: int,
    random_streams: RandomStreams,
    *,
    response_size_bytes: int | None = None,
) -> float:
    """Compute virtual download + training + upload duration using client RNG streams."""
    client_spec = context.get_client_spec(client_id)
    server_spec = context.get_server_spec(server_id)
    epochs = int(config.get("epochs", 1))
    model_complexity = float(config.get("model_complexity", 1.0))
    upload_bytes = model_size_bytes if response_size_bytes is None else response_size_bytes

    t_download = estimate_transmission_time(
        sender_spec=server_spec,
        receiver_spec=client_spec,
        network_metrics=server_spec.network_metrics,
        metrics_id=client_id,
        payload_size_bytes=model_size_bytes,
        rng=random_streams.stream("download", server_id),
    )

    t_train = estimate_training_time(
        client_spec=client_spec,
        dataset_size=dataset_size,
        epochs=epochs,
        model_complexity=model_complexity,
        rng=random_streams.stream("training"),
    )

    t_upload = estimate_transmission_time(
        sender_spec=client_spec,
        receiver_spec=server_spec,
        network_metrics=server_spec.network_metrics,
        metrics_id=client_id,
        payload_size_bytes=upload_bytes,
        rng=random_streams.stream("upload", server_id),
    )

    return t_download + t_train + t_upload


class VirtualClient:
    """State of one logical client, owned by a single execution worker."""

    def __init__(
        self,
        client_id: str,
        client_config: dict,
        context: SimulationContext,
        *,
        model=None,
        device: str | torch.device | None = None,
    ):
        self.client_id = client_id
        self.random_streams = RandomStreams(client_config.get("seed"), "client")
        self.context = context
        torch.set_num_threads(1)

        # Loaders and their generators stay local to the owning worker.
        self.inner_client = TrainingClient(
            partition_id=client_config["dataset_partition_id"],
            num_partitions=client_config["total_partitions"],
            dataset_id=client_config.get("dataset_id"),
            seed=client_config.get("seed"),
            partition_seed=context.seed,
            dataset_provider=context.dataset_provider,
            model=model,
            device=device,
        )
        self.current_virtual_time = 0.0

    def handle_event(self, payload: dict, direct_refs=None):
        event_type = payload.get("event_type")
        trigger_time = payload.get("trigger_time")
        data = payload.get("data")

        self.current_virtual_time = trigger_time

        if event_type == "START_FIT":
            return self.fit(data, direct_refs)
        else:
            raise ValueError(f"Unsupported logical client event: {event_type}")

    def fit(self, data: dict, direct_refs: list[np.ndarray]):
        server_id = data["server_id"]
        server_ref = data["server_ref"]
        config = data["config"]

        ctx = self.context
        ref_model_age = config.get("model_age", 0)

        param_arrays = direct_refs
        model_size_bytes = sum(a.nbytes for a in param_arrays)

        fit_res = self.inner_client.fit(parameters=param_arrays, config=config)
        res_arrays = fit_res["parameters"]
        res_size_bytes = sum(a.nbytes for a in res_arrays)

        if "precomputed_duration" in data:
            total_virtual_duration = float(data["precomputed_duration"])
        else:
            total_virtual_duration = estimate_fit_duration(
                context=ctx,
                client_id=self.client_id,
                server_id=server_id,
                config=config,
                dataset_size=fit_res["num_examples"],
                model_size_bytes=model_size_bytes,
                random_streams=self.random_streams,
                response_size_bytes=res_size_bytes,
            )

        metrics = fit_res.get("metrics", {})
        metrics["simulation_duration"] = total_virtual_duration
        metrics["client_id"] = self.client_id
        metrics["ref_model_age"] = ref_model_age

        weights_ref = ray.put(res_arrays)

        return [
            (
                total_virtual_duration,
                server_ref,
                "handle_event",
                {
                    "event_type": "CLIENT_UPDATE",
                    "trigger_time": self.current_virtual_time + total_virtual_duration,
                    "data": {
                        "client_id": self.client_id,
                        "server_id": server_id,
                        "num_examples": fit_res["num_examples"],
                        "metrics": metrics,
                    },
                },
                weights_ref,
            )
        ]
