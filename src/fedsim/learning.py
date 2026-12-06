"""Model definition, federated data loading, and local PyTorch training."""

# Training/evaluation helpers follow Flower's Apache-2.0 PyTorch quickstart.
# FedSim modifies model architecture, data loading, label handling, and training strategies.
# Source attribution: THIRD_PARTY_NOTICES.md.

import hashlib
import json
import math

import numpy as np
import ray
import torch
import torch.nn as nn
import torch.nn.functional as F
from datasets import DatasetDict
from filelock import FileLock
from flwr_datasets import FederatedDataset
from flwr_datasets.partitioner import IidPartitioner, PathologicalPartitioner
from torchvision.transforms import Compose, Lambda, Normalize, Resize, ToTensor

from fedsim.settings import dataset_cache_dir
from fedsim.simulation.randomness import derive_seed
from fedsim.strategies.client_strategies import get_client_strategy

DEFAULT_DATASET_ID = "uoft-cs/cifar10"


class Net(nn.Module):
    """
    Generalized 3-Conv, 2-FC model with a private CPU initialization generator.
    """

    def __init__(self, num_classes=10, *, seed: int | None = None):
        super(Net, self).__init__()

        # Meta construction avoids consuming PyTorch's process-global generator.
        self.conv1 = nn.Conv2d(3, 32, kernel_size=3, padding=1, device="meta")

        self.conv2 = nn.Conv2d(32, 64, kernel_size=3, padding=1, device="meta")

        self.conv3 = nn.Conv2d(64, 128, kernel_size=3, padding=1, device="meta")

        self.pool = nn.MaxPool2d(2, 2)

        # Adaptive pool ensures that if a dataset is slightly off-size,
        # it is forced to 4x4 before the Linear layers.
        self.adaptive_pool = nn.AdaptiveAvgPool2d((4, 4))

        self.fc1 = nn.Linear(128 * 4 * 4, 256, device="meta")

        # Fully Connected Layer 2 (Output layer)
        self.fc2 = nn.Linear(256, num_classes, device="meta")

        layers = (self.conv1, self.conv2, self.conv3, self.fc1, self.fc2)
        initialized_parameters = {
            id(parameter)
            for layer in layers
            for parameter in (layer.weight, layer.bias)
            if parameter is not None
        }
        # to_empty discards all state. Refuse extensions without an initializer,
        # including buffers such as BatchNorm running statistics.
        if (
            initialized_parameters != {id(parameter) for parameter in self.parameters()}
            or next(self.buffers(), None) is not None
        ):
            raise RuntimeError("net_initialization_requires_complete_parameter_and_buffer_coverage")

        self.to_empty(device="cpu")
        generator = torch.Generator(device="cpu")
        if seed is None:
            generator.seed()
        else:
            generator.manual_seed(int(seed))
        # Match Conv2d/Linear's default initialization, using only our generator.
        for layer in layers:
            nn.init.kaiming_uniform_(layer.weight, a=math.sqrt(5), generator=generator)
            fan_in = layer.weight[0].numel()
            bound = 1 / math.sqrt(fan_in)
            if layer.bias is not None:
                nn.init.uniform_(layer.bias, -bound, bound, generator=generator)

    def forward(self, x):
        # Support Grayscale to RGB conversion for MNIST/Fashion-MNIST
        if x.shape[1] == 1:
            x = x.repeat(1, 3, 1, 1)

        # 3-Conv block with ReLU activations and Pooling
        x = self.pool(F.relu(self.conv1(x)))
        x = self.pool(F.relu(self.conv2(x)))
        x = self.pool(F.relu(self.conv3(x)))

        # Avoid an identity operation for 32x32 inputs. Its CUDA backward has
        # no deterministic implementation on some supported PyTorch versions.
        if x.shape[-2:] != (4, 4):
            x = self.adaptive_pool(x)

        # reshape is zero-copy when contiguous and safe for batched tensors under vmap.
        x = x.reshape(-1, 128 * 4 * 4)

        x = F.relu(self.fc1(x))
        return self.fc2(x)


# Resizes everything to 32x32 to maintain consistency for the CNN
generic_transforms = Compose(
    [
        Resize((32, 32)),
        Lambda(lambda img: img.convert("RGB")),
        ToTensor(),
        Normalize((0.5, 0.5, 0.5), (0.5, 0.5, 0.5)),
    ]
)


PARTITIONING_IID = "iid"
PARTITIONING_LABEL_SKEW = "label-skew"
PARTITIONING_MODES = (PARTITIONING_IID, PARTITIONING_LABEL_SKEW)


