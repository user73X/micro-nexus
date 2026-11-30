from __future__ import annotations

import asyncio
import json
import logging
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from croniter import croniter

from .config import Settings
from .db import Database, now_ms
from .errors import NexusError, RuleInvalid
from .events import EventService
from .expr import ExpressionEvaluator
from .registry import CallContext, Caller, CapabilityRegistry
from .rules import (
    Action,
    CallAction,
    CronTrigger,
    EmitAction,
    EventTrigger,
    IntervalTrigger,
    LogAction,
    ManualTrigger,
    RuleModel,
    RuleService,
    StateGetAction,
    StateSetAction,
    parse_duration,
)
from .store import JobStore, RuleStateStore, RuleStore

logger = logging.getLogger("nexus.scheduler")


def _iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


class Scheduler:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        rules: RuleService,
        rule_store: RuleStore,
        rule_state: RuleStateStore,
        jobs: JobStore,
        registry: CapabilityRegistry,
        events: EventService,
    ) -> None:
        self.settings = settings
        self.db = db
        self.rules = rules
        self.rule_store = rule_store
        self.rule_state = rule_state
        self.jobs = jobs
        self.registry = registry
        self.events = events
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.workers: list[asyncio.Task] = []
        self.tick_task: asyncio.Task | None = None
        self.maintenance_task: asyncio.Task | None = None
        self._tasks: dict[str, asyncio.Task] = {}
        self._closing = False
        self._worker_count = 4

    async def start(self) -> None:
        await self._recover_jobs()
        self.events.set_handler(self.handle_event)
        for i in range(self._worker_count):
            self.workers.append(asyncio.create_task(self._worker(i), name=f"nexus-job-worker-{i}"))
        self.tick_task = asyncio.create_task(self._tick_loop(), name="nexus-scheduler-tick")
        self.maintenance_task = asyncio.create_task(self._maintenance_loop(), name="nexus-maintenance")

    async def stop(self) -> None:
        self._closing = True
        self.events.set_handler(None)  # type: ignore[arg-type]
        if self.tick_task:
            self.tick_task.cancel()
            self.tick_task = None
        if self.maintenance_task:
            self.maintenance_task.cancel()
            self.maintenance_task = None
        for task in self.workers:
            task.cancel()
        self.workers.clear()
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()

    async def _recover_jobs(self) -> None:
        await self.db.execute(
            """
            UPDATE jobs SET status='failed', error_code='interrupted', error_message='hub restarted while job was running',
                              finished_at_ms=?
            WHERE status='running'
            """,
            (now_ms(),),
        )
        rows = await self.db.fetchall("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at_ms")
        for row in rows:
            self.queue.put_nowait(row["id"])

    async def _maintenance_loop(self) -> None:
        while not self._closing:
            try:
                await asyncio.sleep(3600)
                await self._maintenance()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("maintenance failed")

    async def _maintenance(self) -> None:
        now = now_ms()
        retention = self.settings.retention
        await self.db.execute(
            "DELETE FROM events WHERE received_at_ms < ?", (now - retention.events_days * 86_400_000,)
        )
        await self.db.execute(
            "DELETE FROM jobs WHERE created_at_ms < ? AND status IN ('succeeded','failed','cancelled','skipped')",
            (now - retention.jobs_days * 86_400_000,),
        )
        await self.db.execute(
            "DELETE FROM capability_calls WHERE started_at_ms < ?",
            (now - retention.capability_calls_days * 86_400_000,),
        )
        await self.db.execute("DELETE FROM logs WHERE ts_ms < ?", (now - retention.logs_days * 86_400_000,))
        await self.db.execute("DELETE FROM audit_log WHERE ts_ms < ?", (now - retention.audit_days * 86_400_000,))
        await self.db.execute(
            "DELETE FROM module_state WHERE expires_at_ms IS NOT NULL AND expires_at_ms <= ?", (now,)
        )
        await self._maybe_backup()

    async def _maybe_backup(self) -> None:
        backup = self.settings.backup
        if not backup.enabled:
            return
        now = datetime.now()
        today = now.date().isoformat()
        last = await self.db.get_setting("backup.last_date")
        if last == today or now.hour < backup.hour:
            return
        self.settings.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = now.strftime("%Y%m%d-%H%M%S")
        db_path = self.settings.backups_dir / f"nexus-{stamp}.db"
        escaped = db_path.as_posix().replace("'", "''")
        await self.db.execute(f"VACUUM INTO '{escaped}'")
        for source, name in ((self.settings.key_path, f"secret-{stamp}.key"), (self.settings.config_path, f"config-{stamp}.yaml")):
            if source and source.exists():
                shutil.copy2(source, self.settings.backups_dir / name)
        manifest = {
            "timestamp": now.isoformat(),
            "database": db_path.name,
            "files": [path.name for path in self.settings.backups_dir.glob(f"*-{stamp}.*")],
        }
        (self.settings.backups_dir / f"manifest-{stamp}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        backups = sorted(self.settings.backups_dir.glob("nexus-*.db"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in backups[backup.keep :]:
            for pattern in (old.name, old.name.replace("nexus-", "secret-").replace(".db", ".key"),
                            old.name.replace("nexus-", "config-").replace(".db", ".yaml"),
                            old.name.replace("nexus-", "manifest-").replace(".db", ".json")):
                candidate = self.settings.backups_dir / pattern
                if candidate.exists():
                    candidate.unlink()
            if old.exists():
                old.unlink()
        await self.db.set_setting("backup.last_date", today)
        logger.info("created backup %s", db_path)

    async def _worker(self, index: int) -> None:
        while not self._closing:
            try:
                job_id = await self.queue.get()
            except asyncio.CancelledError:
                raise
            task = asyncio.create_task(self.run_job(job_id), name=f"nexus-job-{job_id}")
            self._tasks[job_id] = task
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("job worker failed for %s", job_id)
            finally:
                self._tasks.pop(job_id, None)

    async def _tick_loop(self) -> None:
        while not self._closing:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("scheduler tick failed")
            await asyncio.sleep(1)

    async def tick(self) -> None:
        now = now_ms()
        for record in await self.rule_store.list_current():
            if not record["enabled"] or record["trigger_type"] not in {"cron", "interval"}:
                continue
            try:
                model = RuleModel.model_validate(json.loads(record["parsed_json"]))
            except Exception:
                continue
            try:
                await self._schedule_due(model, record, now)
            except Exception:
                logger.exception("failed to evaluate schedule for rule %s", record["id"])

    async def _schedule_due(self, model: RuleModel, record: dict[str, Any], now: int) -> None:
        cursor = await self.rule_state.get(record["id"], "__scheduler.next_due_at")
        if not cursor.get("found"):
            next_due = self._next_due(model, now)
            await self.rule_state.set(record["id"], "__scheduler.next_due_at", next_due)
            return
        next_due = int(cursor["value"])
        if now < next_due:
            return
        last = await self.rule_state.get(record["id"], "__scheduler.last_scheduled_for")
        last_scheduled = int(last["value"]) if last.get("found") and last.get("value") else next_due
        occurrences = self._occurrences(model, last_scheduled, now)
        if not occurrences:
            occurrences = [next_due]
        if model.catch_up == "skip":
            selected = [occurrences[-1]]
        elif model.catch_up == "once":
            selected = [occurrences[-1]]
        else:
            selected = occurrences[:10]
        for scheduled_for in selected:
            await self._create_rule_job(
                model,
                record,
                {
                    "type": model.trigger.type,
                    "scheduled_for": _iso(scheduled_for),
                    "fired_at": _iso(now),
                    "catch_up": scheduled_for != next_due,
                    "input": None,
                },
            )
        last_selected = max(selected)
        await self.rule_state.set(record["id"], "__scheduler.last_scheduled_for", last_selected)
        await self.rule_state.set(record["id"], "__scheduler.next_due_at", self._next_due(model, max(last_selected, now)))

    def _next_due(self, model: RuleModel, base_ms: int) -> int:
        tz = ZoneInfo(model.timezone)
        base = datetime.fromtimestamp(base_ms / 1000, tz=UTC).astimezone(tz)
        if isinstance(model.trigger, CronTrigger):
            cron = croniter(model.trigger.cron, base)
            return int(cron.get_next(datetime).timestamp() * 1000)
        if isinstance(model.trigger, IntervalTrigger):
            seconds = parse_duration(model.trigger.every)
            return int((base + timedelta(seconds=seconds)).timestamp() * 1000)
        return base_ms

    def _occurrences(self, model: RuleModel, start_ms: int, now_ms_value: int) -> list[int]:
        tz = ZoneInfo(model.timezone)
        start = datetime.fromtimestamp(start_ms / 1000, tz=UTC).astimezone(tz)
        now_dt = datetime.fromtimestamp(now_ms_value / 1000, tz=UTC).astimezone(tz)
        result: list[int] = []
        if isinstance(model.trigger, CronTrigger):
            cron = croniter(model.trigger.cron, start)
            for _ in range(60):
                nxt = cron.get_next(datetime)
                if nxt > now_dt:
                    break
                result.append(int(nxt.timestamp() * 1000))
            return result
        if isinstance(model.trigger, IntervalTrigger):
            step = timedelta(seconds=parse_duration(model.trigger.every))
            current = start + step
            while current <= now_dt and len(result) < 60:
                result.append(int(current.timestamp() * 1000))
                current += step
            return result
        return []

    async def handle_event(self, event: dict[str, Any]) -> None:
        if str(event.get("source", "")).startswith("rule:"):
            return
        for record in await self.rule_store.list_current():
            if not record["enabled"] or record["trigger_type"] != "event":
                continue
            try:
                model = RuleModel.model_validate(json.loads(record["parsed_json"]))
            except Exception:
                continue
            trigger = model.trigger
            if not isinstance(trigger, EventTrigger):
                continue
            if trigger.event_type != event["type"]:
                continue
            if trigger.source and trigger.source != event["source"]:
                continue
            trigger_payload = {
                "type": "event",
                "event_id": event["id"],
                "seq": event["seq"],
                "source": event["source"],
                "event_type": event["type"],
                "occurred_at": _iso(event["occurred_at_ms"]),
                "fired_at": _iso(now_ms()),
                "catch_up": False,
                "input": None,
                "event": event,
            }
            if not await self._when(model.when, trigger_payload, event, model):
                await self._create_rule_job(model, record, trigger_payload, status="skipped", error_code="when_false")
                continue
            await self._create_rule_job(model, record, trigger_payload)

    async def _when(
        self, expression: str | None, trigger: dict[str, Any], event: dict[str, Any] | None, model: RuleModel
    ) -> bool:
        if not expression:
            return True
        evaluator = ExpressionEvaluator(model.timezone)
        context = {
            "trigger": trigger,
            "event": event or {},
            "rule": {"id": model.id, "name": model.name, "tags": model.tags},
            "job": {},
            "steps": {},
        }
        try:
            return bool(evaluator.evaluate(expression, context))
        except Exception:
            return False

    async def _create_rule_job(
        self,
        model: RuleModel,
        record: dict[str, Any],
        trigger: dict[str, Any],
        *,
        status: str = "queued",
        error_code: str | None = None,
    ) -> dict[str, Any] | None:
        running = await self.jobs.count_running(model.id)
        if status == "queued" and running >= 1:
            if model.concurrency == "skip":
                status = "skipped"
                error_code = "concurrency_skip"
            elif running >= 10:
                status = "skipped"
                error_code = "concurrency_queue_full"
        trace_id = f"tr_{uuid.uuid4().hex}"
        job = await self.jobs.create(
            kind="rule",
            status=status,
            trace_id=trace_id,
            trigger=trigger,
            rule_id=model.id,
            rule_version=record["version"],
            error_code=error_code,
            error_message=error_code,
        )
        if status == "queued":
            self.queue.put_nowait(job["id"])
        return job

    async def manual_run(self, rule_id: str, input_data: dict[str, Any] | None = None) -> dict[str, Any]:
        record = await self.rule_store.get_current(rule_id)
        if record is None:
            raise RuleInvalid(f"rule not found: {rule_id}")
        model = RuleModel.model_validate(json.loads(record["parsed_json"]))
        if not isinstance(model.trigger, ManualTrigger) and model.trigger.type != "manual":
            # Manual run is allowed for any rule; it just uses a manual trigger snapshot.
            pass
        trigger = {
            "type": "manual",
            "fired_at": _iso(now_ms()),
            "scheduled_for": None,
            "catch_up": False,
            "input": input_data or {},
        }
        job = await self._create_rule_job(model, record, trigger)
        if job is None:
            raise RuleInvalid("unable to create job")
        return job

    async def invoke_async(
        self, capability: str, input_data: Any, *, owner_token_id: str | None = None, timeout_ms: int | None = None
    ) -> dict[str, Any]:
        job = await self.jobs.create(
            kind="invoke",
            status="queued",
            trace_id=f"tr_{uuid.uuid4().hex}",
            capability=capability,
            input_data={"input": input_data, "timeout_ms": timeout_ms},
            owner_token_id=owner_token_id,
        )
        self.queue.put_nowait(job["id"])
        return job

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = await self.jobs.get(job_id)
        if job is None:
            raise RuleInvalid(f"job not found: {job_id}")
        await self.jobs.request_cancel(job_id)
        if job["status"] == "queued":
            await self.jobs.finish(job_id, "cancelled", error_code="cancelled", error_message="cancelled")
        task = self._tasks.get(job_id)
        if task is not None:
            task.cancel()
        return await self.jobs.get(job_id)  # type: ignore[return-value]

    async def retry_job(self, job_id: str) -> dict[str, Any]:
        job = await self.jobs.get(job_id)
        if job is None:
            raise RuleInvalid(f"job not found: {job_id}")
        if job["kind"] == "invoke":
            data = json.loads(job["input_json"] or "{}")
            new_job = await self.jobs.create(
                kind="invoke",
                status="queued",
                trace_id=f"tr_{uuid.uuid4().hex}",
                capability=job["capability_name"],
                input_data=data,
                owner_token_id=job["owner_token_id"],
                retry_of=job_id,
            )
        else:
            new_job = await self.jobs.create(
                kind="rule",
                status="queued",
                trace_id=f"tr_{uuid.uuid4().hex}",
                trigger=json.loads(job["trigger_json"] or "{}"),
                rule_id=job["rule_id"],
                rule_version=job["rule_version"],
                retry_of=job_id,
            )
        self.queue.put_nowait(new_job["id"])
        return new_job

    async def run_job(self, job_id: str) -> None:
        job = await self.jobs.get(job_id)
        if job is None:
            return
        if job["status"] != "queued":
            return
        await self.jobs.set_running(job_id)
        try:
            if await self.jobs.is_cancel_requested(job_id):
                await self.jobs.finish(job_id, "cancelled", error_code="cancelled", error_message="cancelled")
                return
            if job["kind"] == "invoke":
                await self._run_invoke_job(job)
            else:
                await self._run_rule_job(job)
        except asyncio.CancelledError:
            await self.jobs.finish(job_id, "cancelled", error_code="cancelled", error_message="cancelled")
            raise
        except Exception as exc:
            await self.jobs.finish(job_id, "failed", error_code="internal", error_message=str(exc))

    async def _run_invoke_job(self, job: dict[str, Any]) -> None:
        data = json.loads(job["input_json"] or "{}")
        capability = job["capability_name"]
        try:
            result = await self.registry.invoke(
                capability,
                data.get("input"),
                caller=Caller(type="client", id=job["owner_token_id"] or "anonymous", trace_id=job["trace_id"]),
                context=CallContext(trace_id=job["trace_id"]),
                timeout_ms=data.get("timeout_ms"),
            )
            await self.jobs.finish(job["id"], "succeeded", result_summary={"output": _summary(result)})
        except NexusError as exc:
            await self.jobs.finish(job["id"], "failed", error_code=exc.code, error_message=exc.message)

    async def _run_rule_job(self, job: dict[str, Any]) -> None:
        record = await self.rule_store.get_version(job["rule_id"], job["rule_version"])
        if record is None:
            await self.jobs.finish(job["id"], "failed", error_code="rule_missing", error_message="rule version not found")
            return
        model = RuleModel.model_validate(json.loads(record["parsed_json"]))
        trigger = json.loads(job["trigger_json"] or "{}")
        context: dict[str, Any] = {
            "trigger": trigger,
            "event": trigger.get("event") or {},
            "rule": {"id": model.id, "name": model.name, "version": record["version"], "tags": model.tags},
            "job": {"id": job["id"], "attempt": job["attempt"], "trace_id": job["trace_id"], "created_at": _iso(job["created_at_ms"])},
            "steps": {},
        }
        evaluator = ExpressionEvaluator(model.timezone)
        outputs: dict[str, Any] = {}
        for index, action in enumerate(model.actions, start=1):
            if await self.jobs.is_cancel_requested(job["id"]):
                await self.jobs.finish(job["id"], "cancelled", error_code="cancelled", error_message="cancelled")
                return
            step_id = action.as_ or f"s{index}"
            await self.jobs.add_step(job["id"], index, step_id, action.type, getattr(action, "capability", None))
            await self.jobs.update_step(job["id"], index, status="running", started=True)
            if action.when:
                try:
                    if not bool(evaluator.evaluate(action.when, context)):
                        await self.jobs.update_step(job["id"], index, status="skipped", finished=True)
                        continue
                except Exception as exc:
                    await self.jobs.update_step(
                        job["id"], index, status="failed", error_code="expression_error", error_message=str(exc), finished=True
                    )
                    if action.on_error == "fail":
                        await self.jobs.finish(job["id"], "failed", error_code="expression_error", error_message=str(exc))
                        return
                    continue
            try:
                output = await self._execute_action(action, model, job, context, evaluator)
                context["steps"][step_id] = {"output": output, "status": "succeeded"}
                outputs[step_id] = _summary(output)
                await self.jobs.update_step(
                    job["id"], index, status="succeeded", output_json=_json_summary(output), finished=True
                )
            except Exception as exc:
                code = getattr(exc, "code", "provider_error")
                message = getattr(exc, "message", str(exc))
                await self.jobs.update_step(
                    job["id"], index, status="failed", error_code=code, error_message=message, finished=True
                )
                if action.on_error == "fail":
                    await self.jobs.finish(job["id"], "failed", error_code=code, error_message=message)
                    return
        await self.jobs.finish(job["id"], "succeeded", result_summary={"steps": outputs})

    async def _execute_action(
        self,
        action: Action,
        model: RuleModel,
        job: dict[str, Any],
        context: dict[str, Any],
        evaluator: ExpressionEvaluator,
    ) -> Any:
        if isinstance(action, CallAction):
            input_data = evaluator.render(action.with_, context)
            attempts = action.retry.max_attempts if action.retry else 1
            delay = action.retry.backoff_ms if action.retry else 0
            last_error: Exception | None = None
            for attempt in range(1, attempts + 1):
                try:
                    return await self.registry.invoke(
                        action.capability,
                        input_data,
                        caller=Caller(type="rule", id=model.id, trace_id=job["trace_id"]),
                        context=CallContext(trace_id=job["trace_id"]),
                        timeout_ms=action.timeout_ms,
                    )
                except NexusError as exc:
                    last_error = exc
                    if attempt >= attempts or not exc.retryable:
                        raise
                    await asyncio.sleep(delay / 1000)
                    if action.retry:
                        delay = min(int(delay * action.retry.backoff_factor), action.retry.max_backoff_ms)
            if last_error:
                raise last_error
            return None
        if isinstance(action, StateGetAction):
            return await self.rule_state.get(model.id, action.key)
        if isinstance(action, StateSetAction):
            value = evaluator.render(action.value, context)
            version = await self.rule_state.set(model.id, action.key, value)
            return {"version": version}
        if isinstance(action, EmitAction):
            payload = evaluator.render(action.payload, context) if action.payload else {}
            await self.events.emit(
                source=f"rule:{model.id}",
                type_=action.event_type,
                payload=payload,
                trace_id=job["trace_id"],
            )
            return {"emitted": True}
        if isinstance(action, LogAction):
            message = action.message
            try:
                message = evaluator.render_string(action.message, context)
            except Exception:
                pass
            await self.db.write_log(
                action.level.upper(),
                "nexus.rule",
                message,
                job_id=job["id"],
                trace_id=job["trace_id"],
            )
            return {"message": message}
        raise RuleInvalid(f"unsupported action: {getattr(action, 'type', action)}")


def _summary(value: Any) -> Any:
    try:
        text = json.dumps(value, ensure_ascii=False)
    except TypeError:
        return str(value)
    if len(text) <= 4096:
        return value
    return {"truncated": True, "size": len(text)}


def _json_summary(value: Any) -> str:
    summary = _summary(value)
    return json.dumps(summary, ensure_ascii=False)
