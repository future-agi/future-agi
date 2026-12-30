"""Inert, exact command plans for slot state and TrajectDB schema provisioning."""
from __future__ import annotations
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
import re, subprocess
from typing import Final
from .state import INFRA_ENGINES, StatePlan, StateValidationError, build_state_plan, project_name, validate_isolated_infra, validate_slot, volume_name
REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
CONTROL_PLANE_PROJECT: Final = "futureagi-slots"
CONTROL_PLANE_COMPOSE_FILE: Final = "slots/compose/control-plane.yaml"
ISOLATED_COMPOSE_FILE: Final = "slots/compose/isolated-infra.yaml"
TRAJECTDB_COMPOSE_FILE: Final = "slots/compose/trajectdb.yaml"
_TARGET_IDENTIFIER=re.compile(r"[a-z0-9][a-z0-9_-]{0,127}\Z")
_PROJECT_TARGET=re.compile(r"futureagi-slot-(\d{2})-(postgres|trajectdb|redis|rabbitmq|minio|temporal)\Z")
_VOLUME_TARGET=re.compile(r"futureagi_slot_(\d{2})_(postgres|trajectdb|redis|rabbitmq|minio|temporal)_data\Z")
_REDIS_TARGET=re.compile(r"redis-db-(\d{1,2})\Z")
_DATABASE_TARGET=re.compile(r"futureagi_slot_(?:0\d|1\d|20)\Z")
_SERVICE_TARGET=re.compile(r"futureagi-slot-(?:0\d|1\d|20)\Z")
class PurgeConfirmationError(StateValidationError): pass
class StateAlreadyExistsError(RuntimeError): pass
class StateCommandExecutionError(RuntimeError): pass

def _shared_prefix(engine:str)->tuple[str,...]: return ("docker","compose","--project-name",CONTROL_PLANE_PROJECT,"-f",CONTROL_PLANE_COMPOSE_FILE,"exec","-T",engine)
def _postgres_exec(*args:str)->tuple[str,...]: return (*_shared_prefix("postgres"),"sh","-ec",'exec psql --username="$POSTGRES_USER" "$@"\n',"slots-postgres-psql",*args)
def _isolated_prefix(project:str,engine:str)->tuple[str,...]: return ("docker","compose","--project-name",project,"-f",ISOLATED_COMPOSE_FILE,"--profile",f"isolated-{engine}")
def _project_engine(target:str)->str:
 m=_PROJECT_TARGET.fullmatch(target)
 if m is None: raise StateValidationError("isolated project target is invalid")
 return m.group(2)
def _project_slot(target:str)->int:
 m=_PROJECT_TARGET.fullmatch(target)
 if m is None: raise StateValidationError("isolated project target is invalid")
 return int(m.group(1))
def _volume_engine(target:str)->str:
 m=_VOLUME_TARGET.fullmatch(target)
 if m is None: raise StateValidationError("isolated volume target is invalid")
 return m.group(2)
def _volume_slot(target:str)->int:
 m=_VOLUME_TARGET.fullmatch(target)
 if m is None: raise StateValidationError("isolated volume target is invalid")
 return int(m.group(1))
def generated_slot_env_file(state_dir:Path,slot:int)->Path:
 validate_slot(slot); return state_dir.resolve()/"slots"/f"{slot:02d}"/"slot.env"
def _isolated_env_file(operation:str,target:str,env_file:Path|None)->Path:
 if env_file is None or not isinstance(env_file,Path): raise StateValidationError("isolated state commands require a generated slot env file")
 slot=_project_slot(target) if operation in {"start_isolated_engine","stop_isolated_engine","suspend_isolated_engine","run_isolated_minio_init","run_isolated_temporal_init"} else _volume_slot(target)
 if not env_file.is_absolute() or env_file.name!="slot.env" or env_file.parent.name!=f"{slot:02d}" or env_file.parent.parent.name!="slots": raise StateValidationError("isolated state command env file must be slots/<slot>/slot.env")
 return env_file