def build_partitioner(
    num_partitions: int,
    partitioning: str = PARTITIONING_IID,
    labels_per_client: int | None = None,
    seed: int = 42,
):
    """Return the flwr_datasets partitioner for the requested data distribution."""
    if partitioning == PARTITIONING_IID:
        return IidPartitioner(num_partitions=num_partitions)
    if partitioning == PARTITIONING_LABEL_SKEW:
        if not isinstance(labels_per_client, int) or labels_per_client < 1:
            raise ValueError("dataset_label_skew_requires_positive_labels_per_client")
        return PathologicalPartitioner(
            num_partitions=num_partitions,
            partition_by="label",
            num_classes_per_partition=labels_per_client,
            class_assignment_mode="first-deterministic",
            seed=seed,
        )
    raise ValueError("dataset_unsupported_partitioning")


DEFAULT_LOCAL_HOLDOUT = 0.2


def split_partition(partition, local_holdout: float, seed: int):
    """Split a client partition into train/test; holdout 0 trains on every example."""
    if not 0 <= local_holdout < 1:
        raise ValueError("dataset_invalid_local_holdout")
    if local_holdout == 0:
        return DatasetDict({"train": partition, "test": partition.select([])})
    return partition.train_test_split(test_size=local_holdout, seed=seed)


@ray.remote(num_cpus=0, num_gpus=0)
class DatasetProvider:
    def __init__(
        self,
        dataset_id: str,
        num_partitions: int,
        seed: int,
        partitioning: str = PARTITIONING_IID,
        labels_per_client: int | None = None,
        local_holdout: float = DEFAULT_LOCAL_HOLDOUT,
    ):
        self.num_partitions = num_partitions
        self.seed = seed
        self.local_holdout = local_holdout
        partitioner = build_partitioner(num_partitions, partitioning, labels_per_client, seed)
        self.fds = FederatedDataset(
            dataset=dataset_id,
            partitioners={"train": partitioner},
            shuffle=True,
            seed=seed,
            cache_dir=str(dataset_cache_dir()),
        )
        self.partitions = {}

    def get_partition(self, partition_id: int):
        if not 0 <= partition_id < self.num_partitions:
            raise ValueError("dataset_partition_id_out_of_range")
        if partition_id not in self.partitions:
            part = self.fds.load_partition(partition_id)
            self.partitions[partition_id] = split_partition(
                part, self.local_holdout, derive_seed(self.seed, "data", "split", str(partition_id))
            )
        return self.partitions[partition_id]


def dataset_provider_name(
    dataset_id: str,
    num_partitions: int,
    partition_seed: int,
    job_id: str,
    partitioning: str = PARTITIONING_IID,
    labels_per_client: int | None = None,
    local_holdout: float = DEFAULT_LOCAL_HOLDOUT,
) -> str:
    """Identify a job-local data assignment independently of client shuffle seeds."""
    parts = ["fedsim-iid-v1", dataset_id, num_partitions, partition_seed]
    # Non-default controls extend the key, so default provider names stay unchanged.
    if partitioning != PARTITIONING_IID:
        parts += [partitioning, labels_per_client]
    if local_holdout != DEFAULT_LOCAL_HOLDOUT:
        parts += ["holdout", local_holdout]
    definition = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return f"fedsim-dataset-{job_id}-" + hashlib.sha256(definition.encode("utf-8")).hexdigest()


def get_dataset_provider(
    dataset_id: str | None,
    num_partitions: int,
    partition_seed: int | None = None,
    partitioning: str = PARTITIONING_IID,
    labels_per_client: int | None = None,
    local_holdout: float = DEFAULT_LOCAL_HOLDOUT,
):
    """Create/reuse a job-owned provider; engines call this from the driver."""
    if num_partitions < 1:
        raise ValueError("dataset_requires_positive_partition_count")
    normalized_dataset_id = (dataset_id or "").strip() or DEFAULT_DATASET_ID
    data_seed = 42 if partition_seed is None else int(partition_seed)
    job_id = str(ray.get_runtime_context().get_job_id())
    name = dataset_provider_name(
        normalized_dataset_id,
        num_partitions,
        data_seed,
        job_id,
        partitioning,
        labels_per_client,
        local_holdout,
    )
    return DatasetProvider.options(name=name, get_if_exists=True, lifetime="non_detached").remote(
        normalized_dataset_id,
        num_partitions,
        data_seed,
        partitioning,
        labels_per_client,
        local_holdout,
    )


def preload_dataset(dataset_id: str | None = None):
    """Pre-download the dataset in the backend before engine execution."""

    from datasets import load_dataset

    normalized_dataset_id = (dataset_id or "").strip() or DEFAULT_DATASET_ID
    cache_dir = dataset_cache_dir()
    with FileLock(str(cache_dir / "dataset.lock")):
        print(f"Preloading dataset: {normalized_dataset_id}")
        load_dataset(normalized_dataset_id, cache_dir=str(cache_dir))


