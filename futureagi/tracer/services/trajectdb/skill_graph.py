"""Skill graph compatibility helpers using the regular span graph path."""
from __future__ import annotations
import hashlib, json
from typing import Any
from .graph_dispatch import fetch_system_metric_graph_ch
def skill_graph_cache_key(*,project_id,organization_id,workspace_id,filters,interval,metric_id): return hashlib.sha256(json.dumps({'project_id':str(project_id),'organization_id':str(organization_id or ''),'workspace_id':str(workspace_id or ''),'filters':filters,'interval':interval,'metric_id':metric_id},sort_keys=True,default=str).encode()).hexdigest()
def fetch_skill_version_graph(*,analytics,project_id,organization_id,workspace_id,filters,interval,metric_id,timeout_ms,refresh=False): return fetch_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id=metric_id,timeout_ms=timeout_ms,refresh=refresh,organization_id=organization_id,workspace_id=workspace_id)
__all__=['fetch_skill_version_graph','skill_graph_cache_key']