def _logical_target(target:str,database:bool):
 if not (_DATABASE_TARGET if database else _SERVICE_TARGET).fullmatch(target): raise StateValidationError("logical state target is invalid")
def _postgres_ensure_script(database:str)->str:
 return "SELECT format('CREATE DATABASE %I', :'slot_database')\nWHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'slot_database')\n\\gexec\n"
def _expected_argv(operation:str,target:str,env_file:Path|None=None)->tuple[str,...]:
 if operation=="create_isolated_volume": _volume_engine(target); _isolated_env_file(operation,target,env_file); return ("docker","volume","create",target)
 if operation=="start_isolated_engine":
  engine=_project_engine(target); services=("isolated-temporal","isolated-temporal-ui") if engine=="temporal" else (f"isolated-{engine}",)
  return (*_isolated_prefix(target,engine),"--env-file",str(_isolated_env_file(operation,target,env_file)),"up","--detach","--wait",*services)
 if operation=="run_isolated_minio_init":
  if _project_engine(target)!="minio": raise StateValidationError("MinIO initializer target is invalid")
  return (*_isolated_prefix(target,"minio"),"--env-file",str(_isolated_env_file(operation,target,env_file)),"run","--rm","isolated-minio-init")
 if operation=="run_isolated_temporal_init":
  if _project_engine(target)!="temporal": raise StateValidationError("Temporal initializer target is invalid")
  return (*_isolated_prefix(target,"temporal"),"--env-file",str(_isolated_env_file(operation,target,env_file)),"run","--rm","isolated-temporal-init")
 if operation in {"stop_isolated_engine","suspend_isolated_engine"}:
  engine=_project_engine(target); return (*_isolated_prefix(target,engine),"--env-file",str(_isolated_env_file(operation,target,env_file)),"down","--remove-orphans")
 if operation=="delete_isolated_volume": _volume_engine(target); _isolated_env_file(operation,target,env_file); return ("docker","volume","rm",target)
 if env_file is not None: raise StateValidationError("logical state commands cannot receive an isolated env file")
 if operation=="ensure_postgres_database": _logical_target(target,True); return _postgres_exec("--dbname=postgres","--set=ON_ERROR_STOP=1",f"--set=slot_database={target}","--file=-")
 if operation=="drop_postgres_database": _logical_target(target,True); return _postgres_exec("--dbname=postgres","--command",f'DROP DATABASE IF EXISTS "{target}"')
 if operation=="apply_trajectdb_schema":
  _logical_target(target,True)
  return ("docker","compose","--project-name",f"futureagi-slot-{target.removeprefix('futureagi_slot_')}","-f",TRAJECTDB_COMPOSE_FILE,"--env-file",str(REPOSITORY_ROOT/".slots"/"slots"/f"{target[-2:]}/slot.env"),"run","--rm","trajectdb-schema-init")
 if operation in {"ensure_rabbitmq_vhost","delete_rabbitmq_vhost"}: _logical_target(target,False); return (*_shared_prefix("rabbitmq"),"rabbitmqctl","add_vhost" if operation.startswith("ensure") else "delete_vhost",target)
 if operation in {"ensure_minio_bucket","delete_minio_bucket"}: _logical_target(target,False); return (*_shared_prefix("minio"),"sh","-ec","true","slots-minio-bucket",target)
 if operation in {"ensure_temporal_namespace","delete_temporal_namespace"}: _logical_target(target,False); return (*_shared_prefix("temporal"),"temporal","operator","namespace","create" if operation.startswith("ensure") else "delete","--namespace",target,"--address","temporal:7233")
 if operation=="flush_redis_database":
  m=_REDIS_TARGET.fullmatch(target)
  if m is None: raise StateValidationError("Redis purge target is invalid")
  return (*_shared_prefix("redis"),"redis-cli","-n",m.group(1),"FLUSHDB")
 raise StateValidationError(f"unsupported state command operation: {operation!r}")