def apply_transforms(batch):
    img_key = "img" if "img" in batch else "image"
    # Remove the source alias so the loader does not also collate raw PIL images.
    images = batch.pop(img_key)
    batch["img"] = [generic_transforms(img) for img in images]
    return batch


def _pil_images_to_tensor(images) -> torch.Tensor:
    """Convert PIL images using a fast vectorized path when already 32x32 RGB."""
    image_list = list(images)
    if image_list and all(
        getattr(img, "size", None) == (32, 32) and getattr(img, "mode", None) == "RGB"
        for img in image_list
    ):
        array = np.stack([np.asarray(img, dtype=np.uint8) for img in image_list], axis=0)
        tensor = torch.from_numpy(array).permute(0, 3, 1, 2).contiguous().to(torch.float32)
        tensor.div_(255.0).sub_(0.5).div_(0.5)
        return tensor
    return torch.stack([generic_transforms(img) for img in image_list])


class TensorSplit:
    """Contiguous pre-transformed tensor dataset for zero-PIL training and evaluation."""

    def __init__(
        self,
        images: torch.Tensor,
        labels: torch.Tensor,
        label_key: str = "label",
        extras: dict | None = None,
    ):
        self.images = images
        self.labels = labels
        self.label_key = label_key
        self.extras = extras or {}

    def to(self, device: torch.device | str) -> "TensorSplit":
        target = torch.device(device)
        if self.images.device != target:
            self.images = self.images.to(target, non_blocking=target.type == "cuda")
        if self.labels.device != target:
            self.labels = self.labels.to(target, non_blocking=target.type == "cuda")
        return self

    def __len__(self) -> int:
        return int(self.labels.shape[0])

    def __getitem__(self, index):
        item = {"img": self.images[index], self.label_key: self.labels[index]}
        for key, values in self.extras.items():
            item[key] = values[index]
        return item


def random_permutation(count: int, generator: torch.Generator | None = None) -> torch.Tensor:
    """Match PyTorch DataLoader(shuffle=True, generator=...) order and generator state."""
    if generator is None:
        seed = int(torch.empty((), dtype=torch.int64).random_().item())
        perm_gen = torch.Generator()
        perm_gen.manual_seed(seed)
        return torch.randperm(count, generator=perm_gen)
    # Match _BaseDataLoaderIter._base_seed + RandomSampler.__iter__ exact RNG advancement.
    torch.empty((), dtype=torch.int64).random_(generator=generator)
    perm = torch.randperm(count, generator=generator)
    torch.randperm(count, generator=generator)
    return perm


class TensorBatchLoader:
    """Drop-in DataLoader replacement over pre-materialized tensors."""

    def __init__(
        self,
        dataset: TensorSplit,
        batch_size: int = 32,
        shuffle: bool = False,
        generator: torch.Generator | None = None,
    ):
        self.dataset = dataset
        self.batch_size = batch_size
        self.shuffle = shuffle
        self.generator = generator

    def __len__(self) -> int:
        count = len(self.dataset)
        return (count + self.batch_size - 1) // self.batch_size if count else 0

    def with_batch_size(self, batch_size: int) -> "TensorBatchLoader":
        return TensorBatchLoader(
            self.dataset,
            batch_size=batch_size,
            shuffle=self.shuffle,
            generator=self.generator,
        )

    def __iter__(self):
        count = len(self.dataset)
        if count == 0:
            return
        images = self.dataset.images
        labels = self.dataset.labels
        label_key = self.dataset.label_key
        extras = self.dataset.extras
        if self.shuffle:
            perm = random_permutation(count, self.generator)
            perm_dev = perm.to(images.device) if images.device.type != "cpu" else perm
            for start in range(0, count, self.batch_size):
                idx = perm_dev[start : start + self.batch_size]
                batch = {
                    "img": images.index_select(0, idx),
                    label_key: labels.index_select(0, idx),
                }
                if extras:
                    cpu_idx = perm[start : start + self.batch_size]
                    idx_list = None
                    for key, values in extras.items():
                        if isinstance(values, torch.Tensor):
                            batch[key] = values.index_select(0, cpu_idx)
                        else:
                            if idx_list is None:
                                idx_list = cpu_idx.tolist()
                            batch[key] = [values[i] for i in idx_list]
                yield batch
        else:
            for start in range(0, count, self.batch_size):
                end = start + self.batch_size
                batch = {"img": images[start:end], label_key: labels[start:end]}
                if extras:
                    for key, values in extras.items():
                        batch[key] = values[start:end]
                yield batch


