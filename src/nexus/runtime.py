from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError

from .config import Settings
from .db import Database
from .errors import (
    CallTimeout,
    Cancelled,
    CapabilityMismatch,
    CapabilityNotFound,
    ConfigInvalid,
    CycleDetected,
    DepthExceeded,
    InvalidInput,
    InvalidOutput,
    NexusError,
    NoProvider,
    ProtocolMismatch,
    ProviderError,
    ProviderUnavailable,
    SecretMissing,
    StartupFailed,
)
from .events import EventService
from .manifest import LoadedManifest
from .protocol import (
    E_PROVIDER_ERROR,
    M_CALL,
    M_CAPABILITIES_LIST,
    M_EMIT,
    M_INIT,
    M_INVOKE,
    M_PROGRESS,
    M_SHUTDOWN,
    M_STATE_DELETE,
    M_STATE_GET,
    M_STATE_SET,
    PROTOCOL_VERSION,
    ProtocolError,
    decode_line,
    encode_line,
    notification,
    request,
    response_error,
    response_ok,
)
from .registry import CallContext, Caller
from .secretbox import SecretBox
from .store import ModuleStateStore, ModuleStore

logger = logging.getLogger("nexus.runtime")


@dataclass
class ModuleInstance:
    loaded: LoadedManifest
    process: asyncio.subprocess.Process | None = None
    status: str = "stopped"
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    invoke_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = 0.0
    started_at: float = 0.0
    stop_requested: bool = False
    holds_slot: bool = False
    counter: int = 0
    reader_task: asyncio.Task | None = None
    stderr_task: asyncio.Task | None = None
    health_task: asyncio.Task | None = None
    active_contexts: dict[str, CallContext] = field(default_factory=dict)
    failures: deque[float] = field(default_factory=deque)
    log_times: deque[float] = field(default_factory=deque)
    cleanup_done: bool = False

    @property
    def id(self) -> str:
        return self.loaded.manifest.id

    def next_id(self, prefix: str = "hub") -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}"