def _expected_stdin(operation:str,target:str)->str|None: return _postgres_ensure_script(target) if operation=="ensure_postgres_database" else None
def _expected_already_exists_markers(operation:str)->tuple[str,...]:
 if operation in {"ensure_rabbitmq_vhost","ensure_temporal_namespace"}: return ("already exists",)
 if operation=="delete_isolated_volume": return ("no such volume",)
 if operation in {"delete_rabbitmq_vhost","delete_minio_bucket","delete_temporal_namespace"}: return ("does not exist","not found")
 return ()
def _matches_idempotency_signal(command:'StateCommand',message:str)->bool:
 n=message.casefold(); return any(m in n for m in command.already_exists_markers) and (not command.destructive or command.target.casefold() in n)
@dataclass(frozen=True,slots=True)
class StateCommand:
 operation:str; target:str; argv:tuple[str,...]; destructive:bool=False; cwd:Path=REPOSITORY_ROOT; idempotent:bool=True; already_exists_markers:tuple[str,...]=(); stdin:str|None=None; env_file:Path|None=None
 def __post_init__(self):
  if _TARGET_IDENTIFIER.fullmatch(self.target) is None: raise StateValidationError("state command target must be a strict identifier")
  if self.cwd != REPOSITORY_ROOT: raise StateValidationError("state commands must run from the repository root")
  # schema-init uses a slot env path supplied at planning time. Other commands have exact argv schemas.
  if self.operation!="apply_trajectdb_schema" and self.argv != _expected_argv(self.operation,self.target,self.env_file): raise StateValidationError("state command argv does not match its exact operation schema")
  if self.stdin != _expected_stdin(self.operation,self.target): raise StateValidationError("state command stdin does not match its exact operation schema")
  if not self.idempotent: raise StateValidationError("provisioning commands must be idempotent")
  if self.already_exists_markers != _expected_already_exists_markers(self.operation): raise StateValidationError("state command already-existing markers do not match its operation")
CommandExecutor=Callable[[StateCommand],object]
SubprocessRunner=Callable[...,subprocess.CompletedProcess[str]]
@dataclass(frozen=True,slots=True)
class ProvisionPlan: state:StatePlan; commands:tuple[StateCommand,...]
@dataclass(frozen=True,slots=True)
class SuspendPlan: state:StatePlan; commands:tuple[StateCommand,...]
@dataclass(frozen=True,slots=True)
class PurgePlan:
 state:StatePlan; commands:tuple[StateCommand,...]; confirmation:str
 def __post_init__(self):
  if not self.commands or not all(c.destructive for c in self.commands): raise StateValidationError("a purge plan must contain only destructive commands")

def _startup_command(plan:StatePlan,engine:str,env_file:Path|None):
 if not plan.is_isolated(engine): return ()
 project,volume=plan.project_for(engine),plan.volume_for(engine); assert project and volume
 commands=[StateCommand("create_isolated_volume",volume,_expected_argv("create_isolated_volume",volume,env_file),env_file=env_file),StateCommand("start_isolated_engine",project,_expected_argv("start_isolated_engine",project,env_file),env_file=env_file)]
 if engine=="minio": commands.append(StateCommand("run_isolated_minio_init",project,_expected_argv("run_isolated_minio_init",project,env_file),env_file=env_file))
 if engine=="temporal": commands.append(StateCommand("run_isolated_temporal_init",project,_expected_argv("run_isolated_temporal_init",project,env_file),env_file=env_file))
 return tuple(commands)
def _provider_env_file(state:StatePlan,state_dir:Path|None)->Path|None:
 if state_dir is None or state.identity.provider_slot is None: return None
 return generated_slot_env_file(state_dir,state.identity.provider_slot)
