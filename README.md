# FedSim

[![Checks](https://github.com/FedSim-Research/fedsim/actions/workflows/checks.yml/badge.svg)](https://github.com/FedSim-Research/fedsim/actions/workflows/checks.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12–3.14](https://img.shields.io/badge/python-3.12%E2%80%933.14-blue.svg)](docs/development.md)
[![arXiv](https://img.shields.io/badge/arXiv-2612.37848-b31b1b.svg)](https://arxiv.org/abs/2612.37848)
[![DOI](https://img.shields.io/badge/DOI-10.5281%2Fzenodo.24502689-blue)](https://doi.org/10.5281/zenodo.24502689)

FedSim simulates **federated learning across geographically distributed servers**.
Draw a network, assign clients to servers and compare hierarchical training
(HierFL) with asynchronous training inspired by
[Spyker](https://doi.org/10.1145/3652892.3700778). PyTorch trains the models.
The simulator calculates how long computation and communication take in
virtual time.

[Get started](#quick-start) · [Research result](#key-result) ·
[Paper on arXiv](https://arxiv.org/abs/2612.37848) ·
[Paper on Zenodo](https://doi.org/10.5281/zenodo.24502689) ·
[Experiment data](https://doi.org/10.5281/zenodo.24245352) ·
[Documentation](#documentation)

![FedSim graph editor with a coordinator, two edge servers and two client groups of 100 clients each, with editable bandwidth, latency and loss settings.](docs/assets/topology-editor.png)

## Quick start

Install Docker with Compose v2. The default configuration runs on CPU.

```bash
git clone https://github.com/FedSim-Research/fedsim.git
cd fedsim
docker compose up -d --build
```

Open **[localhost:8088](http://localhost:8088)**. In the graph dialog, choose
**Spyker**, select the **25/25/25/25** example and click **Load**.
Adjust client placement, bandwidth and link delays, then
start a [first simulation](docs/getting-started.md#run-a-first-simulation).
Export metrics and logs from the dashboard. FedSim saves the
[run definition and model checkpoints](docs/operations.md#runtime-state)
under `var/`.

Both engines support [batched GPU training](docs/operations.md#nvidia-gpus).
The [Colab notebook](notebooks/colab_gpu_benchmark.ipynb) compares CPU and
GPU execution on CIFAR-10. It checks the number and order of updates before
reporting relative runtimes.

## Key result

**The comparison with HierFL depends on when training stops.** In the
[archived CIFAR-10 study](https://doi.org/10.5281/zenodo.24245352), we assigned
140 of 200 clients to one server and 20 to each of the other three. All
clients sampled the same data distribution and used identical link settings.
An update becomes stale as the server accepts other updates while a client
trains. Dividing the number of intervening updates by the server's client count
raised mean test accuracy across the four servers from **33.86% to 58.96%**
at a fixed server learning rate. All five seeds improved.

After 300 virtual seconds the asynchronous models averaged **4.75 percentage
points above HierFL**. HierFL needed 520 virtual seconds to receive the same
73,400 client updates. At that point it led by **3.48 percentage points**.

<p align="center">
  <img src="docs/assets/staleness-placement.png" width="440" alt="Test accuracy over virtual time for balanced and concentrated placement: relative staleness clearly above reciprocal staleness, and above HierFL at 300 seconds under concentrated placement.">
</p>

The [paper](https://arxiv.org/abs/2612.37848) also includes an exploratory
four-region study with three classes per client. Lowering the server learning
rate raised accuracy in the region that served 70% of the clients and reduced it
in the other three. Over three seeds, the mean gain was **5.45 percentage
points** when weighted by clients, but only **0.39** when every server counted
equally.

Functional tests covered up to 2,000 hierarchical and 1,000 asynchronous
clients. These counts describe the tested configurations. Memory use depends on
the workload and available resources.

## Documentation

| Guide | Contents |
| --- | --- |
| [Getting started](docs/getting-started.md) | Start FedSim, run a first simulation, everyday commands |
| [Development](docs/development.md) | Local installation, tests and frontend development |
| [Architecture](docs/architecture.md) | Engines, update rules, event kernel and delay models |
| [Experiments](docs/experiments.md) | Scripted, archived comparison campaigns |
| [Reproducibility](docs/reproducibility.md) | Random state, data assignment and evaluation scope |
| [Operations](docs/operations.md) | Configuration, storage, capacity and GPU deployment |

## Paper and citation

| Resource | DOI |
| --- | --- |
| Paper (arXiv) | [10.48550/arXiv.2612.37848](https://doi.org/10.48550/arXiv.2612.37848) |
| Paper (Zenodo) | [10.5281/zenodo.24502689](https://doi.org/10.5281/zenodo.24502689) |
| Experiment artifacts | [10.5281/zenodo.24245352](https://doi.org/10.5281/zenodo.24245352) |

If you use FedSim in your research, please cite the paper:

```bibtex
@misc{altunkapan2026fedsim,
  title         = {{FedSim}: Topology-Aware Simulation of Geo-Distributed Federated Learning},
  author        = {Altunkapan, Deniz and Peresunchak, Maximilian and Tsigos, Viorel and Reng, Nico and Aidam, Silas},
  year          = {2026},
  eprint        = {2612.37848},
  archivePrefix = {arXiv},
  primaryClass  = {cs.DC},
  url           = {https://arxiv.org/abs/2612.37848}
}
```

To reproduce the controlled studies, start with `00_README.md` in the
artifact deposit. It describes the archived source snapshots, configurations,
traces, checkpoints and analysis scripts. Data for the four-region study and
the CPU/GPU benchmark are ancillary files of the arXiv version. The maintained
simulator includes changes made after the controlled studies, including GPU
batching and scheduler lookahead.

[CITATION.cff](CITATION.cff) provides the citation metadata in machine-readable
form. For new experiments, also record the simulator commit, execution settings
and hardware as described in the
[reproducibility guide](docs/reproducibility.md#recording-new-experiments).

## License

[Apache-2.0](LICENSE). Third-party components retain their own licenses; see
[Third-party notices](THIRD_PARTY_NOTICES.md).
