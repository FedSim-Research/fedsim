from typing import List

import numpy as np
import torch
from torch.utils.data import DataLoader

from fedsim.learning import Net, TensorBatchLoader, load_data, test, train


class TrainingClient:
    def __init__(
        self,
        partition_id: int,
        num_partitions: int,
        dataset_id: str | None = None,
        seed: int | None = None,
        *,
        partition_seed: int | None = None,
        dataset_provider=None,
        model: Net | None = None,
        device: str | torch.device | None = None,
    ):
        self.partition_id = partition_id
        self.num_partitions = num_partitions
        self.seed = seed
        self.partition_seed = partition_seed
        self.dataset_provider = dataset_provider
        if device is None:
            device = "cuda:0" if torch.cuda.is_available() else "cpu"
        self.device = torch.device(device)
        self.dataset_id = dataset_id
        # A serialized worker can reuse its model: every fit/evaluate loads all
        # incoming parameters, and fit creates a fresh optimizer on every call.
        self.net = (Net(seed=seed) if model is None else model).to(self.device)

    def _ensure_data_loaded(self):
        if not hasattr(self, "trainloader"):
            self.trainloader, self.testloader = load_data(
                self.partition_id,
                self.num_partitions,
                seed=self.seed,
                dataset_id=self.dataset_id,
                partition_seed=self.partition_seed,
                dataset_provider=self.dataset_provider,
            )
            if self.device.type == "cuda":
                if isinstance(self.trainloader, TensorBatchLoader):
                    self.trainloader.dataset.to(self.device)
                if isinstance(self.testloader, TensorBatchLoader):
                    self.testloader.dataset.to(self.device)

    def get_parameters(self) -> List[np.ndarray]:
        state_dict = self.net.state_dict()
        return [val.detach().cpu().numpy() for _, val in state_dict.items()]

    def set_parameters(self, parameters: List[np.ndarray]):
        current = list(self.net.state_dict().items())
        if len(parameters) != len(current):
            raise ValueError("client_parameter_count_mismatch")
        tensors = []
        for (name, target), value in zip(current, parameters, strict=True):
            array = np.asarray(value)
            if array.shape != tuple(target.shape):
                raise ValueError(f"client_parameter_shape_mismatch: {name}")
            if not array.flags.writeable:
                array = array.copy()
            tensors.append(torch.from_numpy(array))
        # Validate every shape before copying any values into the shared model.
        non_blocking = self.device.type == "cuda"
        with torch.no_grad():
            for (_, target), tensor in zip(current, tensors, strict=True):
                target.copy_(tensor, non_blocking=non_blocking)

    def fit(self, parameters: List[np.ndarray], config: dict) -> dict:
        self._ensure_data_loaded()
        self.set_parameters(parameters)

        epochs = int(config.get("epochs", 1))
        lr = float(config.get("lr", 0.01))
        batch_size = int(config.get("batch_size", 32))
        if batch_size < 1:
            batch_size = 32

        trainloader = self.trainloader
        if trainloader.batch_size != batch_size:
            if isinstance(trainloader, TensorBatchLoader):
                trainloader = trainloader.with_batch_size(batch_size)
            else:
                trainloader = DataLoader(
                    trainloader.dataset,
                    batch_size=batch_size,
                    shuffle=True,
                    generator=trainloader.generator,
                )

        loss = train(self.net, trainloader, epochs, lr, self.device)

        return {
            "parameters": self.get_parameters(),
            "num_examples": len(trainloader.dataset),
            "metrics": {"train_loss": loss},
        }

    def evaluate(self, parameters: List[np.ndarray], config: dict) -> dict:
        self._ensure_data_loaded()
        self.set_parameters(parameters)
        loss, accuracy = test(self.net, self.testloader, self.device)

        return {
            "loss": loss,
            "num_examples": len(self.testloader.dataset),
            "metrics": {"accuracy": accuracy, "loss": loss},
        }