class ModuleRuntime:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        modules: ModuleStore,
        state_store: ModuleStateStore,
        events: EventService,
        secret_box: SecretBox,
    ) -> None:
        self.settings = settings
        self.db = db
        self.modules = modules
        self.state_store = state_store
        self.events = events
        self.secret_box = secret_box
        self.registry: Any = None
        self.loaded: dict[str, LoadedManifest] = {}
        self.instances: dict[str, ModuleInstance] = {}
        self._spawn_slots = asyncio.Semaphore(settings.limits.max_child_processes)
        self._idle_task: asyncio.Task | None = None
        self._closing = False

    def register(self, loaded: LoadedManifest) -> None:
        module_id = loaded.manifest.id
        self.loaded[module_id] = loaded
        instance = self.instances.get(module_id)
        if instance is None:
            self.instances[module_id] = ModuleInstance(loaded=loaded)
        else:
            instance.loaded = loaded

    def unregister(self, module_id: str) -> None:
        self.loaded.pop(module_id, None)

    async def start(self) -> None:
        if self._idle_task is None:
            self._idle_task = asyncio.create_task(self._idle_reaper(), name="nexus-module-idle")

    async def shutdown(self) -> None:
        self._closing = True
        if self._idle_task:
            self._idle_task.cancel()
            self._idle_task = None
        for module_id in list(self.instances):
            await self.stop(module_id)

    async def _idle_reaper(self) -> None:
        while not self._closing:
            await asyncio.sleep(1)
            for instance in list(self.instances.values()):
                manifest = instance.loaded.manifest
                if manifest.runtime.lifecycle != "on_demand":
                    continue
                if instance.process is None or instance.process.returncode is not None:
                    continue
                if instance.status not in {"ready", "idle"}:
                    continue
                idle_ms = manifest.runtime.idle_timeout_ms or self.settings.limits.idle_timeout_ms
                if (time.monotonic() - instance.last_used) * 1000 >= idle_ms:
                    try:
                        await self.stop(instance.id)
                    except Exception:
                        logger.exception("failed to stop idle module %s", instance.id)

    async def ensure_started(self, module_id: str) -> ModuleInstance:
        instance = self.instances.get(module_id)
        if instance is None:
            raise ProviderUnavailable(f"module is not registered: {module_id}")
        if instance.process is not None and instance.process.returncode is None and instance.status in {"ready", "busy"}:
            return instance
        async with instance.invoke_lock:
            if instance.process is not None and instance.process.returncode is None and instance.status in {"ready", "busy"}:
                return instance
            await self._spawn(instance)
            return instance

    async def _spawn(self, instance: ModuleInstance) -> None:
        manifest = instance.loaded.manifest
        module_id = manifest.id
        if instance.process is not None and instance.process.returncode is None:
            return
        if not instance.holds_slot:
            await self._spawn_slots.acquire()
            instance.holds_slot = True
        instance.stop_requested = False
        instance.cleanup_done = False
        instance.status = "starting"
        instance.started_at = time.monotonic()
        await self.modules.record_start(module_id)

        try:
            command = self._build_command(instance)
        except Exception as exc:
            self._release_slot(instance)
            instance.status = "failed"
            await self.modules.set_status(module_id, "failed", str(exc))
            raise StartupFailed(f"failed to build module command: {exc}") from exc
        cwd = (instance.loaded.module_dir / manifest.runtime.cwd).resolve()
        data_dir = (self.settings.modules_root / module_id).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in manifest.runtime.env.items()})
        env["NEXUS_MODULE_ID"] = module_id
        env["NEXUS_PROTOCOL"] = str(PROTOCOL_VERSION)
        env["NEXUS_DATA_DIR"] = str(data_dir)
        env.setdefault("TZ", self.settings.timezone)
        env["PYTHONUNBUFFERED"] = "1"
        sdk_path = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = os.pathsep.join(
            part
            for part in (str(instance.loaded.module_dir), sdk_path, env.get("PYTHONPATH", ""))
            if part
        )

        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True

        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,
            )
        except Exception as exc:
            self._release_slot(instance)
            instance.status = "failed"
            await self.modules.set_status(module_id, "failed", str(exc))
            raise StartupFailed(f"failed to start module {module_id}: {exc}") from exc

        instance.process = process
        instance.reader_task = asyncio.create_task(self._reader_loop(instance), name=f"nexus-reader-{module_id}")
        instance.stderr_task = asyncio.create_task(self._stderr_loop(instance), name=f"nexus-stderr-{module_id}")

        try:
            config = await self.modules.get_config(module_id)
            if instance.loaded.config_schema is not None:
                Draft202012Validator(instance.loaded.config_schema).validate(config)
            secrets = await self._load_secrets(instance)
            init_id = instance.next_id()
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            instance.pending[init_id] = future
            await self._send(
                instance,
                request(
                    init_id,
                    M_INIT,
                    {
                        "protocol": PROTOCOL_VERSION,
                        "module_id": module_id,
                        "config": config,
                        "secrets": secrets,
                        "data_dir": str(data_dir),
                        "timezone": self.settings.timezone,
                        "locale": "zh-CN",
                        "log_level": self.settings.log_level,
                    },
                ),
            )
            try:
                result = await asyncio.wait_for(future, timeout=manifest.runtime.startup_timeout_ms / 1000)
            except TimeoutError:
                raise StartupFailed(
                    f"module init timed out after {manifest.runtime.startup_timeout_ms}ms"
                ) from None
            finally:
                instance.pending.pop(init_id, None)

            if not isinstance(result, dict) or result.get("protocol") != PROTOCOL_VERSION:
                raise ProtocolMismatch("module init returned an unsupported protocol version")
            if result.get("module_id") != module_id:
                raise CapabilityMismatch("module init returned a different module_id")
            provided = set(result.get("capabilities") or [])
            declared = {cap.decl.name for cap in instance.loaded.capabilities}
            if provided != declared:
                raise CapabilityMismatch(
                    f"module runtime capabilities do not match manifest: "
                    f"declared={sorted(declared)} runtime={sorted(provided)}"
                )
        except JsonSchemaValidationError as exc:
            await self._kill(instance)
            raise ConfigInvalid(f"module config is invalid: {exc.message}") from exc
        except BaseException:
            await self._kill(instance)
            raise

        instance.status = "ready"
        instance.last_used = time.monotonic()
        await self.modules.set_status(module_id, "ready")
        logger.info("module started: %s (pid=%s)", module_id, process.pid)
        if manifest.runtime.lifecycle == "resident":
            await self._start_health(instance)

    def _build_command(self, instance: ModuleInstance) -> list[str]:
        runtime = instance.loaded.manifest.runtime
        module_dir = instance.loaded.module_dir
        if runtime.type == "python":
            venv = (module_dir / (runtime.venv or ".venv")).resolve()
            if os.name == "nt":
                python = venv / "Scripts" / "python.exe"
            else:
                python = venv / "bin" / "python"
            if not python.exists():
                raise StartupFailed(f"module python not found: {python}")
            return [str(python), "-m", str(runtime.entry)]
        command = []
        for part in runtime.command or []:
            candidate = (module_dir / part)
            if ("/" in part or "\\" in part) and candidate.exists():
                command.append(str(candidate))
            else:
                command.append(part)
        if command and command[0] in {"python", "python3"}:
            command[0] = sys.executable
        return command

    async def _load_secrets(self, instance: ModuleInstance) -> dict[str, str]:
        rows = await self.db.fetchall("SELECT name, ciphertext FROM module_secrets WHERE module_id=?", (instance.id,))
        values = {row["name"]: self.secret_box.decrypt(row["ciphertext"]) for row in rows}
        for secret in instance.loaded.manifest.secrets:
            if secret.required and secret.name not in values:
                raise SecretMissing(f"module {instance.id} is missing required secret: {secret.name}")
        return values

    async def _send(self, instance: ModuleInstance, message: dict[str, Any]) -> None:
        process = instance.process
        if process is None or process.stdin is None or process.returncode is not None:
            raise ProviderUnavailable(f"module process is not running: {instance.id}")
        data = encode_line(message).encode("utf-8")
        if len(data) > 1_048_576:
            raise ProviderError("protocol message exceeds 1 MiB")
        try:
            process.stdin.write(data)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ProviderUnavailable(f"module process pipe is closed: {instance.id}") from exc

    async def _reader_loop(self, instance: ModuleInstance) -> None:
        process = instance.process
        if process is None or process.stdout is None:
            return
        try:
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                if len(line) > 1_048_576:
                    logger.error("module %s sent an oversized protocol line", instance.id)
                    await self._kill(instance)
                    break
                try:
                    message = decode_line(line)
                except ProtocolError as exc:
                    logger.error("module %s protocol error: %s", instance.id, exc)
                    await self._kill(instance)
                    break
                if message["type"] == "response":
                    future = instance.pending.pop(str(message.get("id")), None)
                    if future is not None and not future.done():
                        if message.get("ok"):
                            future.set_result(message.get("result"))
                        else:
                            err = message.get("error") or {}
                            code = str(err.get("code", "provider_error"))
                            err_message = str(err.get("message", "module returned an error"))
                            err_details = dict(err.get("details") or {})
                            error_map = {
                                "capability_not_found": CapabilityNotFound,
                                "no_provider": NoProvider,
                                "provider_unavailable": ProviderUnavailable,
                                "invalid_input": InvalidInput,
                                "invalid_output": InvalidOutput,
                                "timeout": CallTimeout,
                                "cancelled": Cancelled,
                                "cycle_detected": CycleDetected,
                                "depth_exceeded": DepthExceeded,
                            }
                            error_cls = error_map.get(code, ProviderError)
                            future.set_exception(error_cls(err_message, details=err_details))
                elif message["type"] == "request":
                    asyncio.create_task(self._handle_module_request(instance, message))
                elif message["type"] == "notification":
                    await self._handle_notification(instance, message)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("reader loop failed for module %s", instance.id)
        finally:
            await self._on_exit(instance)

    async def _handle_module_request(self, instance: ModuleInstance, message: dict[str, Any]) -> None:
        message_id = str(message.get("id"))
        method = message.get("method")
        params = message.get("params") or {}
        try:
            if method == M_CALL:
                capability = str(params.get("capability"))
                trace_id = str(params.get("trace_id") or f"tr_{uuid.uuid4().hex}")
                context = instance.active_contexts.get(trace_id) or CallContext(trace_id=trace_id)
                timeout_ms = params.get("timeout_ms")
                result = await self.registry.invoke(
                    capability,
                    params.get("input"),
                    caller=Caller(type="module", id=instance.id, trace_id=trace_id),
                    context=context,
                    timeout_ms=int(timeout_ms) if timeout_ms else None,
                )
                await self._send(instance, response_ok(message_id, result))
            elif method == M_STATE_SET:
                namespace = str(params.get("namespace", "default"))
                key = str(params.get("key"))
                ttl = params.get("ttl_seconds")
                version = await self.state_store.set(
                    instance.id,
                    namespace,
                    key,
                    params.get("value"),
                    ttl_seconds=int(ttl) if ttl is not None else None,
                )
                await self._send(instance, response_ok(message_id, {"version": version}))
            elif method == M_STATE_GET:
                result = await self.state_store.get(
                    instance.id, str(params.get("namespace", "default")), str(params.get("key"))
                )
                await self._send(instance, response_ok(message_id, result))
            elif method == M_STATE_DELETE:
                deleted = await self.state_store.delete(
                    instance.id, str(params.get("namespace", "default")), str(params.get("key"))
                )
                await self._send(instance, response_ok(message_id, {"deleted": deleted}))
            elif method == M_CAPABILITIES_LIST:
                items = await self.registry.list_capabilities(include_provider=False)
                await self._send(instance, response_ok(message_id, {"items": items}))
            else:
                await self._send(instance, response_error(message_id, E_PROVIDER_ERROR, f"unknown method: {method}"))
        except NexusError as exc:
            await self._send(instance, response_error(message_id, exc.code, exc.message, retryable=exc.retryable, details=exc.details))
        except Exception as exc:
            logger.exception("module request failed: %s", exc)
            await self._send(instance, response_error(message_id, E_PROVIDER_ERROR, str(exc)))

    async def _handle_notification(self, instance: ModuleInstance, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == M_EMIT:
            event = params.get("event") or params
            await self.events.emit(
                source=instance.id,
                type_=str(event.get("type", "module.event")),
                payload=event.get("payload"),
                occurred_at=event.get("occurred_at"),
                trace_id=event.get("trace_id"),
                schema=event.get("schema"),
            )
        elif method == M_PROGRESS:
            # Progress is advisory; it is recorded as a log line for the UI.
            await self.db.write_log(
                "INFO",
                "nexus.module",
                f"progress: {params.get('message', '')}",
                module_id=instance.id,
                trace_id=params.get("trace_id"),
                extra={"percent": params.get("percent")},
            )

    async def invoke(
        self,
        module_id: str,
        capability: str,
        input_data: Any,
        *,
        timeout_ms: int,
        context: CallContext,
    ) -> Any:
        instance = await self.ensure_started(module_id)
        async with instance.invoke_lock:
            if instance.process is None or instance.status not in {"ready", "idle", "busy"}:
                await self._spawn(instance)
            instance.status = "busy"
            instance.last_used = time.monotonic()
            message_id = instance.next_id()
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            instance.pending[message_id] = future
            instance.active_contexts[context.trace_id] = context
            try:
                await self._send(
                    instance,
                    request(
                        message_id,
                        M_INVOKE,
                        {
                            "capability": capability,
                            "input": input_data,
                            "timeout_ms": timeout_ms,
                            "trace_id": context.trace_id,
                        },
                    ),
                )
                try:
                    return await asyncio.wait_for(future, timeout=timeout_ms / 1000)
                except TimeoutError:
                    await self._send(
                        instance,
                        notification("cancel", {"id": message_id, "reason": "timeout"}),
                    )
                    try:
                        if instance.process is not None:
                            await asyncio.wait_for(instance.process.wait(), timeout=2)
                    except Exception:
                        pass
                    await self._kill(instance)
                    raise CallTimeout(f"capability call timed out: {capability}", details={"capability": capability})
            finally:
                instance.pending.pop(message_id, None)
                instance.active_contexts.pop(context.trace_id, None)
                if instance.process is not None and instance.status == "busy":
                    instance.status = "ready"
                instance.last_used = time.monotonic()

    async def _on_exit(self, instance: ModuleInstance) -> None:
        if instance.cleanup_done:
            return
        instance.cleanup_done = True
        process = instance.process
        returncode = process.returncode if process is not None else None
        for future in list(instance.pending.values()):
            if not future.done():
                future.set_exception(ProviderUnavailable(f"module exited: {instance.id}"))
        instance.pending.clear()
        instance.status = "stopped"
        instance.process = None
        self._release_slot(instance)
        await self.modules.set_status(instance.id, "stopped")
        logger.info("module stopped: %s (exit=%s)", instance.id, returncode)
        if instance.health_task is not None:
            instance.health_task.cancel()
            instance.health_task = None
        if (
            not self._closing
            and not instance.stop_requested
            and instance.loaded.manifest.runtime.lifecycle == "resident"
        ):
            asyncio.create_task(self._restart_resident(instance))

    def _release_slot(self, instance: ModuleInstance) -> None:
        if instance.holds_slot:
            instance.holds_slot = False
            self._spawn_slots.release()

    async def _kill(self, instance: ModuleInstance) -> None:
        process = instance.process
        if process is None:
            return
        if process.returncode is None:
            try:
                self._kill_tree(process.pid)
            except Exception:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                pass
        await self._on_exit(instance)

    def _kill_tree(self, pid: int) -> None:
        try:
            parent = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        try:
            children = parent.children(recursive=True)
        except psutil.Error:
            children = []
        for child in children:
            try:
                child.kill()
            except psutil.Error:
                pass
        try:
            parent.kill()
        except psutil.Error:
            pass

    async def stop(self, module_id: str) -> None:
        instance = self.instances.get(module_id)
        if instance is None:
            return
        instance.stop_requested = True
        if instance.health_task:
            instance.health_task.cancel()
            instance.health_task = None
        process = instance.process
        if process is None or process.returncode is not None:
            instance.status = "stopped"
            return
        try:
            await self._send(instance, request(instance.next_id(), M_SHUTDOWN, {"grace_ms": 3000}))
        except Exception:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except TimeoutError:
            await self._kill(instance)
        except Exception:
            await self._kill(instance)
        if instance.reader_task:
            instance.reader_task.cancel()
        if instance.stderr_task:
            instance.stderr_task.cancel()
        instance.reader_task = instance.stderr_task = None
        instance.status = "stopped"
        process = instance.process
        if process is not None:
            instance.process = None

    async def _start_health(self, instance: ModuleInstance) -> None:
        if instance.health_task is not None:
            return
        instance.health_task = asyncio.create_task(self._health_loop(instance))

    async def _health_loop(self, instance: ModuleInstance) -> None:
        health = instance.loaded.manifest.runtime.health
        interval = (health.interval_ms if health else 30_000) / 1000
        failures = health.failures if health else 3
        while not self._closing and not instance.stop_requested:
            try:
                await asyncio.sleep(interval)
                if instance.process is None or instance.process.returncode is not None:
                    return
                message_id = instance.next_id()
                future: asyncio.Future = asyncio.get_running_loop().create_future()
                instance.pending[message_id] = future
                await self._send(instance, request(message_id, "ping"))
                try:
                    await asyncio.wait_for(future, timeout=5)
                    instance.failures.clear()
                    await self.modules.record_health(instance.id)
                except Exception:
                    instance.failures.append(time.monotonic())
                    if len(instance.failures) >= failures:
                        await self._kill(instance)
                        return
                finally:
                    instance.pending.pop(message_id, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("health loop failed for module %s", instance.id)

    async def _restart_resident(self, instance: ModuleInstance) -> None:
        row = await self.modules.get(instance.id)
        if row is None or not row["enabled"] or self._closing or instance.stop_requested:
            return
        runtime = instance.loaded.manifest.runtime
        restart = runtime.restart
        max_attempts = restart.max_attempts if restart else 5
        window = (restart.window_ms if restart else 300_000) / 1000
        backoffs = restart.backoff_ms if restart else [1000, 2000, 4000, 8000, 16000]
        now = time.monotonic()
        instance.failures = deque(t for t in instance.failures if now - t <= window)
        instance.failures.append(now)
        if len(instance.failures) >= max_attempts:
            await self.modules.set_status(instance.id, "disabled", "resident module exceeded restart attempts")
            await self.modules.set_enabled(instance.id, False, status="disabled")
            if self.registry is not None:
                await self.registry.unbind_module(instance.id)
            await self.events.emit(
                source="system",
                type_="module.degraded",
                payload={"module_id": instance.id, "reason": "restart_exhausted"},
            )
            return
        index = min(len(instance.failures) - 1, len(backoffs) - 1)
        await asyncio.sleep(backoffs[index] / 1000)
        await self.modules.increment_restart(instance.id)
        try:
            await self.ensure_started(instance.id)
        except Exception:
            logger.exception("resident restart failed for %s", instance.id)
            asyncio.create_task(self._restart_resident(instance))

    async def _stderr_loop(self, instance: ModuleInstance) -> None:
        process = instance.process
        if process is None or process.stderr is None:
            return
        try:
            while True:
                line = await process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                now = time.monotonic()
                while instance.log_times and now - instance.log_times[0] > 60:
                    instance.log_times.popleft()
                if len(instance.log_times) >= self.settings.limits.log_lines_per_minute:
                    continue
                instance.log_times.append(now)
                await self.db.write_log("INFO", "nexus.module", text[:16_384], module_id=instance.id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("stderr loop failed for module %s", instance.id)

    async def module_status(self, module_id: str) -> dict[str, Any] | None:
        instance = self.instances.get(module_id)
        if instance is None:
            return None
        return {
            "module_id": module_id,
            "status": instance.status,
            "pid": instance.process.pid if instance.process and instance.process.returncode is None else None,
            "started_at": instance.started_at or None,
            "held_slot": instance.holds_slot,
            "pending": len(instance.pending),
        }
