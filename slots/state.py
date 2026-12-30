"""Validated provider-bound state identities for development slots."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Final, Iterable, Protocol
MIN_SLOT: Final = 1
MAX_SLOT: Final = 20
REDIS_DATABASES_PER_PROVIDER: Final = 3
REDIS_DATABASE_COUNT: Final = 64
INFRA_ENGINES: Final = frozenset({"postgres", "trajectdb", "redis", "rabbitmq", "minio", "temporal"})
class StateValidationError(ValueError): pass
def validate_slot(slot: int) -> int:
    if isinstance(slot, bool) or not isinstance(slot, int) or not MIN_SLOT <= slot <= MAX_SLOT: raise StateValidationError(f"SLOT must be an integer from {MIN_SLOT} to {MAX_SLOT}")
    return slot
def _provider_suffix(slot: int | None) -> str: return f"slot_{0 if slot is None else slot:02d}"
def _provider_dash_suffix(slot: int | None) -> str: return f"slot-{0 if slot is None else slot:02d}"
def validate_isolated_infra(value: str | Iterable[str] | None) -> frozenset[str]:
    if value is None: return frozenset()
    items = value.split(",") if isinstance(value, str) else list(value); result=[]
    for item in items:
        if not isinstance(item,str) or not item.strip(): raise StateValidationError("ISOLATE_INFRA entries must be non-empty strings")
        engine=item.strip().lower()
        if engine not in INFRA_ENGINES: raise StateValidationError(f"unsupported ISOLATE_INFRA engine {engine!r}")
        if engine in result: raise StateValidationError(f"ISOLATE_INFRA lists {engine!r} more than once")
        result.append(engine)
    return frozenset(result)
@dataclass(frozen=True, slots=True)
class ProvisioningStateIdentity:
    provider_slot: int | None
    def __post_init__(self):
        if self.provider_slot is not None: validate_slot(self.provider_slot)
        if max(self.redis_databases, default=-1) >= REDIS_DATABASE_COUNT: raise StateValidationError("Redis database allocation exceeds configured database count")
    @property
    def is_shared_default(self): return self.provider_slot is None
    @property
    def postgres_database(self): return f"futureagi_{_provider_suffix(self.provider_slot)}"
    @property
    def trajectdb_database(self): return "default"
    @property
    def temporal_namespace(self): return f"futureagi-{_provider_dash_suffix(self.provider_slot)}"
    @property
    def rabbitmq_vhost(self): return f"futureagi-{_provider_dash_suffix(self.provider_slot)}"
    @property
    def minio_bucket(self): return f"futureagi-{_provider_dash_suffix(self.provider_slot)}"
    @property
    def redis_databases(self):
        start=(0 if self.provider_slot is None else self.provider_slot)*REDIS_DATABASES_PER_PROVIDER
        return (start,start+1,start+2)
    @property
    def label(self): return "default" if self.provider_slot is None else f"slot-{self.provider_slot:02d}"
class OrchestratorStateIdentity(Protocol):
    slot:int; postgres_database:str; trajectdb_database:str; temporal_namespace:str; rabbitmq_vhost:str; minio_bucket:str; redis_databases:tuple[int,int,int]
def adapt_orchestrator_state(identity: OrchestratorStateIdentity) -> ProvisioningStateIdentity:
    result=ProvisioningStateIdentity(None if identity.slot == 0 else identity.slot)
    actual=(identity.postgres_database,identity.trajectdb_database,identity.temporal_namespace,identity.rabbitmq_vhost,identity.minio_bucket,identity.redis_databases)
    expected=(result.postgres_database,result.trajectdb_database,result.temporal_namespace,result.rabbitmq_vhost,result.minio_bucket,result.redis_databases)
    if actual != expected: raise StateValidationError("orchestrator state identity does not match deterministic provisioning names")
    return result
def volume_name(provider_slot:int, engine:str)->str:
    validate_slot(provider_slot)
    if engine not in INFRA_ENGINES: raise StateValidationError(f"unsupported infrastructure engine: {engine!r}")
    return f"futureagi_slot_{provider_slot:02d}_{engine}_data"
def project_name(provider_slot:int, engine:str)->str:
    validate_slot(provider_slot)
    if engine not in INFRA_ENGINES: raise StateValidationError(f"unsupported infrastructure engine: {engine!r}")
    return f"futureagi-slot-{provider_slot:02d}-{engine}"
@dataclass(frozen=True, slots=True)
class StatePlan:
    slot:int; identity:ProvisioningStateIdentity; isolated_infra:frozenset[str]
    def __post_init__(self):
        validate_slot(self.slot)
        if self.isolated_infra and self.identity.provider_slot is None: raise StateValidationError("ISOLATE_INFRA requires a private backend provider")
    def is_isolated(self,engine:str)->bool:
        if engine not in INFRA_ENGINES: raise StateValidationError(f"unsupported infrastructure engine: {engine!r}")
        return engine in self.isolated_infra
    def volume_for(self,engine:str):
        if not self.is_isolated(engine): return None
        assert self.identity.provider_slot is not None
        return volume_name(self.identity.provider_slot,engine)
    def project_for(self,engine:str):
        if not self.is_isolated(engine): return None
        assert self.identity.provider_slot is not None
        return project_name(self.identity.provider_slot,engine)
def build_state_plan(slot:int,*,provider_slot:int|None=None,isolate_infra:str|Iterable[str]|None=None)->StatePlan:
    validate_slot(slot)
    if provider_slot is not None: validate_slot(provider_slot)
    return StatePlan(slot,ProvisioningStateIdentity(provider_slot),validate_isolated_infra(isolate_infra))
