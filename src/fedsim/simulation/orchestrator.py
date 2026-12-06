import hashlib
import heapq
import json
import os
import queue
import threading
from dataclasses import dataclass
from typing import Any, Dict, List

import ray

from fedsim.clients.actor import estimate_fit_duration
from fedsim.clients.handle import ClientHandle
from fedsim.simulation.event import Event
from fedsim.simulation.randomness import RandomStreams


def _event_log_enabled() -> bool:
    return os.environ.get("FEDSIM_EVENT_LOG", "on").strip().lower() != "off"


def _lookahead_enabled() -> bool:
    return os.environ.get("FEDSIM_LOOKAHEAD", "on").strip().lower() != "off"


@dataclass(frozen=True)
class _PendingFitRef:
    token_id: int


@dataclass
class _PendingFit:
    token_id: int
    client_handle: ClientHandle
    method_name: str
    payload: dict
    weights_ref: Any
    finish_time: float
    future: Any = None
    resolved_event: tuple | None = None


@dataclass
class _BatchFrontier:
    items: list[tuple[Event, ClientHandle, dict, Any]]


@ray.remote(num_cpus=0, num_gpus=0)
class SimulationOrchestrator:
    def __init__(self, cpu_pool=None, event_order: str = "completion"):
        if event_order not in {"completion", "parent"}:
            raise ValueError("event_order must be completion or parent")
        self.event_order = event_order
        self._cpu_pool = cpu_pool
        self._event_heap: List[Event] = []
        self.global_virtual_time: float = 0.0
        self._sequence_counter: int = 0
        self._order_digest = hashlib.sha256()
        self._dispatch_counts = {}
        self._client_update_counts = {}

        # PDES lookahead state for causally independent START_FIT execution.
        self._lookahead = _lookahead_enabled()
        self._supports_batch = bool(
            cpu_pool is not None
            and hasattr(cpu_pool, "call_batch")
            and hasattr(getattr(cpu_pool, "call_batch"), "remote")
        )
        self._contexts: dict[str, Any] = {}
        self._known_dataset_sizes: dict[tuple[str, str], int] = {}
        self._model_size_bytes: dict[str, int] = {}
        self._client_streams: dict[tuple[str, str], RandomStreams] = {}
        self._pending_fits: dict[int, _PendingFit] = {}
        self._in_flight_clients: dict[tuple[str, str], int] = {}
        self._gpu_batch_queue: list[int] = []
        self._pending_token_counter: int = 0

        self._event_log_on = _event_log_enabled()
        self._log_queue = None
        if self._event_log_on:
            self._log_queue = queue.Queue()
            self._log_thread = threading.Thread(
                target=self._log_worker, daemon=True, name="AsyncLogger"
            )
            self._log_thread.start()

    def add_event(self, delay: float, actor_ref, method_name: str, payload, refs=None):
        """Used externally to seed the initial simulation events."""
        self._check_precons_add_event(delay, actor_ref, method_name)
        trigger_time = self.global_virtual_time + delay
        self._add_event_internal(trigger_time, actor_ref, method_name, payload, refs)

    def _get_context(self, handle: ClientHandle):
        execution_id = handle.execution_id
        if execution_id not in self._contexts:
            ctx = (
                ray.get(handle.context_ref)
                if isinstance(handle.context_ref, ray.ObjectRef)
                else handle.context_ref
            )
            self._contexts[execution_id] = ctx
        return self._contexts[execution_id]

    def _record_call1_lookahead(
        self, handle: ClientHandle, payload: dict, refs: Any, new_events_data
    ):
        """Learn static client metadata from its first fit and synchronize its RNG streams."""
        if not self._lookahead or not new_events_data:
            return
        client_key = (handle.execution_id, handle.client_id)
        if client_key in self._known_dataset_sizes:
            return
        first_child = new_events_data[0]
        if len(first_child) < 4:
            return
        child_payload = first_child[3]
        if (
            not isinstance(child_payload, dict)
            or child_payload.get("event_type") != "CLIENT_UPDATE"
        ):
            return
        num_examples = (child_payload.get("data") or {}).get("num_examples")
        if not num_examples:
            return
        if refs is None:
            return
        context = self._get_context(handle)
        if handle.execution_id not in self._model_size_bytes:
            arrays = ray.get(refs) if isinstance(refs, ray.ObjectRef) else refs
            self._model_size_bytes[handle.execution_id] = sum(a.nbytes for a in arrays)
        self._known_dataset_sizes[client_key] = int(num_examples)
        streams = RandomStreams(handle.client_config.get("seed"), "client")
        data = payload.get("data") or {}
        # Advance the orchestrator's stream copy by the exact first fit already completed.
        estimate_fit_duration(
            context=context,
            client_id=handle.client_id,
            server_id=data["server_id"],
            config=data["config"],
            dataset_size=int(num_examples),
            model_size_bytes=self._model_size_bytes[handle.execution_id],
            random_streams=streams,
        )
        self._client_streams[client_key] = streams

    def _flush_gpu_batch_queue(self):
        """Execute all queued GPU START_FIT requests together in one batched call."""
        if not self._gpu_batch_queue:
            return
        token_ids = self._gpu_batch_queue
        self._gpu_batch_queue = []
        batch_args = []
        valid_tokens = []
        for token_id in token_ids:
            pending = self._pending_fits.get(token_id)
            if pending is None or pending.resolved_event is not None:
                continue
            valid_tokens.append(token_id)
            batch_args.append((pending.client_handle, pending.payload, pending.weights_ref))
        if not batch_args:
            return
        batch_results = ray.get(self._cpu_pool.call_batch.remote(batch_args))
        for token_id, events in zip(valid_tokens, batch_results, strict=True):
            pending = self._pending_fits[token_id]
            pending.resolved_event = events[0]

    def _resolve_pending_fit(self, token_id: int) -> tuple:
        """Resolve a lookahead CLIENT_UPDATE placeholder to its actual event tuple."""
        pending = self._pending_fits[token_id]
        if pending.resolved_event is None:
            if self._supports_batch and token_id in self._gpu_batch_queue:
                self._flush_gpu_batch_queue()
            elif pending.future is not None:
                pending.resolved_event = ray.get(pending.future)[0]
            else:
                # Deferred fit whose finish_time exceeded an earlier target_time.
                if self._supports_batch:
                    events = ray.get(
                        self._cpu_pool.call_batch.remote(
                            [(pending.client_handle, pending.payload, pending.weights_ref)]
                        )
                    )[0]
                else:
                    kwargs = (
                        {} if pending.weights_ref is None else {"direct_refs": pending.weights_ref}
                    )
                    events = ray.get(
                        self._cpu_pool.call.remote(
                            pending.client_handle,
                            pending.method_name,
                            (pending.payload,),
                            kwargs,
                        )
                    )
                pending.resolved_event = events[0]
        resolved = pending.resolved_event
        self._pending_fits.pop(token_id, None)
        client_key = (pending.client_handle.execution_id, pending.client_handle.client_id)
        if self._in_flight_clients.get(client_key) == token_id:
            self._in_flight_clients.pop(client_key, None)
        return resolved

    def _dispatch_lookahead_fit(
        self,
        event: Event,
        handle: ClientHandle,
        method_name: str,
        payload: dict,
        refs: Any,
        target_time: float,
    ) -> tuple:
        """Schedule a START_FIT asynchronously using its exact precomputed virtual finish time."""
        client_key = (handle.execution_id, handle.client_id)
        if client_key in self._in_flight_clients:
            # Defensively finish an earlier fit on the same client before overlapping.
            existing_token = self._in_flight_clients[client_key]
            existing = self._pending_fits.get(existing_token)
            if existing is not None and existing.resolved_event is None:
                if self._supports_batch and existing_token in self._gpu_batch_queue:
                    self._flush_gpu_batch_queue()
                elif existing.future is not None:
                    existing.resolved_event = ray.get(existing.future)[0]

        data = payload["data"]
        server_id = data["server_id"]
        server_ref = data["server_ref"]
        config = data["config"]
        duration = estimate_fit_duration(
            context=self._get_context(handle),
            client_id=handle.client_id,
            server_id=server_id,
            config=config,
            dataset_size=self._known_dataset_sizes[client_key],
            model_size_bytes=self._model_size_bytes[handle.execution_id],
            random_streams=self._client_streams[client_key],
        )
        finish_time = event.trigger_time + duration

        worker_data = dict(data)
        worker_data["precomputed_duration"] = duration
        worker_payload = dict(payload)
        worker_payload["data"] = worker_data

        self._pending_token_counter += 1
        token_id = self._pending_token_counter
        pending = _PendingFit(
            token_id=token_id,
            client_handle=handle,
            method_name=method_name,
            payload=worker_payload,
            weights_ref=refs,
            finish_time=finish_time,
        )
        self._pending_fits[token_id] = pending
        self._in_flight_clients[client_key] = token_id

        # Skip launching compute for updates that will arrive strictly past target_time.
        if finish_time <= target_time:
            if self._supports_batch:
                self._gpu_batch_queue.append(token_id)
            else:
                kwargs = {} if refs is None else {"direct_refs": refs}
                pending.future = self._cpu_pool.call.remote(
                    handle, method_name, (worker_payload,), kwargs
                )

        return (
            duration,
            server_ref,
            "handle_event",
            {
                "event_type": "CLIENT_UPDATE",
                "trigger_time": finish_time,
                "data": {
                    "client_id": handle.client_id,
                    "server_id": server_id,
                },
            },
            _PendingFitRef(token_id),
        )

    def run_until(self, target_time: float):
        self._check_precons_run_until(target_time)

        # Track running futures to execute concurrent events without ray.get() blocking
        in_flight: Dict[ray.ObjectRef, Any] = {}
        call1_tracking: Dict[ray.ObjectRef, tuple[ClientHandle, dict, Any]] = {}
        completed_batch = []

        while True:
            # 1. Advance Time Safely
            # We only advance global_virtual_time if no non-lookahead tasks are executing.
            if not in_flight:
                if not self._event_heap or self._event_heap[0].trigger_time > target_time:
                    break  # Simulation target reached

                self.global_virtual_time = self._event_heap[0].trigger_time

            # 2. Dispatch events eligible at the current virtual time.
            frontier_batch_fits: list[tuple[Event, ClientHandle, dict, Any]] = []
            while self._event_heap:
                next_event = self._event_heap[0]

                # Allow a small timestamp tolerance for floating-point rounding.
                if next_event.trigger_time <= self.global_virtual_time + 1e-6:
                    if next_event.trigger_time > target_time:
                        break

                    event = heapq.heappop(self._event_heap)
                    actor_ref, method_name, payload, refs = event.callback
                    event_type = payload.get("event_type", "UNKNOWN")
                    raw_data = payload.get("data")
                    data = raw_data if isinstance(raw_data, dict) else {}
                    self._dispatch_counts[event_type] = self._dispatch_counts.get(event_type, 0) + 1
                    if event_type == "CLIENT_UPDATE":
                        client_id = data.get("client_id")
                        self._client_update_counts[client_id] = (
                            self._client_update_counts.get(client_id, 0) + 1
                        )
                    self._order_digest.update(
                        json.dumps(
                            [
                                event.trigger_time,
                                event_type,
                                *[
                                    data.get(key)
                                    for key in (
                                        "client_id",
                                        "server_id",
                                        "type",
                                        "sender_id",
                                        "bid",
                                    )
                                ],
                            ],
                            separators=(",", ":"),
                        ).encode()
                        + b"\n"
                    )

                    if self._event_log_on:
                        self._log_queue.put((self.global_virtual_time, payload))

                    # Resolve lookahead CLIENT_UPDATE placeholders just before server delivery.
                    if isinstance(refs, _PendingFitRef):
                        _, actor_ref, method_name, payload, refs = self._resolve_pending_fit(
                            refs.token_id
                        )

                    # Dispatch to the Ray cluster asynchronously
                    kwargs = {} if refs is None else {"direct_refs": refs}
                    if event_type in {"START_FIT", "EVALUATE"}:
                        if self._cpu_pool is None:
                            raise RuntimeError("CPU execution pool required for compute events")
                        if (
                            event_type == "START_FIT"
                            and isinstance(actor_ref, ClientHandle)
                            and self._lookahead
                            and (actor_ref.execution_id, actor_ref.client_id)
                            in self._known_dataset_sizes
                        ):
                            child = self._dispatch_lookahead_fit(
                                event, actor_ref, method_name, payload, refs, target_time
                            )
                            if self.event_order == "parent":
                                completed_batch.append((event, [child]))
                            else:
                                self._add_generated_events(event, [child])
                            continue
                        if (
                            event_type == "START_FIT"
                            and self._supports_batch
                            and isinstance(actor_ref, ClientHandle)
                        ):
                            frontier_batch_fits.append((event, actor_ref, payload, refs))
                            continue
                        future = self._cpu_pool.call.remote(
                            actor_ref, method_name, (payload,), kwargs
                        )
                        if event_type == "START_FIT" and isinstance(actor_ref, ClientHandle):
                            call1_tracking[future] = (actor_ref, payload, refs)
                    else:
                        future = getattr(actor_ref, method_name).remote(payload, **kwargs)

                    in_flight[future] = event

                else:
                    # The next event is strictly in the future.
                    break

            if frontier_batch_fits:
                batch_future = self._cpu_pool.call_batch.remote(
                    [(handle, pld, rfs) for _, handle, pld, rfs in frontier_batch_fits]
                )
                in_flight[batch_future] = _BatchFrontier(frontier_batch_fits)

            # 3. Asynchronous Resolution
            if in_flight:
                # Wait for AT LEAST ONE future to finish so we can parse its generated events
                done_refs, _ = ray.wait(list(in_flight.keys()), num_returns=1)

                for done_ref in done_refs:
                    # Pop the finished event's tracking context
                    completed_entry = in_flight.pop(done_ref)
                    call1_info = call1_tracking.pop(done_ref, None)

                    try:
                        if isinstance(completed_entry, _BatchFrontier):
                            batch_results = ray.get(done_ref)
                            for (child_event, handle, pld, rfs), new_events_data in zip(
                                completed_entry.items, batch_results, strict=True
                            ):
                                self._record_call1_lookahead(handle, pld, rfs, new_events_data)
                                if self.event_order == "parent":
                                    completed_batch.append((child_event, new_events_data))
                                else:
                                    self._add_generated_events(child_event, new_events_data)
                            continue

                        new_events_data = ray.get(done_ref)
                        if call1_info is not None:
                            self._record_call1_lookahead(*call1_info, new_events_data)
                        if self.event_order == "parent":
                            # Finish this dispatch frontier before exposing its
                            # children. Sorting only the currently-ready futures
                            # would still depend on completion timing.
                            completed_batch.append((completed_entry, new_events_data))
                            continue
                        self._add_generated_events(completed_entry, new_events_data)

                    except Exception as e:
                        print(f"Simulation Actor Crashed processing event {completed_entry}: {e}")
                        raise e

            if self.event_order == "parent" and not in_flight and completed_batch:
                for parent, children in sorted(
                    completed_batch, key=lambda entry: entry[0].sequence_id
                ):
                    self._add_generated_events(parent, children)
                completed_batch.clear()

        # Ensure timer aligns with target limit
        self.global_virtual_time = max(self.global_virtual_time, target_time)

    def _add_generated_events(self, parent, children):
        for child in children or ():
            if len(child) not in (4, 5):
                raise ValueError(f"Unexpected event tuple length: {len(child)}")
            delay, target, method, payload, *refs = child
            if delay < 0:
                raise ValueError(f"Negative delay {delay} generated by event.")
            # Child times are relative to their own parent, never wall time.
            self._add_event_internal(
                parent.trigger_time + delay, target, method, payload, refs[0] if refs else None
            )

    def get_execution_summary(self):
        return {
            "event_order": self.event_order,
            "virtual_time": self.global_virtual_time,
            "dispatch_counts": dict(self._dispatch_counts),
            "client_update_counts": dict(self._client_update_counts),
            "order_sha256": self._order_digest.hexdigest(),
            "digest_scope": (
                "Ordered virtual time, event type, client/server IDs, message type/"
                "sender/broadcast ID; excludes model payloads and physical execution."
            ),
        }

    def _add_event_internal(
        self, trigger_time: float, actor_ref, method_name: str, payload, refs=None
    ):
        """Helper to add event utilizing absolute timestamps."""
        self._sequence_counter += 1
        event = Event(
            trigger_time=trigger_time,
            sequence_id=self._sequence_counter,
            callback=(actor_ref, method_name, payload, refs),
        )
        heapq.heappush(self._event_heap, event)

    def _check_precons_add_event(self, delay, actor_ref, method_name):
        if delay < 0:
            raise ValueError("Delay cannot be negative.")
        if actor_ref is None:
            raise TypeError("Actor reference cannot be None.")
        try:
            getattr(actor_ref, method_name)
        except AttributeError:
            raise ValueError(f"Method '{method_name}' not found on actor.")

    def _check_precons_run_until(self, target_time):
        if target_time < self.global_virtual_time:
            raise ValueError(
                f"Target time ({target_time}) is in the past (Current: {self.global_virtual_time})"
            )

    def _log_worker(self):
        """Background thread that formats and prints logs in batches to avoid I/O blocking."""
        while True:
            try:
                # Block until at least one log is available
                v_time, payload = self._log_queue.get(timeout=1.0)
            except queue.Empty:
                continue

            batch = [(v_time, payload)]

            # Rapidly drain the queue to form a batch
            while not self._log_queue.empty():
                try:
                    batch.append(self._log_queue.get_nowait())
                except queue.Empty:
                    break

            logs_to_print = []
            current_thread = threading.current_thread().name

            # Format the entire batch
            for vt, pld in batch:
                event_type = pld.get("event_type", "UNKNOWN")
                log_message = f"[Orchestrator] t={vt:09.3f} | {event_type}"

                if event_type == "SERVER_MESSAGE":
                    data = pld.get("data", {})
                    sub_type = data.get("type", "RAW")
                    sender = data.get("sender_id") or data.get("edge_server_id") or "?"

                    log_message += f" ({sub_type})".ljust(20) + f" from {sender}"

                    if sub_type == "TOKEN":
                        ages = data.get("server_ages", {})
                        age_str = ", ".join(
                            [f"{k.replace('server_', '')}:{v}" for k, v in ages.items()]
                        )
                        log_message += f" [Knowledge: {age_str}]"

                    elif sub_type == "MODEL_BROADCAST":
                        age = data.get("age", -1)
                        bid = data.get("bid", "N/A")
                        log_message += f" [Age: {age} | BID: {bid}]"

                    elif sub_type == "AGGREGATION_SYNC":
                        samples = data.get("num_samples", 0)
                        log_message += f" [Samples: {samples}]"

                elif event_type == "CLIENT_UPDATE":
                    data = pld.get("data", {})
                    cid = data.get("client_id", "unknown")
                    sid = data.get("server_id", "?")
                    log_message += f" from {cid} (on {sid})"

                elif event_type == "START_FIT":
                    data = pld.get("data", {})
                    sid = data.get("server_id", "?")
                    log_message += f" initiated by {sid}"

                elif event_type == "EVALUATE":
                    log_message += " Periodic Evaluation Triggered"

                logs_to_print.append(
                    f"[{current_thread} | Q-Batch: {len(batch):03d}] {log_message}"
                )

            # Single bulk I/O OS call
            if logs_to_print:
                print("\n".join(logs_to_print))

            # Mark all tracked tasks done
            for _ in batch:
                self._log_queue.task_done()
