from __future__ import annotations

import logging

from .auth import AuthService
from .capability_admin import CapabilityAdmin
from .config import Settings
from .db import Database
from .events import EventService
from .manager import ModuleManager
from .registry import CapabilityRegistry
from .rules import RuleService
from .runtime import ModuleRuntime
from .scheduler import Scheduler
from .secretbox import SecretBox
from .store import (
    CapabilityStore,
    EventStore,
    JobStore,
    ModuleStateStore,
    ModuleStore,
    RequirementStore,
    RuleStateStore,
    RuleStore,
    SelectionStore,
    TokenStore,
)

logger = logging.getLogger("nexus.kernel")


class Kernel:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings)
        self.secret_box: SecretBox | None = None
        self.auth: AuthService | None = None
        self.module_store = ModuleStore(self.db)
        self.capability_store = CapabilityStore(self.db)
        self.rule_store = RuleStore(self.db)
        self.job_store = JobStore(self.db)
        self.event_store = EventStore(self.db)
        self.module_state = ModuleStateStore(self.db, max_value_bytes=settings.limits.max_state_value_bytes)
        self.rule_state = RuleStateStore(self.db)
        self.requirements = RequirementStore(self.db)
        self.selections = SelectionStore(self.db)
        self.token_store = TokenStore(self.db)
        self.events: EventService | None = None
        self.registry: CapabilityRegistry | None = None
        self.runtime: ModuleRuntime | None = None
        self.manager: ModuleManager | None = None
        self.rules: RuleService | None = None
        self.scheduler: Scheduler | None = None
        self.capability_admin: CapabilityAdmin | None = None
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self.settings.ensure_dirs()
        await self.db.connect()
        self.secret_box = SecretBox(self.settings)
        self.auth = AuthService(self.settings, self.db, self.secret_box, self.token_store)
        await self.auth.ensure_admin()

        self.events = EventService(self.settings, self.db)
        self.registry = CapabilityRegistry(self.settings, self.db, self.module_store, self.capability_store)
        self.registry.requirements = self.requirements
        self.runtime = ModuleRuntime(
            self.settings, self.db, self.module_store, self.module_state, self.events, self.secret_box
        )
        self.runtime.registry = self.registry
        self.registry.runtime = self.runtime
        self.rules = RuleService(self.settings, self.db, self.rule_store, self.registry, self.rule_state)
        self.scheduler = Scheduler(
            self.settings,
            self.db,
            self.rules,
            self.rule_store,
            self.rule_state,
            self.job_store,
            self.registry,
            self.events,
        )
        self.manager = ModuleManager(
            self.settings,
            self.db,
            self.module_store,
            self.registry,
            self.runtime,
            self.events,
            self.requirements,
            self.selections,
        )
        self.capability_admin = CapabilityAdmin(
            self.db,
            self.registry,
            self.capability_store,
            self.module_store,
            self.requirements,
            self.selections,
            self.events,
        )
        await self.manager.initialize()
        await self.runtime.start()
        await self.scheduler.start()
        self._started = True
        logger.info("micro-nexus kernel started (data=%s, modules=%s)", self.settings.data_dir, self.settings.modules_dir)

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        if self.scheduler is not None:
            await self.scheduler.stop()
        if self.runtime is not None:
            await self.runtime.shutdown()
        await self.db.close()
        logger.info("micro-nexus kernel stopped")

    @property
    def ready(self) -> bool:
        return self._started and self.scheduler is not None and self.scheduler.tick_task is not None

    def require(self) -> Kernel:
        if not self._started:
            raise RuntimeError("kernel is not started")
        return self