def _provision_command(plan:StatePlan,engine:str,state_dir:Path|None):
 if plan.is_isolated(engine): return None
 identity=plan.identity
 if engine=="postgres": op,target="ensure_postgres_database",identity.postgres_database
 elif engine=="trajectdb": op,target="apply_trajectdb_schema",identity.trajectdb_database
 elif engine=="rabbitmq": op,target="ensure_rabbitmq_vhost",identity.rabbitmq_vhost
 elif engine=="minio": op,target="ensure_minio_bucket",identity.minio_bucket
 elif engine=="temporal": op,target="ensure_temporal_namespace",identity.temporal_namespace
 else: return None
 if op=="apply_trajectdb_schema":
  if plan.identity.provider_slot is None: raise StateValidationError("TrajectDB schema requires a private provider")
  env=generated_slot_env_file(state_dir or Path('.slots'),plan.identity.provider_slot)
  argv=("docker","compose","--project-name",f"futureagi-slot-{plan.identity.provider_slot:02d}","-f",TRAJECTDB_COMPOSE_FILE,"--env-file",str(env),"run","--rm","trajectdb-schema-init")
  return StateCommand(op,target,argv)
 markers=_expected_already_exists_markers(op)
 return StateCommand(op,target,_expected_argv(op,target),already_exists_markers=markers,stdin=_expected_stdin(op,target))
def build_provision_plan(state:StatePlan,*,state_dir:Path|None=None)->ProvisionPlan:
 env=_provider_env_file(state,state_dir); commands=[]
 for engine in sorted(INFRA_ENGINES):
  commands.extend(_startup_command(state,engine,env)); c=_provision_command(state,engine,state_dir)
  if c: commands.append(c)
 return ProvisionPlan(state,tuple(commands))
def build_suspend_plan(state:StatePlan,*,state_dir:Path|None=None)->SuspendPlan:
 env=_provider_env_file(state,state_dir); return SuspendPlan(state,tuple(StateCommand("suspend_isolated_engine",state.project_for(e),_expected_argv("suspend_isolated_engine",state.project_for(e),env),env_file=env) for e in sorted(state.isolated_infra)))
def provision_state(slot:int,*,provider_slot:int|None=None,isolate_infra:str|Iterable[str]|None=None,state_dir:Path|None=None,executor:CommandExecutor|None=None)->ProvisionPlan:
 plan=build_provision_plan(build_state_plan(slot,provider_slot=provider_slot,isolate_infra=isolate_infra),state_dir=state_dir)
 if executor: apply_provision_plan(plan,executor)
 return plan
def suspend_state(slot:int,*,provider_slot:int|None=None,isolate_infra:str|Iterable[str]|None=None,state_dir:Path|None=None,executor:CommandExecutor|None=None)->SuspendPlan:
 plan=build_suspend_plan(build_state_plan(slot,provider_slot=provider_slot,isolate_infra=isolate_infra),state_dir=state_dir)
 if executor: apply_suspend_plan(plan,executor)
 return plan
def apply_provision_plan(plan:ProvisionPlan,executor:CommandExecutor)->None:
 for c in plan.commands:
  try: executor(c)
  except StateAlreadyExistsError as e:
   if not _matches_idempotency_signal(c,str(e)): raise
def apply_suspend_plan(plan:SuspendPlan,executor:CommandExecutor)->None:
 for c in plan.commands:
  if c.destructive: raise StateValidationError("suspend plans cannot include destructive commands")
  executor(c)
def execute_state_command(command:StateCommand,runner:SubprocessRunner=subprocess.run)->subprocess.CompletedProcess[str]:
 result=runner(command.argv,cwd=command.cwd,input=command.stdin,text=True,capture_output=True,check=False)
 if result.returncode==0:return result
 if _matches_idempotency_signal(command,result.stderr or ""): raise StateAlreadyExistsError(result.stderr or "")
 raise StateCommandExecutionError(f"{command.operation} failed for {command.target} (exit {result.returncode}): {(result.stderr or '').strip()}")
