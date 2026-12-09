# be per-file results (F7 158d0600 vs tip)

Cells: STATE total/passed/failed(incl. errors)/skipped. ABSENT = file does not exist at that arm (added in range).

Files in list: 153; files not run on at least one arm (NOT RUN, coverage gap): 88

- f7: {'files': 80, 'total': 2010, 'passed': 2003, 'failed': 6, 'skipped': 1, 'load_fail': 0, 'timeout': 6}
- tip: {'files': 68, 'total': 1517, 'passed': 1512, 'failed': 4, 'skipped': 1, 'load_fail': 0, 'timeout': 5}

## P2F by id (passed at F7, failed/error at tip): 0

## IDs passed at F7 and missing at tip: 0

## Failures in files added in range (absent at F7): 0

## Per file

| file | F7 | tip | total drift | flags |
|---|---|---|---|---|
| futureagi/accounts/tests/test_api_secret_rollout.py | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| futureagi/accounts/tests/test_demo_seed_recovery.py | TIMEOUT | TIMEOUT |  |  |
| futureagi/accounts/tests/test_hard_erase_historical_db.py | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| futureagi/accounts/tests/test_migration_graph.py | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| futureagi/accounts/tests/test_upgrade_gives_an_organization_its_default_workspace.py | TIMEOUT | TIMEOUT |  |  |
| futureagi/accounts/tests/test_upgrade_gives_signed_in_people_an_organization_membership.py | TIMEOUT | TIMEOUT |  |  |
| futureagi/accounts/tests/test_workspace_landing_unscoped.py | PASS 61/61/0/0 | PASS 61/61/0/0 | +0.0% |  |
| futureagi/agentcc/tests/test_auto_reload_arming_migration.py | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| futureagi/agentcc/tests/test_auto_reload_credit_threshold_migration.py | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| futureagi/agentcc/tests/test_auto_reload_intent_migration.py | TIMEOUT | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_auto_reload_payment_migration.py | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| futureagi/agentcc/tests/test_hosted_migrations.py | PASS 18/18/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_managed_credits_command.py | PASS 29/29/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_mcp_cleanup_migration.py | PASS 1/1/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_mcp_grant_revision_migration.py | PASS 1/1/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_mcp_personal_cleanup.py | PASS 11/11/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_mcp_vault_move_migration.py | PASS 21/21/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_migration_resumable_indexes.py | PASS 6/6/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_org_config_column_db_defaults.py | PASS 7/7/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_request_log_index_check.py | PASS 11/11/0/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_schema_mcp.py | FAIL_TEST 174/173/1/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_schema_v2.py | FAIL_TEST 135/134/1/0 | NOT_RUN |  |  |
| futureagi/agentcc/tests/test_two_key_org_period_twin_migration.py | PASS 4/4/0/0 | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_automation_rule_destinations.py | PASS 35/35/0/0 | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_automation_rule_migration_rollback.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_automation_rules_e2e.py | PASS 61/61/0/0 | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_background_helpers.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_custom_model_price_history_migration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_compare_api.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_creation_import_api.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_file_upload_media_status.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_huggingface_api.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_huggingface_document_import.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_import_shapes.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_imports.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_imports_sessions.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_row_source_gate.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_dataset_table_filters.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_encrypt_model_hub_keys_migration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_experiment_schedules.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_file_import_column_roles.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_file_import_limits.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_huggingface_hub_token.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_huggingface_revision.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_ingestion_pricing_workspace_django.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_migration_rebackfill_queueitem_project_upgraded.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_prompt_label_experiment_migration_graph.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_qa_r4_json_upload.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_score_value_clock_backfill_migration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_task_comparison.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_task_comparison_clickhouse.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_task_comparison_evidence.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_file_size.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_json_cells.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_media_dispatch_bounds.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_previewed_json_admission.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_previewed_json_off.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_publication_races.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_upload_readiness.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_w3d_json_identifier_fidelity.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/model_hub/tests/test_workspace_tags.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/services/test_executor.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_activities.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_agent_api_key_migration_offline.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_api_key_migration_composition_offline.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_async_storage_rehost_dedupe.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_harness_versioning_upgrade_migration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_scenario_failure_reason.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_seed_system_personas_migration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/simulate/tests/test_tenancy_t6_session_comparison_r1.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/temporal/background_tasks/tests/test_activities.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/temporal/background_tasks/tests/test_integration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/temporal/insights/tests/test_lost_run_sweep.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/temporal/schedules/tests/test_retention_activities.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/temporal/simulate/tests/test_activities.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/tests/test_migration_bridge_offline.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/tests/test_schema_readiness.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/tests/test_storage_server_reachable_url.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_ssrf_guard_https.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_storage_client.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_storage_endpoint.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_storage_endpoint_compat.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_storage_idn.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_storage_ssrf.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_storage_subprocess_timeout.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tfc/utils/tests/test_t6_tls_trust.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/adapters/test_e2e_adapters.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/adapters/test_otel_genai_adapter.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_agents/test_agent_observe_api.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_agents/test_agent_observe_mistakes.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_agents/test_agent_observe_model.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_deployments/test_ensure_api.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_deployments/test_ensure_concurrency.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_deployments/test_ensure_lifecycle.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/omega_deployments/test_ensure_plan_limit.py | NOT_RUN | PASS 13/13/0/0 |  |  |
| futureagi/tracer/tests/test_add110_step3a_exports_gates.py | NOT_RUN | PASS 7/7/0/0 |  |  |
| futureagi/tracer/tests/test_alert_high_water_seed_migration.py | NOT_RUN | NOT_RUN |  |  |
| futureagi/tracer/tests/test_analysis_retention.py | PASS 47/46/0/1 | PASS 47/46/0/1 | +0.0% |  |
| futureagi/tracer/tests/test_background_analysis_migration.py | NOT_RUN | PASS 1/1/0/0 |  |  |
| futureagi/tracer/tests/test_bulk_export_security.py | PASS 19/19/0/0 | PASS 19/19/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_bulk_export_walk_fixes.py | PASS 23/23/0/0 | PASS 23/23/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_cache_reasoning_cost.py | PASS 65/65/0/0 | PASS 65/65/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_coding_agent_cost_coverage.py | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_copilot_vscode_normalization.py | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_custom_eval_config.py | PASS 46/46/0/0 | PASS 46/46/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_custom_model_trace_cost_units.py | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_custom_price_history_cost.py | PASS 15/15/0/0 | PASS 15/15/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset.py | PASS 38/38/0/0 | PASS 38/38/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_bulk_creation_replay.py | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_bulk_import.py | PASS 14/14/0/0 | PASS 14/14/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_bulk_postgresql.py | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_copy_project_scope.py | PASS 5/5/0/0 | PASS 5/5/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_import_runtime_contracts.py | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_row_sources.py | PASS 22/22/0/0 | PASS 22/22/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_source_validation.py | PASS 4/4/0/0 | PASS 4/4/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_dataset_sources_request_principal.py | PASS 14/14/0/0 | PASS 14/14/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_eval_task_sweeper.py | PASS 51/51/0/0 | PASS 51/51/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_export_schedule.py | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_framework_integrations_rendering.py | PASS 25/25/0/0 | PASS 25/25/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_grouping_recovery_migration.py | PASS 1/1/0/0 | PASS 1/1/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_grouping_severity.py | PASS 28/28/0/0 | PASS 28/28/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_media_offload_cleanup.py | PASS 15/15/0/0 | PASS 15/15/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_media_offload_consumers.py | FAIL_TEST 30/29/1/0 | FAIL_TEST 30/29/1/0 | +0.0% |  |
| futureagi/tracer/tests/test_media_offload_hardening.py | PASS 40/40/0/0 | PASS 40/40/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_media_offload_lifecycle_r2.py | PASS 17/17/0/0 | PASS 17/17/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_media_offload_lifecycle_r3.py | PASS 6/6/0/0 | PASS 6/6/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_monitor_anomaly_baseline.py | PASS 30/30/0/0 | PASS 30/30/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_monitor_provider_threshold_conversion.py | TIMEOUT | TIMEOUT |  |  |
| futureagi/tracer/tests/test_monitor_threshold_rule_migration.py | FAIL_TEST 2/1/1/0 | FAIL_TEST 2/1/1/0 | +0.0% |  |
| futureagi/tracer/tests/test_native_cost_compatibility.py | PASS 68/68/0/0 | PASS 68/68/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_otel_cost_and_parameter_regressions.py | PASS 40/40/0/0 | PASS 40/40/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_pii_custom_rules.py | PASS 63/63/0/0 | PASS 63/63/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_pii_settings.py | PASS 15/15/0/0 | PASS 15/15/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_poll_state_migration.py | PASS 2/2/0/0 | PASS 2/2/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_privacy_allowlist.py | PASS 41/41/0/0 | PASS 41/41/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_producer_normalization.py | PASS 31/31/0/0 | PASS 31/31/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_project_generation_db_default.py | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_project_privacy.py | FAIL_TEST 32/31/1/0 | FAIL_TEST 32/31/1/0 | +0.0% |  |
| futureagi/tracer/tests/test_project_sampling_contact_db_default.py | PASS 3/3/0/0 | PASS 3/3/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_provider_collector_export.py | PASS 16/16/0/0 | PASS 16/16/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_public_dataset_items_api.py | PASS 44/44/0/0 | PASS 44/44/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_public_read_deadline.py | PASS 58/58/0/0 | PASS 58/58/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_public_scores_api.py | PASS 54/54/0/0 | PASS 54/54/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_replica_eval_followups.py | FAIL_TEST 16/15/1/0 | FAIL_TEST 16/15/1/0 | +0.0% |  |
| futureagi/tracer/tests/test_replica_eval_result_reads.py | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_replica_recalculate_task_result.py | TIMEOUT | TIMEOUT |  |  |
| futureagi/tracer/tests/test_sampling_ratio_ingest.py | PASS 46/46/0/0 | PASS 46/46/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_sampling_ratio_provenance.py | PASS 12/12/0/0 | PASS 12/12/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_session_dataset.py | PASS 24/24/0/0 | PASS 24/24/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_simulation_managers.py | PASS 167/167/0/0 | PASS 167/167/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_simulation_project.py | PASS 35/35/0/0 | PASS 35/35/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_trace_investigation_contract.py | PASS 8/8/0/0 | PASS 8/8/0/0 | +0.0% |  |
| futureagi/tracer/tests/test_vapi_migration_read_paths.py | PASS 11/11/0/0 | PASS 11/11/0/0 | +0.0% |  |
