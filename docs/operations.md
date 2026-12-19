# Operations

Run Compose commands from the repository root:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f backend
docker compose down
```

| Interface | Address |
| --- | --- |
| FedSim | [localhost:8088](http://localhost:8088) |
| API documentation | [localhost:8088/api/docs](http://localhost:8088/api/docs) |
| Grafana | [localhost:8088/grafana/](http://localhost:8088/grafana/) |
| Ray | [localhost:8088/ray/](http://localhost:8088/ray/) |
| Prometheus | [localhost:8088/prometheus/](http://localhost:8088/prometheus/) |

The HTTP listener binds to `127.0.0.1`. The bundled Grafana configuration
grants anonymous users the Admin role and uses the default admin password.
Keep this stack on a trusted local workstation. Before exposing any services
to other machines, restrict access to the proxy, disable anonymous admin
access and configure authentication for the application and monitoring tools.

Set `DEPLOY_HTTP_PORT=8090` in a root `.env` file to change the HTTP port.
Compose sets Uvicorn's `UVICORN_ROOT_PATH=/api` for the reverse-proxy prefix.
Native deployments behind a subpath should set this server option too.

## Runtime state

Compose mounts `var/` at `/var/lib/fedsim` in the Python services:

| Directory | Contents |
| --- | --- |
| `var/database/` | SQLite database |
| `var/cache/` | Download and partition caches |
| `var/datasets/` | Evaluation datasets |
| `var/models/` | Checkpoints with relative output filenames |
| `var/logs/` | Per-run JSONL evaluation telemetry |
| `var/exports/` | CSV run exports |
| `var/exports/run-definitions/` | Captured run inputs and checksums, archived before queue acceptance |

`docker compose down` preserves these files. To back up the SQLite database,
stop the stack before copying `var/`. Ray's own temporary logs use a named volume.

Native Python processes use `./var` relative to their working directory by
default. Set `FEDSIM_DATA_DIR` to an absolute path to choose another location.
`FEDSIM_TELEMETRY_LOG_DIR` and `HF_DATASETS_CACHE` can override the corresponding
subdirectories. With an external Ray cluster, use shared storage and consistent
paths on every node. Dataset files and checkpoints are not distributed by the API.

Each new run definition can be downloaded as JSON from
`GET /runs/{run_id}/export/definition` (with `/api` in the Compose deployment).
The archive is written before queue acceptance using a temporary file and
atomic replacement. An archive write failure rejects submission. Deleting a
completed or failed run also removes its definition archive.

The definition survives a backend restart, but the in-memory queue is not
automatically restored or resumed. An interrupted run's definition remains
downloadable with its run ID even when no final run record exists. Legacy runs
without an archive return HTTP 404 for this export.

## CPU capacity

The CPU backend requires at least one free logical Ray CPU at startup. Both engines
share a pool sized to the whole CPUs available at its creation; for example,
2.5 free CPUs allow two concurrent training or periodic evaluation callbacks.
Coordination actors do not reserve these CPUs. A reused pool keeps its original
capacity and CPU reservations for its lifetime. Shutting down its owning Ray
job releases the pool. Standalone Python callers should call `ray.shutdown()`
when finished.

Set `FEDSIM_CPU_WORKERS` to a positive integer in the backend process environment
to cap the shared pool, for example `FEDSIM_CPU_WORKERS=4`. The default uses all
whole CPUs available when the pool is created. For Compose, pass the variable
under the backend service's `environment`; adding it only to the root `.env`
does not pass it into a container. This limit controls concurrent callbacks,
not the number of logical clients or their memory usage.

The setting cannot shrink an existing pool. A caller requesting a lower limit
than that pool's capacity fails with
`fedsim_existing_cpu_pool_exceeds_worker_limit`, without terminating other
runs. Let active runs finish and restart their Ray job before changing the
limit. Invalid values fail with `fedsim_invalid_cpu_worker_limit`.

Managed runs release Ray after their last active caller finishes. Both mode
keeps each seed pair alive until both engines exit, then releases it before
starting the next pair. Engine failures also release their registrations.

If fewer than one CPU is free, startup fails with
`fedsim_requires_available_cpu`. If competing allocations prevent workers from
starting within 30 seconds, startup fails with `fedsim_cpu_workers_unavailable`.
This timeout tears down the shared pool, so other controllers using that pool
also fail; it is not an isolated timeout for one engine.
Check the Ray cluster's resource allocations before retrying. Logical CPU
reservations are scheduling limits; they do not impose memory or process
quotas. Large client populations can still exhaust workstation RAM.

## NVIDIA GPUs

The GPU image uses PyTorch 2.15 with CUDA 13.2. It requires a compatible NVIDIA
driver; a working older CUDA installation is not sufficient. The bundled CPU
image is the default for workstations that do not meet that requirement.

With Docker configured for compatible NVIDIA GPU access:

```bash
docker compose -f compose.yaml -f compose.gpu.yaml up -d --build
docker compose -f compose.yaml -f compose.gpu.yaml down
```

The overlay selects the CUDA image for both Python services. With the default
backend, a positive **GPU budget** requests GPU training and periodic evaluation
in either engine. A missing or zero budget selects CPU workers. FedSim caps the
budget at the free GPU capacity reported by Ray and falls back to CPU workers
if the effective budget is at most 0.001.
If Ray assigns a GPU but the worker cannot use CUDA, startup fails with
`fedsim_gpu_workers_unavailable`. Check the driver and the worker's PyTorch build.

The shared GPU worker reserves one logical CPU and up to half a GPU. Each
active periodic evaluator can reserve up to 0.1 GPU. These fractions control
Ray scheduling. Client tensors remain in device memory, so monitor VRAM as
the number of clients increases. When running CPU and GPU workers concurrently,
set `FEDSIM_CPU_WORKERS` low enough to leave one CPU free for the GPU worker.

| Variable | Default | Effect |
| --- | --- | --- |
| `FEDSIM_EXECUTION_BACKEND` | `auto` | `cpu` forces CPU workers. `gpu` requires GPU capacity and uses the available capacity if no positive budget is supplied. |
| `FEDSIM_LOOKAHEAD` | `on` | Set to `off` to wait for each batch of simultaneous events before advancing virtual time. |
| `FEDSIM_GPU_BATCH_SIZE` | `16` | Maximum clients per vectorized training step. Lower this positive integer if batches exhaust VRAM. |
| `FEDSIM_GPU_COMPILE` | `off` | Set to `on` to request PyTorch compilation of the vectorized training step. |

Set the backend selector on the driver and the other variables on Ray workers
before startup. In Compose, use the `environment` sections of `backend` and
`ray`, respectively. Final checkpoint scoring runs separately and selects
CUDA when it is available to the scoring process.

## Dependency updates

Container images are pinned by version and digest. Python environments are
installed from `uv.lock`; the frontend uses `package-lock.json` and its declared
npm version. Update pins and lockfiles together, rebuild, and rerun integration
checks before adopting a new stack.