def materialize_hf_split(split) -> TensorSplit:
    """Materialize a deterministic HuggingFace image split once into contiguous tensors."""
    columns = list(split.column_names)
    img_key = "img" if "img" in columns else "image"
    label_key = "label" if "label" in columns else "labels"
    count = len(split)
    if count == 0:
        images = torch.empty((0, 3, 32, 32), dtype=torch.float32)
        labels = torch.empty((0,), dtype=torch.long)
        extras = {
            col: torch.empty((0,), dtype=torch.long)
            for col in columns
            if col not in (img_key, label_key)
        }
        return TensorSplit(images=images, labels=labels, label_key=label_key, extras=extras)

    images = _pil_images_to_tensor(split[img_key])
    labels = torch.tensor(split[label_key], dtype=torch.long)
    extras = {}
    for col in columns:
        if col in (img_key, label_key):
            continue
        values = split[col]
        try:
            extras[col] = torch.tensor(values)
        except (TypeError, ValueError):
            extras[col] = list(values)
    return TensorSplit(images=images, labels=labels, label_key=label_key, extras=extras)


def load_data(
    partition_id: int,
    num_partitions: int,
    seed: int | None = None,
    dataset_id: str | None = None,
    *,
    partition_seed: int | None = None,
    dataset_provider=None,
):
    """Load one shared partition as pre-materialized tensors; seed controls shuffle only."""
    if partition_id < 0 or partition_id >= num_partitions:
        raise ValueError(
            f"partition_id={partition_id} out of range for num_partitions={num_partitions}"
        )

    provider = dataset_provider
    if provider is None:
        provider = get_dataset_provider(dataset_id, num_partitions, partition_seed)
    partition_train_test = ray.get(provider.get_partition.remote(partition_id))

    train_split = materialize_hf_split(partition_train_test["train"])
    test_split = materialize_hf_split(partition_train_test["test"])

    generator = None
    if seed is not None:
        generator = torch.Generator()
        generator.manual_seed(int(seed))

    trainloader = TensorBatchLoader(train_split, batch_size=32, shuffle=True, generator=generator)
    testloader = TensorBatchLoader(test_split, batch_size=32, shuffle=False)

    return trainloader, testloader


def train(net, trainloader, epochs, lr, device, strategy_name="standard"):
    """Train and return mean loss per example processed across all epochs."""
    target_device = torch.device(device)
    first_param = next(net.parameters(), None)
    if first_param is None or first_param.device != target_device:
        net.to(target_device)
    criterion = torch.nn.CrossEntropyLoss().to(target_device)
    optimizer = torch.optim.SGD(net.parameters(), lr=lr, momentum=0.9, weight_decay=1e-4)

    strategy = get_client_strategy(strategy_name)

    net.train()
    running_loss = torch.zeros((), dtype=torch.float64, device=target_device)
    processed_examples = 0
    non_blocking = target_device.type == "cuda"
    for _ in range(epochs):
        for batch in trainloader:
            images = batch["img"]
            if images.device != target_device:
                images = images.to(target_device, non_blocking=non_blocking)
            # Handle standard datasets where labels might be under "label" or "labels"
            label_key = "label" if "label" in batch else "labels"
            labels = batch[label_key]
            if labels.device != target_device:
                labels = labels.to(target_device, non_blocking=non_blocking)

            optimizer.zero_grad(set_to_none=True)

            loss = strategy.compute_loss(net, images, labels, criterion)
            loss.backward()
            optimizer.step()

            batch_len = int(labels.shape[0])
            running_loss += loss.detach().to(torch.float64) * batch_len
            processed_examples += batch_len

    if not processed_examples:
        raise ValueError("training_requires_examples")
    return float(running_loss.item()) / processed_examples


def test(net, testloader, device):
    """Validate the model on the test set."""
    target_device = torch.device(device)
    first_param = next(net.parameters(), None)
    if first_param is None or first_param.device != target_device:
        net.to(target_device)
    net.eval()
    criterion = torch.nn.CrossEntropyLoss()
    correct = torch.zeros((), dtype=torch.int64, device=target_device)
    loss_sum = torch.zeros((), dtype=torch.float64, device=target_device)
    num_examples = 0
    non_blocking = target_device.type == "cuda"
    with torch.inference_mode():
        for batch in testloader:
            images = batch["img"]
            if images.device != target_device:
                images = images.to(target_device, non_blocking=non_blocking)
            label_key = "label" if "label" in batch else "labels"
            labels = batch[label_key]
            if labels.device != target_device:
                labels = labels.to(target_device, non_blocking=non_blocking)

            outputs = net(images)
            batch_len = int(labels.shape[0])
            loss_sum += criterion(outputs, labels).to(torch.float64) * batch_len
            correct += (outputs.argmax(dim=1) == labels).sum()
            num_examples += batch_len

    if not num_examples:
        raise ValueError("evaluation_requires_examples")
    accuracy = float(correct.item()) / num_examples
    loss = float(loss_sum.item()) / num_examples
    return loss, accuracy