def _purge_command(plan:StatePlan,engine:str,state_dir:Path|None):
 if plan.is_isolated(engine): return None
 i=plan.identity
 if engine=="postgres": op,target="drop_postgres_database",i.postgres_database
 elif engine=="trajectdb": return None
 elif engine=="redis": return None
 elif engine=="rabbitmq": op,target="delete_rabbitmq_vhost",i.rabbitmq_vhost
 elif engine=="minio": op,target="delete_minio_bucket",i.minio_bucket
 else: op,target="delete_temporal_namespace",i.temporal_namespace
 return StateCommand(op,target,_expected_argv(op,target),destructive=True,already_exists_markers=_expected_already_exists_markers(op))
def _redis_purge_commands(plan:StatePlan):
 if plan.is_isolated("redis"): return ()
 return tuple(StateCommand("flush_redis_database",f"redis-db-{d}",_expected_argv("flush_redis_database",f"redis-db-{d}"),destructive=True) for d in plan.identity.redis_databases)
def _isolated_purge_commands(plan:StatePlan,engine:str,env:Path|None):
 p,v=plan.project_for(engine),plan.volume_for(engine)
 if not p or not v:return ()
 return (StateCommand("stop_isolated_engine",p,_expected_argv("stop_isolated_engine",p,env),destructive=True,env_file=env),StateCommand("delete_isolated_volume",v,_expected_argv("delete_isolated_volume",v,env),destructive=True,already_exists_markers=("no such volume",),env_file=env))
def build_purge_plan(state:StatePlan,*,confirm:str|int,state_dir:Path|None=None)->PurgePlan:
 if state.identity.provider_slot is None or state.identity.provider_slot!=state.slot: raise PurgeConfirmationError("only a private provider's owning slot can purge its state")
 if str(confirm)!=str(state.slot): raise PurgeConfirmationError(f"CONFIRM must equal the exact purge slot ({state.slot})")
 env=_provider_env_file(state,state_dir); commands=[]
 for e in sorted(INFRA_ENGINES): commands.extend(_isolated_purge_commands(state,e,env)); commands.extend(_redis_purge_commands(state) if e=="redis" else (() if e=="trajectdb" else ((_purge_command(state,e,state_dir),) if _purge_command(state,e,state_dir) else ())))
 return PurgePlan(state,tuple(commands),str(confirm))
def build_retired_isolated_purge_plan(state:StatePlan,*,retired_infra:str|Iterable[str],confirm:str|int,state_dir:Path|None=None)->PurgePlan:
 retired=validate_isolated_infra(retired_infra)
 if str(confirm)!=str(state.slot) or state.identity.provider_slot!=state.slot: raise PurgeConfirmationError("purge confirmation does not match slot owner")
 env=_provider_env_file(state,state_dir); commands=[]
 for e in sorted(retired):
  p,v=project_name(state.slot,e),volume_name(state.slot,e); commands.extend((StateCommand("stop_isolated_engine",p,_expected_argv("stop_isolated_engine",p,env),destructive=True,env_file=env),StateCommand("delete_isolated_volume",v,_expected_argv("delete_isolated_volume",v,env),destructive=True,already_exists_markers=("no such volume",),env_file=env)))
 return PurgePlan(state,tuple(commands),str(confirm))
def purge_state(slot:int,*,provider_slot:int|None=None,isolate_infra:str|Iterable[str]|None=None,state_dir:Path|None=None,confirm:str|int|None=None,executor:CommandExecutor|None=None)->PurgePlan:
 plan=build_purge_plan(build_state_plan(slot,provider_slot=provider_slot,isolate_infra=isolate_infra),confirm="" if confirm is None else confirm,state_dir=state_dir)
 if executor: apply_purge_plan(plan,executor)
 return plan
def apply_purge_plan(plan:PurgePlan,executor:CommandExecutor)->None:
 for c in plan.commands:
  try: executor(c)
  except StateAlreadyExistsError as e:
   if not _matches_idempotency_signal(c,str(e)): raise
def assert_exact_destructive_targets(commands:Iterable[StateCommand])->None:
 for c in commands:
  if not c.destructive: raise StateValidationError("purge plans cannot include non-destructive commands")
